"""端到端 API 测试：用 FastAPI TestClient + 临时 SQLite。

运行（项目根目录，已安装 fastapi/httpx/pytest 的环境）：
    python -m pytest tests/ -q
"""

from __future__ import annotations

import json
import os
import tempfile

# 必须在导入 app 之前指定独立数据库，避免污染 data/proofread.db。
_TMP_DIR = tempfile.mkdtemp(prefix="proofread-test-")
os.environ["DB_PATH"] = os.path.join(_TMP_DIR, "test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def post_json(client, path, payload):
    return client.post(path, json=payload)


def create_doc(client, base_text="abcdefghijklmnopqrstuvwxyz", title="测试图录页"):
    r = post_json(client, "/api/documents", {"title": title, "base_text": base_text})
    assert r.status_code == 201, r.text
    return r.json()


def add_sug(client, doc_id, author, start, end, replacement):
    r = post_json(
        client,
        f"/api/documents/{doc_id}/suggestions",
        {"author": author, "start": start, "end": end, "replacement": replacement},
    )
    assert r.status_code == 201, r.text
    return r.json()


def groups(client, doc_id):
    r = client.get(f"/api/documents/{doc_id}/groups")
    assert r.status_code == 200, r.text
    return r.json()


def ruling(client, group_id, editor, decision, adopted_ids=None, note=""):
    return post_json(
        client,
        f"/api/groups/{group_id}/ruling",
        {
            "editor": editor,
            "decision": decision,
            "adopted_ids": adopted_ids or [],
            "note": note,
        },
    )


def apply_expected(base, chosen):
    """独立的参考合并实现：降序替换。"""
    text = base
    for s in sorted(chosen, key=lambda x: x["start"], reverse=True):
        text = text[: s["start"]] + s["replacement"] + text[s["end"] :]
    return text


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------

def test_health_and_docs(client):
    assert client.get("/health").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"].endswith("/docs")


def test_invalid_interval_rejected(client):
    doc = create_doc(client, base_text="一二三四五")
    resp = post_json(
        client,
        f"/api/documents/{doc['id']}/suggestions",
        {"author": "甲", "start": 3, "end": 9, "replacement": "X"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_INTERVAL"

    # start == end：区间为空，业务校验 400
    resp_empty = post_json(
        client,
        f"/api/documents/{doc['id']}/suggestions",
        {"author": "甲", "start": 2, "end": 2, "replacement": "X"},
    )
    assert resp_empty.status_code == 400
    assert resp_empty.json()["error"]["code"] == "INVALID_INTERVAL"

    # end=0 违反 pydantic 约束 → 422
    resp2 = post_json(
        client,
        f"/api/documents/{doc['id']}/suggestions",
        {"author": "甲", "start": 0, "end": 0, "replacement": "X"},
    )
    assert resp2.status_code == 422


def test_document_not_found(client):
    assert client.get("/api/documents/doc_nope").status_code == 404
    assert client.get("/api/documents/doc_nope/groups").status_code == 404


# ---------------------------------------------------------------------------
# 合组：直接相交 + 传递相连
# ---------------------------------------------------------------------------

def test_transitive_grouping_and_standalone(client):
    doc = create_doc(client, base_text="0123456789")
    s1 = add_sug(client, doc["id"], "甲", 0, 3, "X")   # [0,3)
    s2 = add_sug(client, doc["id"], "乙", 2, 5, "Y")   # 与 s1 相交
    s3 = add_sug(client, doc["id"], "丙", 4, 7, "Z")   # 与 s2 相交，经 s2 连通 s1
    s4 = add_sug(client, doc["id"], "丁", 8, 9, "W")   # 无冲突

    view = groups(client, doc["id"])
    assert view["counts"]["conflict_groups"] == 1
    assert view["counts"]["standalone"] == 1
    g = view["groups"][0]
    assert set(g["member_ids"]) == {s1["id"], s2["id"], s3["id"]}
    assert len(g["overlap_edges"]) >= 2  # (s1,s2) 与 (s2,s3)
    assert [m["id"] for m in view["standalone_suggestions"]] == [s4["id"]]

    # 同组内采纳两条相交意见 → 拒绝
    bad = ruling(client, g["group_id"], "编辑", "adopt", [s1["id"], s2["id"]])
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "ADOPTED_INTERVALS_OVERLAP"
    assert bad.json()["error"]["details"]["overlapping_pairs"] == [
        sorted([s1["id"], s2["id"]])
    ]

    # 采纳组内互不相交的 s1 与 s3（[0,3) 与 [4,7)）
    ok = ruling(client, g["group_id"], "编辑", "adopt", [s1["id"], s3["id"]], "各取一段")
    assert ok.status_code == 200, ok.text
    assert ok.json()["effective"] is True

    # reject_all 不允许带 id
    other = create_doc(client, base_text="abcdef")
    t1 = add_sug(client, other["id"], "甲", 0, 3, "A")
    t2 = add_sug(client, other["id"], "乙", 2, 5, "B")
    g2 = groups(client, other["id"])["groups"][0]
    bad2 = ruling(client, g2["group_id"], "编", "reject_all", [t1["id"]])
    assert bad2.status_code == 400 and bad2.json()["error"]["code"] == "REJECT_ALL_WITH_IDS"
    ok2 = ruling(client, g2["group_id"], "编", "reject_all")
    assert ok2.status_code == 200


# ---------------------------------------------------------------------------
# 合组 → 拆组：旧裁定退回、成员恢复也不复活、其他组照旧
# ---------------------------------------------------------------------------

def test_merge_split_invalidation_and_other_groups_preserved(client):
    base = "abcdefghijklmnopqrstuvwxyz"
    doc = create_doc(client, base_text=base)

    # G1 = {g1a[0,2), g1b[1,4)}
    g1a = add_sug(client, doc["id"], "甲", 0, 2, "AB")
    g1b = add_sug(client, doc["id"], "乙", 1, 4, "BCD")
    # G2 = {g2a[10,12), g2b[11,14)}
    g2a = add_sug(client, doc["id"], "丙", 10, 12, "KL")
    g2b = add_sug(client, doc["id"], "丁", 11, 14, "LMN")
    # G3（全程不参与合组）= {g3a[20,22), g3b[21,24)}
    g3a = add_sug(client, doc["id"], "戊", 20, 22, "UV")
    g3b = add_sug(client, doc["id"], "己", 21, 24, "VWX")

    view = groups(client, doc["id"])
    assert view["counts"]["conflict_groups"] == 3
    by_members = {frozenset(g["member_ids"]): g for g in view["groups"]}
    tok_g1 = by_members[frozenset({g1a["id"], g1b["id"]})]["group_id"]
    tok_g2 = by_members[frozenset({g2a["id"], g2b["id"]})]["group_id"]
    tok_g3 = by_members[frozenset({g3a["id"], g3b["id"]})]["group_id"]

    assert ruling(client, tok_g1, "主编", "adopt", [g1a["id"]]).status_code == 200
    assert ruling(client, tok_g2, "主编", "reject_all").status_code == 200
    assert ruling(client, tok_g3, "主编", "adopt", [g3a["id"]]).status_code == 200

    # 合组：桥接意见 [2,11) 同时搭上 G1 与 G2
    bridge = add_sug(client, doc["id"], "校对庚", 2, 11, "BRIDGE")
    view = groups(client, doc["id"])
    assert view["counts"]["conflict_groups"] == 2
    merged = next(g for g in view["groups"] if bridge["id"] in g["member_ids"])
    assert set(merged["member_ids"]) == {
        g1a["id"], g1b["id"], g2a["id"], g2b["id"], bridge["id"]
    }
    g3_now = next(g for g in view["groups"] if g3a["id"] in g["member_ids"])
    # 其他组令牌与裁定照旧
    assert g3_now["group_id"] == tok_g3
    assert g3_now["ruling"]["decision"] == "adopt"
    assert g3_now["ruling"]["adopted_ids"] == [g3a["id"]]

    # 向旧 G1 令牌提交裁定 → 409 退回并留痕
    stale = ruling(client, tok_g1, "主编", "adopt", [g1a["id"]])
    assert stale.status_code == 409
    body = stale.json()["error"]
    assert body["code"] == "GROUP_STALE"
    assert body["details"]["reason"] == "group_reorganized"
    assert body["details"]["submitted_request"]["decision"] == "adopt"
    returns = client.get(f"/api/documents/{doc['id']}/ruling-returns").json()["items"]
    assert len(returns) == 1 and returns[0]["group_id"] == tok_g1

    # 拆组：撤回桥接
    w = client.post(f"/api/suggestions/{bridge['id']}/withdraw")
    assert w.status_code == 200 and w.json()["status"] == "withdrawn"

    view = groups(client, doc["id"])
    assert view["counts"]["conflict_groups"] == 3
    by_members = {frozenset(g["member_ids"]): g for g in view["groups"]}
    g1_new = by_members[frozenset({g1a["id"], g1b["id"]})]
    g2_new = by_members[frozenset({g2a["id"], g2b["id"]})]
    g3_after = by_members[frozenset({g3a["id"], g3b["id"]})]
    # 成员恢复如初，但令牌是新的、旧裁定不复活
    assert g1_new["group_id"] != tok_g1
    assert g2_new["group_id"] != tok_g2
    assert g1_new["state"] == "open" and g1_new["ruling"] is None
    assert g2_new["state"] == "open" and g2_new["ruling"] is None
    # 未受影响的 G3 照旧
    assert g3_after["group_id"] == tok_g3
    assert g3_after["ruling"]["decision"] == "adopt"

    # 再次对旧令牌提交 → 仍 409，且 details 指向恢复后同成员组的新令牌
    stale2 = ruling(client, tok_g1, "主编", "adopt", [g1a["id"]])
    assert stale2.status_code == 409
    d2 = stale2.json()["error"]["details"]
    assert d2["current_group_id"] == g1_new["group_id"]
    returns = client.get(f"/api/documents/{doc['id']}/ruling-returns").json()["items"]
    assert len(returns) == 2

    # 未重审前付印 → 409 并列明未裁组
    fin = client.post(f"/api/documents/{doc['id']}/finalize", json={})
    assert fin.status_code == 409
    assert fin.json()["error"]["code"] == "GROUPS_UNADJUDICATED"
    pending = fin.json()["error"]["details"]["unadjudicated_groups"]
    pending_tokens = {p["group_id"] for p in pending}
    assert pending_tokens == {g1_new["group_id"], g2_new["group_id"]}

    # 重审新组：G1 改采纳 g1b；G2 改采纳 g2a（此前是全退）
    assert ruling(client, g1_new["group_id"], "主编", "adopt", [g1b["id"]]).status_code == 200
    assert ruling(client, g2_new["group_id"], "主编", "adopt", [g2a["id"]]).status_code == 200

    # 付印
    done = client.post(f"/api/documents/{doc['id']}/finalize", json={"editor": "主编"})
    assert done.status_code == 200, done.text
    result = done.json()
    chosen = [
        {"start": g1b["start"], "end": g1b["end"], "replacement": g1b["replacement"]},
        {"start": g2a["start"], "end": g2a["end"], "replacement": g2a["replacement"]},
        {"start": g3a["start"], "end": g3a["end"], "replacement": g3a["replacement"]},
    ]
    assert result["final_text"] == apply_expected(base, chosen)
    assert {a["suggestion_id"] for a in result["applied"]} == {
        g1b["id"], g2a["id"], g3a["id"]
    }
    assert result["summary"]["groups_adjudicated"] == 3
    # 撤回的桥接出现在 withdrawn 列表，不参与合并
    assert {w_["id"] for w_ in result["withdrawn"]} == {bridge["id"]}
    # 被排除意见带原因
    reasons = {e["suggestion_id"]: e["reason"] for e in result["excluded"]}
    assert reasons[g1a["id"]] == "not_adopted_in_group"
    assert reasons[g2b["id"]] == "not_adopted_in_group"
    assert reasons[g3b["id"]] == "not_adopted_in_group"

    # GET /final 取到同一份付印结果
    got = client.get(f"/api/documents/{doc['id']}/final")
    assert got.status_code == 200 and got.json()["finalization_id"] == result["finalization_id"]

    # 裁定历史里旧裁定标记为非有效
    rulings = client.get(f"/api/documents/{doc['id']}/rulings").json()["items"]
    by_id = {r["id"]: r for r in rulings}
    old_g1_rulings = [r for r in rulings if r["group_id"] == tok_g1]
    assert old_g1_rulings and all(r["effective"] is False for r in old_g1_rulings)
    g3_rulings = [r for r in rulings if r["group_id"] == tok_g3]
    assert all(r["effective"] is True for r in g3_rulings)


# ---------------------------------------------------------------------------
# 无冲突意见自动并入 + 全退组不贡献文本
# ---------------------------------------------------------------------------

def test_finalize_auto_includes_conflict_free_and_reject_all(client):
    doc = create_doc(client, base_text="甲乙丙丁戊己庚辛")
    lone = add_sug(client, doc["id"], "校对A", 0, 1, "甲一")  # 不与任何区间相交
    x1 = add_sug(client, doc["id"], "校对B", 4, 6, "X1")     # 辛? positions: 甲0乙1丙2丁3戊4己5庚6辛7
    x2 = add_sug(client, doc["id"], "校对C", 5, 7, "X2")     # 与 x1 相交
    view = groups(client, doc["id"])
    assert view["counts"]["conflict_groups"] == 1
    g = view["groups"][0]
    assert ruling(client, g["group_id"], "编辑", "reject_all").status_code == 200

    done = client.post(f"/api/documents/{doc['id']}/finalize", json={})
    assert done.status_code == 200, done.text
    # 只有 lone 被合入：[0,1) 甲 -> 甲一；争议组全退，原文 4..7 保留“戊己庚”
    assert done.json()["final_text"] == "甲一" + "甲乙丙丁戊己庚辛"[1:]
    assert [a["suggestion_id"] for a in done.json()["applied"]] == [lone["id"]]
    assert done.json()["summary"]["conflict_free_auto"] == 1


def test_withdraw_is_idempotent_and_delete_alias(client):
    doc = create_doc(client)
    s = add_sug(client, doc["id"], "甲", 0, 2, "AA")
    r1 = client.post(f"/api/suggestions/{s['id']}/withdraw")
    assert r1.status_code == 200 and r1.json()["status"] == "withdrawn"
    rev_after_first = client.get(f"/api/documents/{doc['id']}").json()["grouping_rev"]
    r2 = client.post(f"/api/suggestions/{s['id']}/withdraw")
    assert r2.status_code == 200 and r2.json()["status"] == "withdrawn"
    rev_after_second = client.get(f"/api/documents/{doc['id']}").json()["grouping_rev"]
    assert rev_after_first == rev_after_second  # 幂等撤回不再 bump

    s2 = add_sug(client, doc["id"], "乙", 5, 8, "BBB")
    rd = client.delete(f"/api/suggestions/{s2['id']}")
    assert rd.status_code == 200 and rd.json()["status"] == "withdrawn"
    assert client.post("/api/suggestions/sug_missing/withdraw").status_code == 404


def test_openapi_contains_key_paths(client):
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for p in [
        "/api/documents",
        "/api/documents/{doc_id}/suggestions",
        "/api/suggestions/{suggestion_id}/withdraw",
        "/api/documents/{doc_id}/groups",
        "/api/groups/{group_id}/ruling",
        "/api/documents/{doc_id}/finalize",
    ]:
        assert p in paths, p


def test_nested_route_aliases(client):
    doc = create_doc(client, base_text="abcdefgh")
    s1 = add_sug(client, doc["id"], "甲", 0, 3, "AAA")
    s2 = add_sug(client, doc["id"], "乙", 2, 5, "BBB")
    g = groups(client, doc["id"])["groups"][0]

    # 嵌套裁定别名
    r = post_json(
        client,
        f"/api/documents/{doc['id']}/groups/{g['group_id']}/ruling",
        {"editor": "编", "decision": "reject_all"},
    )
    assert r.status_code == 200, r.text
    # 文档前缀与令牌不匹配 → 404
    other = create_doc(client)
    r_mismatch = post_json(
        client,
        f"/api/documents/{other['id']}/groups/{g['group_id']}/ruling",
        {"editor": "编", "decision": "reject_all"},
    )
    assert r_mismatch.status_code == 404

    # 嵌套撤回别名
    rw = client.post(
        f"/api/documents/{doc['id']}/suggestions/{s1['id']}/withdraw"
    )
    assert rw.status_code == 200 and rw.json()["status"] == "withdrawn"
    rw_missing = client.post(
        f"/api/documents/{doc['id']}/suggestions/sug_nope/withdraw"
    )
    assert rw_missing.status_code == 404


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
