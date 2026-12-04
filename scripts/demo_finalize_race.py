#!/usr/bin/env python3
"""对运行中的服务并发压测“付印 × 并发校改”，验证结果始终自洽。

两种情形（与 tests/test_finalize_concurrency.py 的确定性回归对应）：
  A. 编辑点付印的同时，另一人提交与现有组相交的新意见；
  B. 编辑点付印的同时，另一人对同组改判（组内意见不变）。

每轮用屏障同步两个线程同时发请求。修复后付印全程在一个写事务内完成，
并发写被序列化到付印之前或之后，因此只允许出现两种自洽结果之一：
  · 校改先生效 → 付印按新状态处理（A：409 列出待裁组；B：用新裁定合并）；
  · 付印先落库 → 付印按当时状态生成，校改随后生效，最近一版照常可查。

只用标准库。用法：
    python3 scripts/demo_finalize_race.py                # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 ROUNDS=10 python3 scripts/demo_finalize_race.py
退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")).rstrip("/")
ROUNDS = int(os.environ.get("ROUNDS", "10"))
BASE = "abcdefghijklmnopqrstuvwxyz"
TEXT_AFTER_S1 = "XYZdefghijklmnopqrstuvwxyz"   # [0,3) abc -> XYZ
TEXT_AFTER_S2 = "abWfghijklmnopqrstuvwxyz"     # [2,5) cde -> W


class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  ✅ {name}")
        else:
            self.failed += 1
            print(f"  ❌ {name} {('—— ' + detail) if detail else ''}")


checks = Checker()


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    url = f"{BASE_URL}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"_raw": raw}


def setup_doc_with_ruled_group(title: str):
    """建文档：s1[0,3) 与 s2[2,5) 相交成组，编辑裁定 adopt[s1]。"""
    status, doc = call("POST", "/api/documents", {"title": title, "base_text": BASE})
    assert status == 201, doc
    doc_id = doc["id"]
    ids = []
    for author, start, end, repl in [("校对甲", 0, 3, "XYZ"), ("校对乙", 2, 5, "W")]:
        status, sug = call(
            "POST",
            f"/api/documents/{doc_id}/suggestions",
            {"author": author, "start": start, "end": end, "replacement": repl},
        )
        assert status == 201, sug
        ids.append(sug["id"])
    status, view = call("GET", f"/api/documents/{doc_id}/groups")
    gid = view["groups"][0]["group_id"]
    status, _ = call(
        "POST",
        f"/api/groups/{gid}/ruling",
        {"editor": "林编辑", "decision": "adopt", "adopted_ids": [ids[0]]},
    )
    assert status == 200
    return doc_id, ids[0], ids[1], gid


def race(req1, req2):
    """屏障同步并发执行两个请求，返回 [(status, body), (status, body)]（按提交顺序）。"""
    barrier = threading.Barrier(2)
    results: dict[int, tuple[int, dict]] = {}

    def run(idx, method, path, body):
        barrier.wait()
        results[idx] = call(method, path, body)

    t1 = threading.Thread(target=run, args=(0, *req1))
    t2 = threading.Thread(target=run, args=(1, *req2))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    return results[0], results[1]


def scenario_a(round_idx: int) -> None:
    """付印 × 新增相交意见。"""
    doc_id, s1, s2, gid = setup_doc_with_ruled_group(f"竞态A·第{round_idx}轮")
    (fin_status, fin), (sug_status, sug3) = race(
        ("POST", f"/api/documents/{doc_id}/finalize", {"editor": "林编辑"}),
        ("POST", f"/api/documents/{doc_id}/suggestions",
         {"author": "校对丙", "start": 1, "end": 2, "replacement": "Q"}),
    )
    checks.check(f"A{round_idx}: 并发提交返回 201", sug_status == 201, f"实际 {sug_status} {sug3}")
    if fin_status == 200:
        # 付印先落库：正文按当时状态生成；相交意见在其后生效 → 出现待裁组
        checks.check(
            f"A{round_idx}: 付印 200 且正文为当时状态（s1 已合入）",
            fin.get("final_text") == TEXT_AFTER_S1
            and [a["suggestion_id"] for a in fin["applied"]] == [s1],
            f"final_text={fin.get('final_text')!r}",
        )
        st, stored = call("GET", f"/api/documents/{doc_id}/final")
        checks.check(
            f"A{round_idx}: 最近一版照常可查且与付印响应一致",
            st == 200 and stored.get("finalization_id") == fin.get("finalization_id"),
        )
        st, view = call("GET", f"/api/documents/{doc_id}/groups")
        open_groups = [g for g in view["groups"] if g["state"] == "open"]
        checks.check(
            f"A{round_idx}: 相交意见随后生效，重组出 1 个待裁组",
            len(open_groups) == 1 and sug3.get("id") in open_groups[0]["member_ids"],
            json.dumps(view.get("counts"), ensure_ascii=False),
        )
        st2, err2 = call("POST", f"/api/documents/{doc_id}/finalize", {"editor": "林编辑"})
        checks.check(
            f"A{round_idx}: 有待裁组再付印 → 409 并列出组号",
            st2 == 409
            and err2.get("error", {}).get("code") == "GROUPS_UNADJUDICATED"
            and [g["group_id"] for g in err2["error"]["details"]["unadjudicated_groups"]]
            == [open_groups[0]["group_id"]],
            f"HTTP {st2} {json.dumps(err2, ensure_ascii=False)[:200]}",
        )
        st3, stored3 = call("GET", f"/api/documents/{doc_id}/final")
        checks.check(
            f"A{round_idx}: 失败的付印不新增记录，最近一版不变",
            st3 == 200 and stored3.get("finalization_id") == fin.get("finalization_id"),
        )
    else:
        # 相交意见先生效：付印必须 409 列出待裁组，且不新增记录
        checks.check(
            f"A{round_idx}: 相交意见先生效 → 付印 409 GROUPS_UNADJUDICATED",
            fin_status == 409 and fin.get("error", {}).get("code") == "GROUPS_UNADJUDICATED",
            f"HTTP {fin_status} {json.dumps(fin, ensure_ascii=False)[:200]}",
        )
        pending = fin.get("error", {}).get("details", {}).get("unadjudicated_groups", [])
        checks.check(
            f"A{round_idx}: 409 列出含新意见的待裁组",
            any(sug3.get("id") in g.get("member_ids", []) for g in pending),
            json.dumps(pending, ensure_ascii=False),
        )
        st, nf = call("GET", f"/api/documents/{doc_id}/final")
        checks.check(
            f"A{round_idx}: 付印失败不新增记录（/final 404 NO_FINALIZATION）",
            st == 404 and nf.get("error", {}).get("code") == "NO_FINALIZATION",
            f"HTTP {st}",
        )


def scenario_b(round_idx: int) -> None:
    """付印 × 同组改判（组内意见不变）。"""
    doc_id, s1, s2, gid = setup_doc_with_ruled_group(f"竞态B·第{round_idx}轮")
    (fin_status, fin), (rul_status, _rul) = race(
        ("POST", f"/api/documents/{doc_id}/finalize", {"editor": "林编辑"}),
        ("POST", f"/api/groups/{gid}/ruling",
         {"editor": "复审编辑", "decision": "adopt", "adopted_ids": [s2]}),
    )
    checks.check(f"B{round_idx}: 并发改判返回 200", rul_status == 200, f"实际 {rul_status}")
    checks.check(f"B{round_idx}: 付印返回 200", fin_status == 200, f"实际 {fin_status} {json.dumps(fin, ensure_ascii=False)[:200]}")
    if fin_status != 200:
        return
    applied = [a["suggestion_id"] for a in fin["applied"]]
    ruled = fin["group_rulings"][0]["adopted_ids"]
    # 正文与核对明细必须同属一个自洽快照：要么都是改判前（s1），要么都是改判后（s2）
    if applied == [s1]:
        coherent = ruled == [s1] and fin["final_text"] == TEXT_AFTER_S1
        which = "改判先生效在后：按当时裁定 adopt[s1] 落库"
    elif applied == [s2]:
        coherent = ruled == [s2] and fin["final_text"] == TEXT_AFTER_S2
        which = "改判先生效：按最新裁定 adopt[s2] 落库"
    else:
        coherent = False
        which = f"applied={applied}"
    checks.check(f"B{round_idx}: 正文与核对明细自洽（{which}）", coherent,
                 f"applied={applied} ruled={ruled} text={fin['final_text']!r}")
    st, stored = call("GET", f"/api/documents/{doc_id}/final")
    checks.check(
        f"B{round_idx}: 最近一版照常可查且与付印响应一致",
        st == 200 and stored.get("finalization_id") == fin.get("finalization_id"),
    )
    # 改判已生效：再付印必须用最新裁定 adopt[s2]
    st2, fin2 = call("POST", f"/api/documents/{doc_id}/finalize", {"editor": "林编辑"})
    checks.check(
        f"B{round_idx}: 改判后再次付印使用最新裁定 adopt[s2]",
        st2 == 200
        and [a["suggestion_id"] for a in fin2["applied"]] == [s2]
        and fin2["final_text"] == TEXT_AFTER_S2,
        f"HTTP {st2} applied={[a['suggestion_id'] for a in fin2.get('applied', [])]}",
    )


def main() -> int:
    print(f"目标服务：{BASE_URL}，每情形 {ROUNDS} 轮")
    status, health = call("GET", "/health")
    if status != 200:
        print("服务不可达，请先启动（docker compose up 或 uvicorn）。")
        return 1
    print(f"健康检查：{health}")

    for i in range(1, ROUNDS + 1):
        print(f"\n{'=' * 78}\n情形 A 第 {i} 轮：付印 × 新增相交意见\n{'=' * 78}")
        scenario_a(i)
        print(f"\n{'=' * 78}\n情形 B 第 {i} 轮：付印 × 同组改判\n{'=' * 78}")
        scenario_b(i)

    print(f"\n{'#' * 78}\n实测断言：通过 {checks.passed}，失败 {checks.failed}\n{'#' * 78}")
    return 0 if checks.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
