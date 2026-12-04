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
| Docker Compose 启动 + /docs 试合组再拆组 | 提供 Compose 与播种/实测脚本（见第 3、4 节）；已在本地用与镜像相同的 uvicorn 命令和锁定依赖完成真实 HTTP 全流程实测（第 5 节） |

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
付印：所有当前组都有最新有效裁定 → 合并 → final_text
```

因为“恢复后的同成员集合”在拆组后找不到 `is_current=1` 的旧令牌（旧令牌在合组时已置 0），所以**即使成员 id 集合一模一样，也会拿到新令牌、必须重审**——这正是题目要求的“旧裁定请求也要退回”。

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 路由、异常信封、CORS、健康检查、/docs
│   ├── schemas.py     # 请求模型与 APIError
│   ├── db.py          # SQLite 连接、建表 schema、id/时间工具（DB_PATH 可配）
│   ├── grouping.py    # 半开区间相交、并查集连通分量、降序替换
│   └── service.py     # 业务逻辑：录入、撤回、reconcile、裁定/退回、付印
├── scripts/
│   ├── seed_demo.py   # 播种一份现成的 3 组演示底稿并打印 /docs 操作单（纯标准库）
│   └── demo_flow.py   # 全自动“合组→裁定→合组→旧裁定退回→拆组→再退回→重审→付印”断言脚本
├── tests/
│   └── test_api.py     # 9 个 pytest 用例（TestClient + 临时 SQLite）
├── verification/
│   ├── demo_run.log    # 最近一次对真实 HTTP 服务的完整实测实录（42 断言全过）
│   └── seed_output.txt # seed_demo 的一次实际输出（含真实 id 与区间）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt    # 与本地实测同版本锁定
├── .dockerignore / .gitignore
└── README.md
```

---

## 3. 用 Docker Compose 启动（题目指定方式）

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

## 4. 在 /docs 试一次“合组再拆组”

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

> 交付时本工作区的 `./data/proofread.db` 已用最终代码播种好一份这样的**未裁定**演示文档：doc id `doc_78262913888f`，三个组为 `grp_a1dd43b2ec4c`（A 南京）、`grp_a14ad21db981`（B 北京）、`grp_5998de9c23a8`（C 苏州），完整 id 与操作单见 `verification/seed_output.txt`。若用全新环境（或先 `rm -rf data`），启动后执行 `python3 scripts/seed_demo.py` 会生成当次新 id。

### 方式 B：一键自动实测（等价于把上面的点击全部断言一遍）

```bash
python3 scripts/demo_flow.py            # 默认 http://127.0.0.1:8000
# 或 BASE_URL=http://localhost:8000 python3 scripts/demo_flow.py
```

脚本会自建一份独立文档，完整走 13 个步骤并对 42 个检查点断言，退出码 0 表示全过。

---

## 5. 实测结果（交付前已真实执行）

> 说明：当前构建沙箱**没有 Docker CLI/守护进程**（`command -v docker` 为空、无 `/var/run/docker.sock`，自身运行在容器内且无 root），因此未能在本沙箱实际执行 `docker compose up`。作为等价验证，我用 `requirements.txt` 锁定的**同一批版本**在 Python 3.11.2（x86_64，Debian 12）本地安装依赖，并以 Dockerfile 中完全相同的启动命令 `uvicorn app.main:app --host 0.0.0.0 --port 8000`（本地绑 127.0.0.1）真实起服，再用 HTTP 客户端打真实接口。Compose 文件已用 PyYAML 做结构校验（服务/端口/`DB_PATH`/bind 卷/healthcheck 齐全），Dockerfile 仅 `pip install -r requirements.txt` + 拷贝 `app/` + 同一 uvicorn 命令，依赖均有 cp311/manylinux x86_64 wheel。

### 5.1 自动化测试

```bash
$ HOME=/tmp/piphome python3 -m pytest tests/ -q
9 passed, 1 warning in 1.60s
```

连跑 3 次均 `8→`（加别名用例后为 **9 passed**）稳定。覆盖：健康/文档页/OpenAPI、区间校验、传递合组与单分量、相交采纳 400、合组→拆组令牌失效与“恢复不复活”、旧裁定 409 与退回留痕、其他组令牌/裁定不变、未裁完 409、重审后付印与独立参考实现逐字一致、全退组不贡献文本、无冲突意见自动并入、撤回幂等与 DELETE 别名、嵌套路由别名。

### 5.2 端到端合组再拆组（对运行中的服务发真实 HTTP）

```bash
$ python3 scripts/demo_flow.py > verification/demo_run.log 2>&1; echo EXIT=$?
EXIT=0
实测断言：通过 42，失败 0
```

关键实测记录（完整输出见 `verification/demo_run.log`）：

- 初始 6 条意见 → `counts={"conflict_groups":3,"open_groups":3,...}`；
- 故意采纳相交的 `[a1,a2]` → `400 ADOPTED_INTERVALS_OVERLAP`，`overlapping_pairs` 正确；
- 三组裁定后，加桥接 M `[5,22)` → `conflict_groups=2`，合并组 5 成员 `{a1,a2,b1,b2,m}`；苏州组 `grp_a24…` 令牌与 adopt 裁定原样保留；
- 对合组前旧 A 令牌裁定 → `409 GROUP_STALE`，details 回显 `submitted_request` 并生成 `ret_…` 退回记录；
- 撤回 M 拆组 → 恢复 3 组；新 A=`grp_d211…`、新 B=`grp_11e1…` 均为新令牌且 `ruling=null`，C 仍是 `grp_a24…` 且裁定有效；
- 对旧 A 令牌再次裁定 → 仍 `409`，且 `details.current_group_id=grp_d21156bea930`（即恢复后同成员组的新令牌）；退回记录累计 2 条；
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

### 5.3 接口与文档核对

- `GET /health` → `{"status":"ok",...}`；`GET /docs` → 200（Swagger UI 页面，其 CDN 资源 `cdn.jsdelivr.net/npm/swagger-ui-dist@5` 实测 200）；`GET /openapi.json` → 14 个路径，全部在 `/docs` 可见；
- 嵌套别名 `/api/documents/{doc_id}/groups/{gid}/ruling` 与 `.../suggestions/{sid}/withdraw` 真实 HTTP 冒烟均 200，前缀不匹配返回 404；
- 所有 Python 文件 `py_compile` 通过；`docker-compose.yml` 通过 YAML 结构断言。

---

## 6. HTTP API 一览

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

## 7. 余项与限制（交付时如实说明）

1. **Docker Compose 未在本沙箱实际执行**：环境无 Docker 二进制与守护进程、无 root。已用同版本依赖 + 相同 uvicorn 命令完成等价真实验证，Compose/Dockerfile 仅做了静态结构校验。请在装有 Docker 的交付环境执行 `docker compose up --build`，并按第 4 节在 `/docs` 复核一次（`scripts/demo_flow.py` 可直接对映射后的 8000 端口跑断言）。
2. **无登录与权限模型**：校对员/编辑以 `author`/`editor` 署名字段区分，未做认证、角色与操作鉴权；如需多用户/审计账号，可在反向代理或 FastAPI 依赖层加。
3. **底稿不可变、无文档删除**：需求只要求录入底稿与意见增撤，故 `base_text` 创建后固定；意见为软撤回（历史可查），未提供物理删除与文档删除接口。
4. **分组复杂度 O(n²)**：对单页图录（数十至数百条区间）足够且实现直观；若未来单文档上万条意见，可改为扫描线 + 区间索引。
5. **并发**：每请求独立 SQLite 连接（WAL + `busy_timeout`），写入短事务；未加跨请求全局写锁，适合“多位校对员录入、一位编辑裁定”的工作流，极高并发写入可再加写锁或换 PostgreSQL。
6. **Swagger UI 资源走 FastAPI 默认 CDN**（`cdn.jsdelivr.net`）；纯离线浏览器中 /docs 的样式/脚本可能加载不全，但 `/openapi.json` 与全部 API 不依赖外网；需要完全离线时可本地化 swagger-ui-dist 静态资源。
7. 交付时运行库 `./data/proofread.db`（已被 `.gitignore` 忽略）内只有一份 `seed_demo.py` 播种的未裁定演示文档 `doc_78262913888f`，可直接在 Compose 启动后的 `/docs` 上按第 4 节试跑；评审也可 `rm -rf data` 后用 Compose 全新启动再自行播种。完整自动化实测的文档位于 `verification/demo_run.log`（脚本每次自建独立文档，不污染播种文档）。
