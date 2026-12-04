#!/usr/bin/env python3
"""为 /docs 手工“合组再拆组” trial 播种一份现成的演示底稿。

只创建文档与 6 条意见（3 个相交对 = 3 个争议组），不做裁定——
裁定、合组、拆组、退回、付印都留给你在 Swagger UI 上点一遍。

用法：
    python3 scripts/seed_demo.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/seed_demo.py
"""

from __future__ import annotations

import json
import sys
import urllib.request

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
BASE = "图录首页：南京 金陵 刻本；次页：北京 北平 刻本；尾页：苏州 姑苏 刻本。"


def call(method: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def span(sub: str) -> tuple[int, int]:
    i = BASE.index(sub)
    return i, i + len(sub)


def main() -> int:
    doc = call("POST", "/api/documents", {"title": "【手工试跑】合组再拆组演示页", "base_text": BASE})
    doc_id = doc["id"]
    print("=" * 80)
    print(f"已在 {BASE_URL}/docs 播种演示文档")
    print(f"文档 id : {doc_id}")
    print(f"底稿原文: {BASE}")
    print("=" * 80)

    plan = [
        ("A1", "校对甲", "南京", "应天"),
        ("A2", "校对乙", "南京 金陵", "应天府"),
        ("B1", "校对丙", "北京", "京师"),
        ("B2", "校对丁", "北京 北平", "京师府"),
        ("C1", "校对戊", "苏州", "平江"),
        ("C2", "校对己", "苏州 姑苏", "平江府"),
    ]
    ids: dict[str, str] = {}
    intervals: dict[str, tuple[int, int]] = {}
    for key, author, sub, repl in plan:
        s, e = span(sub)
        intervals[key] = (s, e)
        sug = call(
            "POST",
            f"/api/documents/{doc_id}/suggestions",
            {"author": author, "start": s, "end": e, "replacement": repl},
        )
        ids[key] = sug["id"]
        print(f"{key} {author}: [{s},{e}) {sub!r} -> {repl!r}  id={sug['id']}")

    m_start = BASE.index("南京")
    m_end = BASE.index("北京 北平") + len("北京 北平")
    print("\n" + "=" * 80)
    print("在 http://localhost:8000/docs 按下面顺序 Try it out（或用 curl）：")
    print("=" * 80)
    print(f"""
1) 查组：GET /api/documents/{{doc_id}}/groups
   预期 3 个组：A={{A1,A2}}、B={{B1,B2}}、C={{C1,C2}}，记下三个 group_id。

2) 裁定（POST /api/groups/{{group_id}}/ruling）：
   - A 组：{{"editor":"林编辑","decision":"adopt","adopted_ids":[{json.dumps(ids['A1'], ensure_ascii=False)}]}}
   - B 组：{{"editor":"林编辑","decision":"reject_all","adopted_ids":[]}}
   - C 组：{{"editor":"林编辑","decision":"adopt","adopted_ids":[{json.dumps(ids['C1'], ensure_ascii=False)}]}}
   （可先故意对 A 组提交 [A1,A2] 两条相交 id，观察 400 ADOPTED_INTERVALS_OVERLAP）

3) 合组：新增桥接意见 M（POST /api/documents/{doc_id}/suggestions），
   它的区间横跨 A、B 两组但不碰 C：
   {{"author":"校对庚","start":{m_start},"end":{m_end},"replacement":"通校修订"}}
   再 GET groups：A+B+M 合成一个 5 人组，C 组 group_id 与裁定原样保留。

4) 旧裁定退回：对步骤 2 里 A 组的旧 group_id 再提交一次 ruling，
   预期 409 GROUP_STALE；GET /api/documents/{doc_id}/ruling-returns 可见留痕。

5) 拆组：POST /api/suggestions/{'M 的 id（步骤3响应里）'}/withdraw
   再 GET groups：A、B 恢复原成员，但 group_id 都是新的、ruling 为 null；
   C 组令牌与裁定照旧。对旧 A group_id 再裁一次 → 仍 409，
   且 details.current_group_id 指向恢复后的新 A 组 id。

6) 重审并付印：对新 A 组 adopt {json.dumps(ids['A2'], ensure_ascii=False)}，
   对新 B 组 adopt {json.dumps(ids['B1'], ensure_ascii=False)}；
   然后 POST /api/documents/{doc_id}/finalize 即返回付印正文。
""")
    print("提示：想一键自动跑完并断言，执行  python3 scripts/demo_flow.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
