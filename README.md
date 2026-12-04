# 图录合校 API（FastAPI + SQLite + Docker Compose）

多位校对员对同一页图录底稿按**字符区间**提交/撤回替换意见；区间相交（含“经第三条意见相连”的传递相交）自动合为争议组；责任编辑逐组采纳若干**互不相交**的意见或整组全退；意见增删导致组重组时，旧裁定请求一律退回、其他组裁定照旧；全部争议裁完后，把获准意见与无冲突意见合进底稿，返回可付印正文。

- 技术栈：FastAPI 0.115.6 + Pydantic 2.10.4 + Uvicorn 0.34.0 + 标准库 sqlite3（SQLite）
- 容器：`Dockerfile`（python:3.11-slim）+ `docker-compose.yml`（端口 8000，SQLite 数据卷 `./data`）
- 交互文档：启动后打开 <http://localhost:8000/docs>（Swagger UI），另有 `/redoc`、`/openapi.json`、`/health`

---

## 1. 做成的功能（对照需求）

| 需求 | 实现 |
| --- | --- |
| 校对员录入底稿 | `POST /api/documents` 创建文档，保存不可变 `base_text`；所有区间都是相对该底稿的半开字符下标 `[start, end)`（Python 字符下标，中文按字计），服务端校验 `0 ≤ start < end ≤ len(base_text)`，越界/空区间返回 400 `INVALID_INTERVAL` |
| 按字符区间提交替换意见 | `POST /api/documents/{id}/suggestions`：`{author,start,end,replacement}`；自动快照 `original=base[start:end]`；`replacement=""` 即删除 |
| 撤回意见 | `POST /api/suggestions/{id}/withdraw`（`DELETE` 同效，另有带文档前缀的嵌套别名）；软撤回、留 `withdrawn_at`，重复撤回幂等且不再触发版本号 |
| 相交意见归组 | `app/grouping.py`：两两相交判定 `a.start < b.end and b.start < a.end`（端点相接不算相交），并查集求连通分量，**传递相连同组**；返回成员与直接相交边 `overlap_edges` |
| 编辑查组 | `GET /api/documents/{id}/groups`：当前争议组（成员≥2）、每组 `group_id`/成员/相交边/最新裁定/状态，以及 `standalone_suggestions`（无冲突意见）和计数 |
| 组内采纳几条互不相交意见 | `POST /api/groups/{group_id}/ruling`，`decision="adopt"` + `adopted_ids`；校验 id 确属该组、未撤回、两两不相交，否则 400 `ADOPTED_INTERVALS_OVERLAP` 等并给出冲突对（id 对规范化排序） |
| 整组全退 | 同端点 `decision="reject_all"`；带 id 会被 400 `REJECT_ALL_WITH_IDS` 拒绝 |
| 增删意见使组换成员 → 该组重审 | 每次提交/撤回都让文档 `grouping_rev+1` 并执行 `reconcile`：按最新连通分量对齐**组令牌** `group_tokens` |
| 成员恢复如初，旧裁定请求也退回 | 令牌只与“上一轮仍为当前的同签名令牌”复用；合组/拆组都会铸新令牌，旧令牌 `is_current=0`。对旧令牌提交裁定返回 **409 `GROUP_STALE`**，响应回显原请求、给出 `current_group_id`，并写入 `ruling_returns` 留痕（`GET .../ruling-returns`）。裁定历史 `GET .../rulings` 带 `effective` 标志 |
| 其他组裁定照旧 | 成员签名未变的组精确复用同一令牌，其裁定继续有效（实测中苏州组横跨“合组—拆组”全程令牌与裁定不变） |
| 争议裁完才付印 | `POST /api/documents/{id}/finalize`；存在无有效裁定的当前组时返回 409 `GROUPS_UNADJUDICATED` 并列出待裁组 |
| 合并获准意见 + 无冲突意见，返回付印正文 | 自动纳入所有单分量（无冲突）意见与各组有效采纳；按起点降序替换保证偏移正确；返回 `final_text` 与逐项核对 `applied / excluded / withdrawn / group_rulings / summary`；`GET .../final` 取最近一次付印结果，`finalizations` 表留存每次合并 |
| 付印与并发校改不错乱 | finalize 的读取、合并、落库在同一个 `BEGIN IMMEDIATE` 写事务内完成，并发的提交/撤回/改判被序列化到付印之前或之后；落库正文与核对明细始终反映落库当时的最新状态；付印失败整体回滚不新增记录（详见第 2 节） |
| Docker Compose 启动 + /docs 试合组再拆组 | 提供 Compose 与播种/实测脚本（见第 4、5 节）；已在本地用与镜像相同的 uvicorn 命令和锁定依赖完成真实 HTTP 全流程实测（第 6 节） |

### 组令牌与裁定生命周期（核心不变量）

```
提交/撤回意见 ──► grouping_rev+1 ──► 重算区间连通分量
                                        │
            对每个当前争议组 C：         │
            · 存在 is_current=1 且 signature(成员id排序)=C 的令牌 → 复用（裁定照旧）
            · 否则铸新令牌 grp_xxx（旧裁定自然不再有效）
            未被本轮保留的旧令牌 → is_current=0
                                        │
编辑裁定：令牌 current → 写 rulings（追加历史，取最新）
          令牌已失效   → 写 ruling_returns，返回 409 GROUP_STALE（旧请求退回）
付印：BEGIN IMMEDIATE 单事务内 读取当前意见/分组/最新裁定
      → 有待裁组则 409 回滚 → 否则合并落库 final_text（见第 2 节）
```

因为“恢复后的同成员集合”在拆组后找不到 `is_current=1` 的旧令牌（旧令牌在合组时已置 0），所以**即使成员 id 集合一模一样，也会拿到新令牌、必须重审**——这正是题目要求的“旧裁定请求也要退回”。

---

## 2. 付印并发修复（2026-12-04 本次改动）

### 2.1 缺陷现象

编辑点了付印，另一人随即（付印处理期间）提交与现有组相交的新意见、或对同组改判，旧实现的 `POST /api/documents/{id}/finalize` 仍可能保存旧正文：付印记录里的 `final_text` / `applied` / `group_rulings` 生成自事务外读到的旧快照，落库时库里已是另一份状态——正文是旧的，核对明细与裁定历史、当前分组前后不一。

### 2.2 根因

旧 `finalize_document` 先读快照（reconcile + 查最新裁定 + 查意见）、后写记录（`INSERT finalizations` + `UPDATE documents`），读与写之间没有持锁（reconcile 内部还会先 commit 一次）。两条连接交错时，并发写正好插在 finalize 的读、写缝隙中生效：

- **情形 A（新增相交意见）**：意见在缝隙中提交 → 组已重组出待裁组，finalize 仍按旧组合并落库 → 库里同时存在“付印记录”和“待裁组”；
- **情形 B（同组改判）**：改判在缝隙中生效 → finalize 仍按被覆盖的旧裁定合并 → 落库的是旧正文，`group_rulings` 与 `rulings` 表的最新裁定矛盾。改判前后组内意见没变、`grouping_rev` 不变，靠版本号根本发现不了。

修复前的确定性复现（在 finalize 写库前一刻注入并发操作）见 6.3。

### 2.3 修复方案

把 finalize 的“读取当前意见/分组/最新裁定 → 校验 → 合并 → 落库”整体放进**同一个 `BEGIN IMMEDIATE` 写事务**（`app/service.py`：`finalize_document` 包装 `_finalize_locked`）：

- SQLite 写事务互斥：事务一开始，其他连接的提交/撤回/改判都被序列化到本次付印**之前或之后**，不存在“处理中被插队”的缝隙；
- 落库的 `final_text` 与核对明细必然生成自落库**当时**的最新意见、分组与最新有效裁定——即使改判前后组内意见没变（`grouping_rev` 不变）也一样被挡住；
- 有待裁组 → 事务内抛 409 `GROUPS_UNADJUDICATED`（列出组号）→ 整体回滚：**付印失败不新增记录**，最近一次成功付印仍可从 `GET .../final` 照常查询；
- 校改若恰在付印前一刻生效，属于“付印之前”，事务内自然读到：改判情形按最新裁定合并（重新核对后付印），相交意见情形因新待裁组 409、提示编辑重裁后重试。

配套重构：`reconcile_groups` 不再自行 commit（改由调用方持有事务），`add_suggestion` / `withdraw_suggestion` / `groups_view` 改为显式提交，对外行为不变。API 版本号升至 1.0.1。

### 2.4 自测（两种“撞上付印”的情形分别覆盖）

新增 `tests/test_finalize_concurrency.py`（4 个用例），用“双连接 + 在 finalize 写库前一刻注入并发操作”**确定性**复现读、写缝隙，不依赖线程时序：

1. `test_finalize_blocks_concurrent_intersecting_suggestion`（情形 A）：并发相交意见在付印处理期间被写事务挡住；付印按当时状态落库；该意见随后生效、重组出待裁组；再付印 409 并列出组号；失败不新增记录，最近一版照常可查。
2. `test_finalize_blocks_concurrent_rejudge_same_group`（情形 B）：同组改判在付印处理期间被挡住；本次按当时裁定落库；改判随后生效（断言 `grouping_rev` 不变）；再付印必须按最新有效裁定生成新正文。
3. `test_finalize_uses_latest_ruling_after_rejudge`（API 层）：同组改判（成员与 `grouping_rev` 均不变）后付印用最新裁定；再改判全退后正文回到底稿。
4. `test_failed_finalize_adds_no_record_and_latest_stays_queryable`（API 层）：409 不新增记录，`/final` 与文档详情仍指向上一版；裁掉新组后可再付印成功。

另新增 `scripts/demo_finalize_race.py`：对运行中的服务用屏障同步双线程做真实并发压测（两种情形各 10 轮），断言只出现两种自洽结果之一（校改先 / 付印先），实测记录见 6.3 与 `verification/finalize_race_run.log`。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 路由、异常信封、CORS、健康检查、/docs
│   ├── schemas.py     # 请求模型与 APIError
│   ├── db.py          # SQLite 连接、建表 schema、id/时间工具（DB_PATH 可配）
│   ├── grouping.py    # 半开区间相交、并查集连通分量、降序替换
│   └── service.py     # 业务逻辑：录入、撤回、reconcile、裁定/退回、付印（写事务序列化）
├── scripts/
│   ├── seed_demo.py   # 播种一份现成的 3 组演示底稿并打印 /docs 操作单（纯标准库）
│   ├── demo_flow.py   # 全自动“合组→裁定→合组→旧裁定退回→拆组→再退回→重审→付印”断言脚本
│   └── demo_finalize_race.py  # 双线程并发压测“付印 × 新增相交意见 / 同组改判”并断言自洽
├── tests/
│   ├── test_api.py                # 9 个 pytest 用例（TestClient + 临时 SQLite）
│   └── test_finalize_concurrency.py  # 4 个付印并发回归用例（确定性复现竞态）
├── verification/
│   ├── demo_run.log           # 最近一次对真实 HTTP 服务的完整实测实录（42 断言全过）
│   ├── finalize_race_run.log  # 付印并发压测实录（两种情形各 10 轮，96 断言全过）
│   └── seed_output.txt        # seed_demo 的一次实际输出（含真实 id 与区间）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt    # 与本地实测同版本锁定
├── .dockerignore / .gitignore
└── README.md
```

---

## 4. 用 Docker Compose 启动（题目指定方式）

在 `/workspace`（含本文件与 `Dockerfile`、`docker-compose.yml` 的目录）执行：

```bash
docker compose up --build -d        # 构建并后台启动
docker compose ps                   # 看到 proofread-collab-api healthy
docker compose logs -f              # 看 uvicorn 日志
```

然后浏览器打开 **<http://localhost:8000/docs>** 即可交互试跑。

- 容器内监听 `0.0.0.0:8000`，宿主映射 `8000:8000`。
- SQLite 落在宿主 `./data/proofread.db`（bind mount `/data`，环境变量 `DB_PATH=/data/proofread.db`），容器重建数据不丢；`GET /health` 即容器 healthcheck。
- 停止：`docker compose down`；**彻底重置演示数据**：`docker compose down && rm -rf ./data`。
- 若宿主机没有 Python，也可以在另一台能访问 8000 的机器上跑 `python3 scripts/demo_flow.py http://<宿主IP>:8000`（脚本仅用标准库）。

### 无 Docker 时的本地裸跑（本沙箱即以此方式完成实测）

```bash
python3 -m pip install -r requirements.txt
DB_PATH=./data/proofread.db python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

---

## 5. 在 /docs 试一次“合组再拆组”

### 方式 A：脚本播种 + 手工点击（推荐用于交付出示）

```bash
# 服务已在 8000 运行时，在宿主机（或容器内 python）执行：
python3 scripts/seed_demo.py
```

脚本会创建一份 38 字的中文图录底稿与 6 条意见（3 个相交对），并打印每个 id、区间和可直接粘进 Swagger 的请求体。固定底稿：

```
图录首页：南京 金陵 刻本；次页：北京 北平 刻本；尾页：苏州 姑苏 刻本。
```

三组初始争议：

- **A 组（南京）**：A1 `[5,7) 南京→应天` 与 A2 `[5,10) 南京 金陵→应天府` 相交；
- **B 组（北京）**：B1 `[17,19) 北京→京师` 与 B2 `[17,22) 北京 北平→京师府` 相交；
- **C 组（苏州）**：C1 `[29,31) 苏州→平江` 与 C2 `[29,34) 苏州 姑苏→平江府` 相交。

在 `/docs` 按 `seed_demo.py` 打印的 6 步操作：

1. `GET /api/documents/{doc_id}/groups` → 3 个 open 组，记下三个 `group_id`；
2. 对 A 组 `adopt [A1]`、B 组 `reject_all`、C 组 `adopt [C1]`（可先对 A 提交 `[A1,A2]` 看 400）；
3. **合组**：提交桥接意见 M `{start:5, end:22, replacement:"通校修订"}`（横跨 A、B 但不碰 C）→ 再查组：A+B+M 经连通合成 5 人组，C 组 id 与裁定不变；
4. 用步骤 2 的**旧 A 组 group_id** 再提交裁定 → `409 GROUP_STALE`；查 `/ruling-returns` 有留痕；
5. **拆组**：`POST /api/suggestions/{M_id}/withdraw` → 再查组：A、B 成员恢复但 `group_id` 全新、`ruling=null`；C 照旧。对旧 A id 再裁 → 仍 409，且 `details.current_group_id` 指向新 A 组；
6. 对新 A 组 adopt A2、新 B 组 adopt B1，然后 `POST /api/documents/{doc_id}/finalize` → 得到付印正文：

```
图录首页：应天府 刻本；次页：京师 北平 刻本；尾页：平江 姑苏 刻本。
```

> 交付时本工作区的 `./data/proofread.db` 已用最终代码播种好一份这样的**未裁定**演示文档：doc id `doc_5d515a2dea4c`，三个组为 `grp_51145c39afcd`（A 南京）、`grp_a0678d04f7a5`（B 北京）、`grp_d9de3d6b2382`（C 苏州），完整 id 与操作单见 `verification/seed_output.txt`。若用全新环境（或先 `rm -rf data`），启动后执行 `python3 scripts/seed_demo.py` 会生成当次新 id。

### 方式 B：一键自动实测（等价于把上面的点击全部断言一遍）

```bash
python3 scripts/demo_flow.py            # 默认 http://127.0.0.1:8000
# 或 BASE_URL=http://localhost:8000 python3 scripts/demo_flow.py
```

脚本会自建一份独立文档，完整走 13 个步骤并对 42 个检查点断言，退出码 0 表示全过。

---

## 6. 实测结果（交付前已真实执行）

> 说明：当前构建沙箱**没有 Docker CLI/守护进程**（`command -v docker` 为空、无 `/var/run/docker.sock`，自身运行在容器内且无 root），因此未能在本沙箱实际执行 `docker compose up`。作为等价验证，我用 `requirements.txt` 锁定的**同一批版本**在 Python 3.11.2（x86_64，Debian 12）本地安装依赖，并以 Dockerfile 中完全相同的启动命令 `uvicorn app.main:app --host 0.0.0.0 --port 8000`（本地绑 127.0.0.1）真实起服，再用 HTTP 客户端打真实接口。Compose 文件已用 PyYAML 做结构校验（服务/端口/`DB_PATH`/bind 卷/healthcheck 齐全），Dockerfile 仅 `pip install -r requirements.txt` + 拷贝 `app/` + 同一 uvicorn 命令，依赖均有 cp311/manylinux x86_64 wheel。

### 6.1 自动化测试

```bash
$ python3 -m pytest tests/ -q
13 passed, 1 warning in 2.53s
```

连跑 3 次均稳定 **13 passed**（付印并发修复前为 9 个用例；本次新增 4 个，见 2.4）。覆盖：健康/文档页/OpenAPI、区间校验、传递合组与单分量、相交采纳 400、合组→拆组令牌失效与“恢复不复活”、旧裁定 409 与退回留痕、其他组令牌/裁定不变、未裁完 409、重审后付印与独立参考实现逐字一致、全退组不贡献文本、无冲突意见自动并入、撤回幂等与 DELETE 别名、嵌套路由别名，以及本次的**付印×并发相交意见**、**付印×同组改判**、改判后用最新裁定、失败不新增记录。

回归有效性核对：同一批新用例在**修复前**的代码（`git show HEAD:app/service.py` 快照）上运行，两个竞态用例如期失败（`2 failed, 2 passed`）——证明它们确实能抓住旧缺陷。

### 6.2 端到端合组再拆组（对运行中的服务发真实 HTTP）

```bash
$ python3 scripts/demo_flow.py > verification/demo_run.log 2>&1; echo EXIT=$?
EXIT=0
实测断言：通过 42，失败 0
```

修复后重跑，关键实测记录（完整输出见 `verification/demo_run.log`）：

- 初始 6 条意见 → `counts={"conflict_groups":3,"open_groups":3,...}`；
- 故意采纳相交的 `[a1,a2]` → `400 ADOPTED_INTERVALS_OVERLAP`，`overlapping_pairs` 正确；
- 三组裁定后，加桥接 M `[5,22)` → `conflict_groups=2`，合并组 5 成员 `{a1,a2,b1,b2,m}`；苏州组令牌与 adopt 裁定原样保留；
- 对合组前旧 A 令牌裁定 → `409 GROUP_STALE`，details 回显 `submitted_request` 并生成 `ret_…` 退回记录；
- 撤回 M 拆组 → 恢复 3 组；新 A、新 B 均为新令牌且 `ruling=null`，C 令牌与裁定不变；
- 对旧 A 令牌再次裁定 → 仍 `409`，且 `details.current_group_id` 指向恢复后同成员组的新令牌；退回记录累计 2 条；
- 未重审直接 finalize → `409 GROUPS_UNADJUDICATED`，列明两个待裁新组；
- 重审新 A 采纳 a2、新 B 采纳 b1 后 finalize → `200`，实际应用 3 条改动：

```
[5,10)  '南京 金陵' → '应天府'   （校对乙 / group_ruling）
[17,19) '北京'     → '京师'      （校对丙 / group_ruling）
[29,31) '苏州'     → '平江'      （校对戊 / group_ruling）
付印正文：图录首页：应天府 刻本；次页：京师 北平 刻本；尾页：平江 姑苏 刻本。
```

  该正文与脚本内独立的降序参考合并结果**逐字一致**；被弃的 a1/b2/c2 均带 `not_adopted_in_group` 原因，桥接 M 在 `withdrawn` 列表中未参与合并；
- 审计：6 条裁定中 3 条有效（新 A、新 B、C），3 条随合组/拆组失效（旧 A、旧 B、合并大组裁定）。

### 6.3 付印并发：修复前复现 → 修复后自洽

**确定性复现/回归**（双连接，在 finalize 读完快照、写库前一刻注入并发操作）：

- 修复前（HEAD 快照）：情形 A 并发相交意见 `committed` 插队成功，付印仍落库旧正文，事后库里同时存在付印记录与 1 个待裁组；情形 B 并发改判 `committed`，落库 `group_rulings.adopted_ids=[s1]` 而 `rulings` 表最新已是 `adopt[s2]`——两种“前后不一”都复现。
- 修复后（本代码）：同样注入下两种并发操作都被写事务挡住（`blocked: database is locked`，生产中会在 busy_timeout 内等待并在付印提交后生效）；付印按当时状态落库，世界自洽。对应断言已固化进 `tests/test_finalize_concurrency.py`。

**真实并发压测**（对运行中的服务，屏障同步双线程，两种情形各 10 轮）：

```bash
$ ROUNDS=10 python3 scripts/demo_finalize_race.py > verification/finalize_race_run.log 2>&1; echo EXIT=$?
EXIT=0
实测断言：通过 96，失败 0
```

- 情形 A（付印 × 新增相交意见）：3 轮付印先落库（200，正文含 s1；意见随后生效重组出待裁组，再付印 409 列出该组，`/final` 保持原记录）；7 轮意见先生效（付印 409 `GROUPS_UNADJUDICATED` 且列出含新意见的待裁组，`/final` 404 无新增记录）。两种串行结果都出现且均自洽。
- 情形 B（付印 × 同组改判）：5 轮按当时裁定 `adopt[s1]` 落库、5 轮按最新裁定 `adopt[s2]` 落库；每轮 `applied`、`group_rulings`、`final_text` 三者互相一致，且随后再付印都用最新裁定 `adopt[s2]`。

### 6.4 接口与文档核对

- `GET /health` → `{"status":"ok",...}`；`GET /docs` → 200（Swagger UI 页面，其 CDN 资源 `cdn.jsdelivr.net/npm/swagger-ui-dist@5` 实测 200）；`GET /openapi.json` → 14 个路径，全部在 `/docs` 可见；版本号 1.0.1；
- 嵌套别名 `/api/documents/{doc_id}/groups/{gid}/ruling` 与 `.../suggestions/{sid}/withdraw` 真实 HTTP 冒烟均 200，前缀不匹配返回 404；
- 所有 Python 文件 `py_compile` 通过；`docker-compose.yml` 通过 YAML 结构断言。

---

## 7. HTTP API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/docs` `/redoc` `/openapi.json` | 交互文档与 schema |
| POST | `/api/documents` | 录入底稿 `{title, base_text}` → 201 文档 |
| GET | `/api/documents` | 文档列表（含意见计数、是否已付印） |
| GET | `/api/documents/{doc_id}` | 文档详情 + 全部意见（含撤回） |
| POST | `/api/documents/{doc_id}/suggestions` | 提交替换意见 → 201，自动合组 |
| POST | `/api/suggestions/{sid}/withdraw` | 撤回意见（幂等），触发重组 |
| DELETE | `/api/suggestions/{sid}` | 同上（语义别名） |
| POST | `/api/documents/{doc_id}/suggestions/{sid}/withdraw` | 带文档前缀的撤回别名 |
| GET | `/api/documents/{doc_id}/groups` | 当前争议组 + 无冲突意见 + 计数 |
| POST | `/api/groups/{group_id}/ruling` | 提交裁定（adopt 子集 / reject_all） |
| POST | `/api/documents/{doc_id}/groups/{group_id}/ruling` | 带文档前缀的裁定别名 |
| GET | `/api/documents/{doc_id}/rulings` | 全部裁定历史及 `effective` |
| GET | `/api/documents/{doc_id}/ruling-returns` | 被退回的旧裁定请求留痕 |
| POST | `/api/documents/{doc_id}/finalize` | 裁完后合并出付印正文（含逐项改动核对） |
| GET | `/api/documents/{doc_id}/final` | 最近一次付印结果 |

统一错误信封：`{"error":{"code":"...","message":"...","details":{...}}}`；业务错误码包括 `DOCUMENT_NOT_FOUND`、`SUGGESTION_NOT_FOUND`、`GROUP_NOT_FOUND`、`INVALID_INTERVAL`、`ADOPT_EMPTY`、`DUPLICATE_ADOPTED_ID`、`ADOPT_NOT_GROUP_MEMBER`、`ADOPTED_SUGGESTION_INACTIVE`、`ADOPTED_INTERVALS_OVERLAP`、`REJECT_ALL_WITH_IDS`、`GROUP_STALE`（409）、`GROUPS_UNADJUDICATED`（409）、`MERGE_CONFLICT`（409）、`NO_FINALIZATION`。请求体 schema 校验失败仍由 FastAPI 返回标准 422。

---

## 8. 余项与限制（交付时如实说明）

1. **Docker Compose 未在本沙箱实际执行**：环境无 Docker 二进制与守护进程、无 root。已用同版本依赖 + 相同 uvicorn 命令完成等价真实验证，Compose/Dockerfile 仅做了静态结构校验。请在装有 Docker 的交付环境执行 `docker compose up --build`，并按第 5 节在 `/docs` 复核一次（`scripts/demo_flow.py` 与 `scripts/demo_finalize_race.py` 可直接对映射后的 8000 端口跑断言）。
2. **无登录与权限模型**：校对员/编辑以 `author`/`editor` 署名字段区分，未做认证、角色与操作鉴权；如需多用户/审计账号，可在反向代理或 FastAPI 依赖层加。
3. **底稿不可变、无文档删除**：需求只要求录入底稿与意见增撤，故 `base_text` 创建后固定；意见为软撤回（历史可查），未提供物理删除与文档删除接口。
4. **分组复杂度 O(n²)**：对单页图录（数十至数百条区间）足够且实现直观；若未来单文档上万条意见，可改为扫描线 + 区间索引。
5. **并发**：每请求独立 SQLite 连接（WAL + `busy_timeout`）。**付印已修复为单写事务**（`BEGIN IMMEDIATE` 包住读取、合并、落库全程），与提交/撤回/裁定互斥序列化，并发校改只会落在付印之前或之后；付印持锁期间并发写会短暂等待（默认 30s 超时，付印本身为毫秒级）。其余端点仍是短事务、未加跨请求全局写锁（例如两个编辑同时改判同组为“后到覆盖先到”语义），适合“多位校对员录入、一位编辑裁定”的工作流；极高并发写入可再加写锁或换 PostgreSQL。
6. **Swagger UI 资源走 FastAPI 默认 CDN**（`cdn.jsdelivr.net`）；纯离线浏览器中 /docs 的样式/脚本可能加载不全，但 `/openapi.json` 与全部 API 不依赖外网；需要完全离线时可本地化 swagger-ui-dist 静态资源。
7. 交付时运行库 `./data/proofread.db`（已被 `.gitignore` 忽略）内只有一份 `seed_demo.py` 播种的未裁定演示文档 `doc_5d515a2dea4c`，可直接在 Compose 启动后的 `/docs` 上按第 5 节试跑；评审也可 `rm -rf data` 后用 Compose 全新启动再自行播种。完整自动化实测的文档位于 `verification/demo_run.log` 与 `verification/finalize_race_run.log`（脚本每次自建独立文档，不污染播种文档）。
8. **并发校改的提示方式**：付印期间撞上校改时，服务端选择“序列化后按最新状态重新核对”而非向编辑返回专门的“请重试”错误码——相交意见先落地时编辑会收到 409 `GROUPS_UNADJUDICATED`（列出待裁组，裁完重试即可），改判先落地时付印直接按最新裁定完成。如需让前端显式感知“你看到的状态已变化”，可给 finalize 请求加 `expected_grouping_rev` 做乐观校验（本次未加，保持 API 面不变）。
