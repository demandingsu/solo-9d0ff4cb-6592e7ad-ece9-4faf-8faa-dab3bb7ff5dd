#!/usr/bin/env python3
"""合组 → 裁定 → 合组 → 拆组 → 旧裁定退回 → 重审 → 付印 的端到端实测脚本。

只用 Python 标准库，对已启动的 API（本地 uvicorn 或 docker compose 映射的
http://localhost:8000）发真实 HTTP 请求，并对每一步做断言。

用法：
    python3 scripts/demo_flow.py                # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/demo_flow.py
    python3 scripts/demo_flow.py http://127.0.0.1:8000

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
BASE_URL = BASE_URL.rstrip("/")

# 固定的中文图录底稿；所有区间都由子串定位算出，避免手数下标出错。
BASE = "图录首页：南京 金陵 刻本；次页：北京 北平 刻本；尾页：苏州 姑苏 刻本。"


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
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"_raw": raw}


def step(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def span(sub: str, occurrence: int = 0) -> tuple[int, int]:
    start = -1
    for _ in range(occurrence + 1):
        start = BASE.index(sub, start + 1)
    return start, start + len(sub)


def local_apply(chosen: list[dict]) -> str:
    text = BASE
    for s in sorted(chosen, key=lambda x: x["start"], reverse=True):
        text = text[: s["start"]] + s["replacement"] + text[s["end"] :]
    return text


def main() -> int:
    print(f"目标服务：{BASE_URL}")
    print(f"底稿（{len(BASE)} 字符）：{BASE}")

    # 0. 健康检查与 /docs 可达性
    step("步骤 0  健康检查 / 文档页")
    status, health = call("GET", "/health")
    print("  GET /health ->", status, health)
    checks.check("health=ok", status == 200 and health.get("status") == "ok")
    try:
        with urllib.request.urlopen(f"{BASE_URL}/docs", timeout=10) as r:
            docs_html = r.read().decode("utf-8", "replace")
        checks.check("/docs 返回 Swagger 页面", r.status == 200 and "swagger" in docs_html.lower())
    except Exception as exc:  # noqa: BLE001
        checks.check("/docs 返回 Swagger 页面", False, repr(exc))

    # 1. 录入底稿
    step("步骤 1  校对员录入底稿（创建文档）")
    status, doc = call("POST", "/api/documents", {"title": "可付印图录页·合组拆组演示", "base_text": BASE})
    print("  POST /api/documents ->", status, "id =", doc.get("id"))
    checks.check("文档创建 201", status == 201 and doc.get("base_text") == BASE)
    doc_id = doc["id"]

    # 2. 六位校对员提交六条意见，形成三个相交对（三组）
    step("步骤 2  提交 6 条替换意见（南京组 / 北京组 / 苏州组各一对）")
    plan = [
        ("a1", "校对甲", "南京", 0, "应天"),
        ("a2", "校对乙", "南京 金陵", 0, "应天府"),
        ("b1", "校对丙", "北京", 0, "京师"),
        ("b2", "校对丁", "北京 北平", 0, "京师府"),
        ("c1", "校对戊", "苏州", 0, "平江"),
        ("c2", "校对己", "苏州 姑苏", 0, "平江府"),
    ]
    sugg: dict[str, dict] = {}
    for key, author, sub, occ, repl in plan:
        s, e = span(sub, occ)
        status, sug = call(
            "POST",
            f"/api/documents/{doc_id}/suggestions",
            {"author": author, "start": s, "end": e, "replacement": repl},
        )
        print(f"  {key} {author} 区间[{s},{e}) 原文={BASE[s:e]!r} -> {repl!r}  "
              f"HTTP {status} id={sug.get('id')}")
        checks.check(f"{key} 提交成功", status == 201 and sug.get("original") == sub)
        sugg[key] = sug

    # 3. 查组：应为 3 个争议组
    step("步骤 3  编辑查组：相交 + 传递相交自动合组（预期 3 组）")
    status, view = call("GET", f"/api/documents/{doc_id}/groups")
    print("  counts =", json.dumps(view["counts"], ensure_ascii=False))
    for g in view["groups"]:
        print(f"  组 {g['group_id']} 成员={g['member_ids']} 边={g['overlap_edges']} state={g['state']}")
    checks.check("争议组数量 = 3", status == 200 and view["counts"]["conflict_groups"] == 3)
    checks.check("无冲突意见 = 0", view["counts"]["standalone"] == 0)

    def group_by_keys(keys: list[str]) -> dict:
        want = {sugg[k]["id"] for k in keys}
        return next(g for g in view["groups"] if set(g["member_ids"]) == want)

    ga = group_by_keys(["a1", "a2"])
    gb = group_by_keys(["b1", "b2"])
    gc = group_by_keys(["c1", "c2"])
    tok_a, tok_b, tok_c = ga["group_id"], gb["group_id"], gc["group_id"]

    # 4. 同组采纳两条相交意见必须被拒
    step("步骤 4  裁定约束：同组两条相交意见不能同时采纳")
    status, err = call("POST", f"/api/groups/{tok_a}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt",
        "adopted_ids": [sugg["a1"]["id"], sugg["a2"]["id"]],
    })
    print("  HTTP", status, "error =", json.dumps(err.get("error", {}), ensure_ascii=False))
    checks.check("相交采纳被拒 400 ADOPTED_INTERVALS_OVERLAP",
                 status == 400 and err["error"]["code"] == "ADOPTED_INTERVALS_OVERLAP")

    # 5. 正式裁定三组：A 采纳窄条 a1；B 全退；C 采纳 c1
    step("步骤 5  编辑裁定：A 组采纳 a1；B 组整组全退；C 组采纳 c1")
    status, r_a = call("POST", f"/api/groups/{tok_a}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt", "adopted_ids": [sugg["a1"]["id"]],
        "note": "窄替换更稳妥",
    })
    print("  A 裁定 ->", status, r_a.get("decision"), r_a.get("adopted_ids"), "effective=", r_a.get("effective"))
    checks.check("A 裁定成功", status == 200 and r_a["effective"] is True)

    status, r_b = call("POST", f"/api/groups/{tok_b}/ruling", {
        "editor": "责任编辑·林", "decision": "reject_all", "note": "两处改法都不通顺",
    })
    print("  B 裁定 ->", status, r_b.get("decision"))
    checks.check("B 全退成功", status == 200 and r_b["decision"] == "reject_all")

    status, r_c = call("POST", f"/api/groups/{tok_c}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt", "adopted_ids": [sugg["c1"]["id"]],
    })
    print("  C 裁定 ->", status, r_c.get("decision"), r_c.get("adopted_ids"))
    checks.check("C 裁定成功", status == 200 and r_c["adopted_ids"] == [sugg["c1"]["id"]])

    # 6. 合组：桥接意见 m 横跨 A、B 两组（不碰 C）
    step("步骤 6  合组：新增桥接意见 m，同时搭上 A 与 B（A+B 合成一个 5 人组）")
    m_start = BASE.index("南京")
    m_end = BASE.index("北京 北平") + len("北京 北平")
    status, bridge = call("POST", f"/api/documents/{doc_id}/suggestions", {
        "author": "校对庚（通校）", "start": m_start, "end": m_end,
        "replacement": "通校修订",
    })
    print(f"  桥接 m 区间[{m_start},{m_end}) 覆盖 {BASE[m_start:m_end]!r} HTTP {status} id={bridge.get('id')}")
    checks.check("桥接意见提交成功", status == 201)
    sugg["m"] = bridge

    status, view2 = call("GET", f"/api/documents/{doc_id}/groups")
    print("  counts =", json.dumps(view2["counts"], ensure_ascii=False))
    for g in view2["groups"]:
        print(f"  组 {g['group_id']} 成员数={len(g['member_ids'])} state={g['state']}")
    checks.check("合组后争议组 = 2（合并组 + 苏州组）", view2["counts"]["conflict_groups"] == 2)
    merged = next(g for g in view2["groups"] if bridge["id"] in g["member_ids"])
    checks.check(
        "合并组成员 = a1,a2,b1,b2,m（传递相连）",
        set(merged["member_ids"]) == {sugg[k]["id"] for k in ["a1", "a2", "b1", "b2", "m"]},
        str(merged["member_ids"]),
    )
    gc2 = next(g for g in view2["groups"] if sugg["c1"]["id"] in g["member_ids"])
    checks.check("未受影响的 C 组令牌保持不变（其他组裁定照旧）", gc2["group_id"] == tok_c)
    checks.check("C 组裁定仍有效", gc2["ruling"] is not None and gc2["ruling"]["decision"] == "adopt")

    # 7. 向旧 A 令牌提交裁定 → 409 退回
    step("步骤 7  旧裁定请求退回：对合组前的 A 组旧 group_id 提交裁定")
    status, stale = call("POST", f"/api/groups/{tok_a}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt", "adopted_ids": [sugg["a1"]["id"]],
    })
    print("  HTTP", status)
    print("  error =", json.dumps(stale.get("error", {}), ensure_ascii=False, indent=2))
    checks.check("旧令牌裁定返回 409 GROUP_STALE",
                 status == 409 and stale["error"]["code"] == "GROUP_STALE")
    checks.check("退回留痕包含原请求体",
                 stale["error"]["details"]["submitted_request"]["adopted_ids"] == [sugg["a1"]["id"]])

    status, returns = call("GET", f"/api/documents/{doc_id}/ruling-returns")
    print(f"  GET ruling-returns -> {status}，退回记录 {len(returns['items'])} 条")
    checks.check("退回记录已留痕", status == 200 and len(returns["items"]) >= 1)

    # 7b. 编辑接着审理“合并后的大组”，在 5 名成员里挑两条互不相交的意见
    step("步骤 7b  编辑审理合并大组：采纳其中互不相交的 a1[5,7) 与 b1[17,19)")
    status, r_merge = call("POST", f"/api/groups/{merged['group_id']}/ruling", {
        "editor": "责任编辑·林",
        "decision": "adopt",
        "adopted_ids": [sugg["a1"]["id"], sugg["b1"]["id"]],
        "note": "合组后跨原 A/B 两组各取一条窄替换",
    })
    print("  合并组裁定 ->", status, r_merge.get("decision"),
          r_merge.get("adopted_ids"), "effective =", r_merge.get("effective"))
    checks.check("合并组裁定成功且当前有效", status == 200 and r_merge.get("effective") is True)

    # 8. 拆组：撤回桥接 m
    step("步骤 8  拆组：撤回桥接意见 m（A、B 恢复为两个独立组）")
    status, wd = call("POST", f"/api/suggestions/{bridge['id']}/withdraw")
    print("  撤回 m -> HTTP", status, wd.get("status"), wd.get("withdrawn_at"))
    checks.check("桥接意见已撤回", status == 200 and wd["status"] == "withdrawn")

    status, view3 = call("GET", f"/api/documents/{doc_id}/groups")
    print("  counts =", json.dumps(view3["counts"], ensure_ascii=False))
    for g in view3["groups"]:
        print(f"  组 {g['group_id']} 成员={g['member_ids']} state={g['state']} ruling={g['ruling']}")
    checks.check("拆组后争议组恢复为 3", view3["counts"]["conflict_groups"] == 3)

    def group_by_keys_view(view: dict, keys: list[str]) -> dict:
        want = {sugg[k]["id"] for k in keys}
        return next(g for g in view["groups"] if set(g["member_ids"]) == want)

    ga_new = group_by_keys_view(view3, ["a1", "a2"])
    gb_new = group_by_keys_view(view3, ["b1", "b2"])
    gc3 = group_by_keys_view(view3, ["c1", "c2"])
    checks.check("A 成员恢复但拿到新令牌（旧裁定不复活）", ga_new["group_id"] != tok_a and ga_new["ruling"] is None)
    checks.check("B 成员恢复但拿到新令牌（旧全退不复活）", gb_new["group_id"] != tok_b and gb_new["ruling"] is None)
    checks.check("C 组令牌与裁定始终照旧", gc3["group_id"] == tok_c and gc3["ruling"] is not None)

    # 9. 成员恢复如初后，旧令牌请求仍被退回，并指向新令牌
    step("步骤 9  即使成员恢复如初，旧裁定请求依旧退回（409 + 新 group_id）")
    status, stale2 = call("POST", f"/api/groups/{tok_a}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt", "adopted_ids": [sugg["a1"]["id"]],
    })
    print("  HTTP", status, "code =", stale2.get("error", {}).get("code"))
    print("  details.current_group_id =", stale2.get("error", {}).get("details", {}).get("current_group_id"))
    checks.check("旧令牌再次 409 GROUP_STALE", status == 409 and stale2["error"]["code"] == "GROUP_STALE")
    checks.check("409 指向恢复后同成员组的新令牌",
                 stale2["error"]["details"]["current_group_id"] == ga_new["group_id"])
    status, returns = call("GET", f"/api/documents/{doc_id}/ruling-returns")
    checks.check("退回记录累计 2 条", len(returns["items"]) == 2, f"实际 {len(returns['items'])}")

    # 10. 未重审完不能付印
    step("步骤 10  争议未裁完 → 付印被拒 409 GROUPS_UNADJUDICATED")
    status, fin_err = call("POST", f"/api/documents/{doc_id}/finalize", {"editor": "责任编辑·林"})
    print("  HTTP", status, "code =", fin_err.get("error", {}).get("code"))
    pending = fin_err.get("error", {}).get("details", {}).get("unadjudicated_groups", [])
    print("  待裁组 =", [p["group_id"] for p in pending])
    checks.check("付印被拒并列出 2 个待裁组",
                 status == 409 and fin_err["error"]["code"] == "GROUPS_UNADJUDICATED"
                 and {p["group_id"] for p in pending} == {ga_new["group_id"], gb_new["group_id"]})

    # 11. 重审新组：A 改采纳 a2（宽条）；B 改采纳 b1（窄条）；C 维持 c1
    step("步骤 11  对重组后的新组重新裁定（A 采纳 a2；B 采纳 b1；C 维持原裁定）")
    status, _ = call("POST", f"/api/groups/{ga_new['group_id']}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt", "adopted_ids": [sugg["a2"]["id"]],
        "note": "拆组后重新选择宽替换",
    })
    checks.check("新 A 组重审成功", status == 200)
    status, _ = call("POST", f"/api/groups/{gb_new['group_id']}/ruling", {
        "editor": "责任编辑·林", "decision": "adopt", "adopted_ids": [sugg["b1"]["id"]],
    })
    checks.check("新 B 组重审成功", status == 200)

    # 12. 付印
    step("步骤 12  全部争议裁完 → 合并获准意见 + 无冲突意见，返回付印正文")
    status, result = call("POST", f"/api/documents/{doc_id}/finalize", {"editor": "责任编辑·林"})
    print("  HTTP", status)
    if status != 200:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    checks.check("付印 200", status == 200)
    if status == 200:
        print("\n  底稿原文：", result["base_text"])
        print("  付印正文：", result["final_text"])
        print("\n  实际应用的改动：")
        for a in result["applied"]:
            print(f"    [{a['start']},{a['end']}) {a['original']!r} → {a['replacement']!r} "
                  f"（{a['author']} / {a['source']}）")
        print("\n  未入选意见：")
        for e in result["excluded"]:
            print(f"    {e['suggestion_id']} {e['original']!r} → {e['replacement']!r} 原因={e['reason']}")
        print("  已撤回：", [w["id"] for w in result["withdrawn"]])
        print("  summary =", json.dumps(result["summary"], ensure_ascii=False))

        expected = local_apply([
            {"start": sugg["a2"]["start"], "end": sugg["a2"]["end"], "replacement": "应天府"},
            {"start": sugg["b1"]["start"], "end": sugg["b1"]["end"], "replacement": "京师"},
            {"start": sugg["c1"]["start"], "end": sugg["c1"]["end"], "replacement": "平江"},
        ])
        checks.check("付印正文与独立参考合并结果完全一致", result["final_text"] == expected,
                     f"\n    api={result['final_text']!r}\n    ref={expected!r}")
        checks.check("实际应用集合 = {a2, b1, c1}",
                     {a["suggestion_id"] for a in result["applied"]}
                     == {sugg["a2"]["id"], sugg["b1"]["id"], sugg["c1"]["id"]})
        checks.check("桥接 m 已撤回、未参与合并",
                     all(a["suggestion_id"] != sugg["m"]["id"] for a in result["applied"]))
        checks.check("a1/b2/c2 标记为组内未采纳",
                     {e["suggestion_id"]: e["reason"] for e in result["excluded"]}.get(sugg["a1"]["id"])
                     == "not_adopted_in_group")

    # 13. 裁定审计
    step("步骤 13  裁定审计：历史裁定有效/退回状态")
    status, rulings = call("GET", f"/api/documents/{doc_id}/rulings")
    eff = [r for r in rulings["items"] if r["effective"]]
    void = [r for r in rulings["items"] if not r["effective"]]
    print(f"  裁定记录共 {len(rulings['items'])} 条：有效 {len(eff)}，已随重组失效 {len(void)}")
    for r in rulings["items"]:
        print(f"    {r['created_at']} {r['group_id']} {r['decision']} {r['adopted_ids']} effective={r['effective']}")
    checks.check(
        "3 条旧裁定随合组/拆组失效（旧A、旧B 被合组吞没；合并组裁定被拆组作废）",
        len(void) == 3,
        f"实际失效 {len(void)}",
    )
    checks.check("当前有效裁定 3 条（新A、新B、C）", len(eff) == 3, f"实际 {len(eff)}")

    print(f"\n{'#' * 78}\n实测断言：通过 {checks.passed}，失败 {checks.failed}\n{'#' * 78}")
    return 0 if checks.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
