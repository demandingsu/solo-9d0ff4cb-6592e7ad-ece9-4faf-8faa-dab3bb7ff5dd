"""付印并发修复的回归测试（题目要求的两种“撞上付印”情形分别自测）。

被修复的缺陷：finalize 先读快照（意见/分组/最新裁定）、后写付印记录，
两步之间没有持锁。编辑点付印的同时——
  A. 另一人提交与现有组相交的新意见；或
  B. 另一人对同组改判（组内意见不变，grouping_rev 也不变），
并发写会插在“读”与“写”之间先生效，接口仍保存旧正文，核对明细与
裁定历史前后不一。

修复：finalize 全程在同一个 ``BEGIN IMMEDIATE`` 写事务内完成，并发写入
被序列化到付印之前或之后，落库内容必然反映落库当时的最新状态。

本文件用“双连接 + 在 finalize 写库前一刻注入并发操作”的方式确定性复现
竞态缝隙，不依赖线程时序；另附 API 层的自洽性测试。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile

# 必须在导入 app 之前指定独立数据库，避免污染 data/proofread.db。
_TMP_DIR = tempfile.mkdtemp(prefix="proofread-finalize-test-")
os.environ["DB_PATH"] = os.path.join(_TMP_DIR, "test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import service  # noqa: E402
from app.db import get_conn, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas import APIError, RulingCreate, SuggestionCreate  # noqa: E402

init_db()  # 服务级测试不走 lifespan，显式建表（幂等）

BASE = "abcdefghijklmnopqrstuvwxyz"
# s1[0,3)="abc"→"XYZ" 后的正文 / s2[2,5)="cde"→"W" 后的正文
TEXT_AFTER_S1 = "XYZdefghijklmnopqrstuvwxyz"
TEXT_AFTER_S2 = "abWfghijklmnopqrstuvwxyz"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# 服务层工具
# ---------------------------------------------------------------------------

def svc_setup_doc_with_ruled_group():
    """建文档：s1[0,3) 与 s2[2,5) 相交成组，编辑裁定 adopt[s1]。"""
    conn = get_conn()
    try:
        doc = service.create_document(conn, "付印并发测试页", BASE)
        doc_id = doc["id"]
        s1 = service.add_suggestion(
            conn, doc_id, SuggestionCreate(author="校对甲", start=0, end=3, replacement="XYZ")
        )
        s2 = service.add_suggestion(
            conn, doc_id, SuggestionCreate(author="校对乙", start=2, end=5, replacement="W")
        )
        gid = service.groups_view(conn, doc_id)["groups"][0]["group_id"]
        service.adjudicate(
            conn, gid, RulingCreate(editor="林编辑", decision="adopt", adopted_ids=[s1["id"]])
        )
        return doc_id, s1["id"], s2["id"], gid
    finally:
        conn.close()


def finalize_with_interleaved(monkeypatch, doc_id, concurrent_fn):
    """在 finalize 读完快照、写库前一刻，用另一条连接执行 concurrent_fn。

    返回 ``(付印结果, 并发操作结果)``；并发操作结果：
    ``"committed"`` 表示并发写在付印处理期间落了库（修复前的缺陷），
    ``"blocked"`` 表示被写事务序列化挡住（修复后的行为）。
    """
    other = get_conn()
    other.execute("PRAGMA busy_timeout = 300")  # 测试不等满 30s 默认超时
    outcome: dict[str, str] = {}
    orig = service.apply_replacements

    def spy(base_text, rows):
        # 此刻 finalize 已读完意见/分组/最新裁定，正要合并落库——并发校改插进来
        try:
            concurrent_fn(other)
        except sqlite3.OperationalError:
            other.rollback()
            outcome["result"] = "blocked"
        else:
            outcome["result"] = "committed"
        return orig(base_text, rows)

    monkeypatch.setattr(service, "apply_replacements", spy)
    fin_conn = get_conn()
    try:
        result = service.finalize_document(fin_conn, doc_id, editor="林编辑")
    finally:
        fin_conn.close()
    return result, outcome["result"], other


# ---------------------------------------------------------------------------
# 情形 A：新增相交意见 × 付印
# ---------------------------------------------------------------------------

def test_finalize_blocks_concurrent_intersecting_suggestion(monkeypatch):
    doc_id, s1, _s2, gid = svc_setup_doc_with_ruled_group()

    def concurrent_submit(conn):
        return service.add_suggestion(
            conn, doc_id, SuggestionCreate(author="校对丙", start=1, end=2, replacement="Q")
        )

    result, concurrent_outcome, other = finalize_with_interleaved(
        monkeypatch, doc_id, concurrent_submit
    )

    # 关键断言：付印处理期间，并发提交无法插队生效（修复前这里会是 committed）
    assert concurrent_outcome == "blocked"
    # 落库内容按当时状态生成：s1 被合入，正文与核对明细一致
    assert result["final_text"] == TEXT_AFTER_S1
    assert [a["suggestion_id"] for a in result["applied"]] == [s1]
    assert result["group_rulings"][0]["group_id"] == gid

    # 付印提交后，同一并发提交重试即成功（被序列化到付印之后）
    sug3 = service.add_suggestion(
        other, doc_id, SuggestionCreate(author="校对丙", start=1, end=2, replacement="Q")
    )
    view = service.groups_view(other, doc_id)
    assert view["counts"]["open_groups"] == 1
    new_gid = view["groups"][0]["group_id"]
    assert new_gid != gid and sug3["id"] in view["groups"][0]["member_ids"]

    # 已落库的付印记录不受后续校改影响，最近一版照常可查
    stored = service.latest_finalization(other, doc_id)
    assert stored["finalization_id"] == result["finalization_id"]
    assert stored["final_text"] == TEXT_AFTER_S1

    # 出现待裁组后再付印：409 并列出组号；失败不新增记录
    fin_conn = get_conn()
    try:
        with pytest.raises(APIError) as exc_info:
            service.finalize_document(fin_conn, doc_id, editor="林编辑")
    finally:
        fin_conn.close()
    err = exc_info.value
    assert err.status_code == 409 and err.code == "GROUPS_UNADJUDICATED"
    assert [g["group_id"] for g in err.details["unadjudicated_groups"]] == [new_gid]
    stored_after = service.latest_finalization(other, doc_id)
    assert stored_after["finalization_id"] == result["finalization_id"]
    other.close()


# ---------------------------------------------------------------------------
# 情形 B：同组改判 × 付印（组内意见不变，grouping_rev 不变）
# ---------------------------------------------------------------------------

def test_finalize_blocks_concurrent_rejudge_same_group(monkeypatch):
    doc_id, s1, s2, gid = svc_setup_doc_with_ruled_group()
    rev_before = service.document_detail(get_conn(), doc_id)["grouping_rev"]

    def concurrent_rejudge(conn):
        return service.adjudicate(
            conn, gid, RulingCreate(editor="复审编辑", decision="adopt", adopted_ids=[s2])
        )

    result, concurrent_outcome, other = finalize_with_interleaved(
        monkeypatch, doc_id, concurrent_rejudge
    )

    # 改判无法插队：本次落库按当时最新裁定 adopt[s1] 生成
    assert concurrent_outcome == "blocked"
    assert result["final_text"] == TEXT_AFTER_S1
    assert result["group_rulings"][0]["adopted_ids"] == [s1]

    # 改判随后生效：同组、同令牌、成员不变，grouping_rev 也不变
    service.adjudicate(
        other, gid, RulingCreate(editor="复审编辑", decision="adopt", adopted_ids=[s2])
    )
    rev_after = service.document_detail(other, doc_id)["grouping_rev"]
    assert rev_after == rev_before  # 改判不触发重组，仅靠版本号根本发现不了

    # 再付印：必须按最新有效裁定生成 —— 即使改判前后组内意见没变
    fin_conn = get_conn()
    try:
        result2 = service.finalize_document(fin_conn, doc_id, editor="林编辑")
    finally:
        fin_conn.close()
    assert result2["final_text"] == TEXT_AFTER_S2
    assert [a["suggestion_id"] for a in result2["applied"]] == [s2]
    assert result2["group_rulings"][0]["adopted_ids"] == [s2]
    assert result2["group_rulings"][0]["editor"] == "复审编辑"

    # 最近一版照常可查，且就是最新一版
    stored = service.latest_finalization(other, doc_id)
    assert stored["finalization_id"] == result2["finalization_id"]
    assert stored["final_text"] == TEXT_AFTER_S2
    other.close()


# ---------------------------------------------------------------------------
# API 层：改判后付印用最新裁定 / 失败不新增记录
# ---------------------------------------------------------------------------

def _create_doc(client, base_text=BASE, title="API 付印测试页"):
    r = client.post("/api/documents", json={"title": title, "base_text": base_text})
    assert r.status_code == 201, r.text
    return r.json()


def _add_sug(client, doc_id, author, start, end, replacement):
    r = client.post(
        f"/api/documents/{doc_id}/suggestions",
        json={"author": author, "start": start, "end": end, "replacement": replacement},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _groups(client, doc_id):
    r = client.get(f"/api/documents/{doc_id}/groups")
    assert r.status_code == 200, r.text
    return r.json()


def _ruling(client, group_id, editor, decision, adopted_ids=None):
    return client.post(
        f"/api/groups/{group_id}/ruling",
        json={
            "editor": editor,
            "decision": decision,
            "adopted_ids": adopted_ids or [],
            "note": "",
        },
    )


def test_finalize_uses_latest_ruling_after_rejudge(client):
    """同组改判（成员与 grouping_rev 均不变）后，付印必须用最新裁定。"""
    doc = _create_doc(client)
    s1 = _add_sug(client, doc["id"], "校对甲", 0, 3, "XYZ")
    s2 = _add_sug(client, doc["id"], "校对乙", 2, 5, "W")
    gid = _groups(client, doc["id"])["groups"][0]["group_id"]
    assert _ruling(client, gid, "林编辑", "adopt", [s1["id"]]).status_code == 200

    rev_before = client.get(f"/api/documents/{doc['id']}").json()["grouping_rev"]
    # 改判：同一组、同一令牌，改采纳 s2
    r2 = _ruling(client, gid, "复审编辑", "adopt", [s2["id"]])
    assert r2.status_code == 200, r2.text
    rev_after = client.get(f"/api/documents/{doc['id']}").json()["grouping_rev"]
    assert rev_after == rev_before  # 改判不触发重组
    assert _groups(client, doc["id"])["groups"][0]["group_id"] == gid  # 令牌不变

    done = client.post(f"/api/documents/{doc['id']}/finalize", json={"editor": "林编辑"})
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["final_text"] == TEXT_AFTER_S2
    assert [a["suggestion_id"] for a in body["applied"]] == [s2["id"]]
    assert body["group_rulings"][0]["adopted_ids"] == [s2["id"]]
    assert body["group_rulings"][0]["editor"] == "复审编辑"
    reasons = {e["suggestion_id"]: e["reason"] for e in body["excluded"]}
    assert reasons[s1["id"]] == "not_adopted_in_group"

    # 再改判为整组全退 → 再付印 → 正文回到底稿原文
    assert _ruling(client, gid, "复审编辑", "reject_all").status_code == 200
    done2 = client.post(f"/api/documents/{doc['id']}/finalize", json={})
    assert done2.status_code == 200, done2.text
    assert done2.json()["final_text"] == BASE
    got = client.get(f"/api/documents/{doc['id']}/final")
    assert got.status_code == 200
    assert got.json()["finalization_id"] == done2.json()["finalization_id"]


def test_failed_finalize_adds_no_record_and_latest_stays_queryable(client):
    """付印失败（有待裁组）不新增记录，最近一次成功付印照常可查。"""
    doc = _create_doc(client)
    s1 = _add_sug(client, doc["id"], "校对甲", 0, 3, "XYZ")
    _add_sug(client, doc["id"], "校对乙", 2, 5, "W")
    gid = _groups(client, doc["id"])["groups"][0]["group_id"]
    assert _ruling(client, gid, "林编辑", "adopt", [s1["id"]]).status_code == 200

    ok = client.post(f"/api/documents/{doc['id']}/finalize", json={"editor": "林编辑"})
    assert ok.status_code == 200, ok.text
    first = ok.json()
    assert first["final_text"] == TEXT_AFTER_S1

    # 另一人提交相交意见 → 原组重组出待裁组
    s3 = _add_sug(client, doc["id"], "校对丙", 1, 2, "Q")
    view = _groups(client, doc["id"])
    assert view["counts"]["open_groups"] == 1
    new_gid = view["groups"][0]["group_id"]
    assert new_gid != gid

    # 付印被拒：409 并列出待裁组号
    blocked = client.post(f"/api/documents/{doc['id']}/finalize", json={"editor": "林编辑"})
    assert blocked.status_code == 409
    err = blocked.json()["error"]
    assert err["code"] == "GROUPS_UNADJUDICATED"
    assert [g["group_id"] for g in err["details"]["unadjudicated_groups"]] == [new_gid]

    # 失败不新增记录：/final 与文档详情仍指向第一次付印
    got = client.get(f"/api/documents/{doc['id']}/final")
    assert got.status_code == 200
    assert got.json()["finalization_id"] == first["finalization_id"]
    assert got.json()["final_text"] == first["final_text"]
    detail = client.get(f"/api/documents/{doc['id']}").json()
    assert detail["last_finalization_id"] == first["finalization_id"]
    assert detail["final_text"] == first["final_text"]

    # 裁掉新组后可再次付印成功，最近一版随之更新
    assert _ruling(client, new_gid, "林编辑", "adopt", [s3["id"]]).status_code == 200
    done = client.post(f"/api/documents/{doc['id']}/finalize", json={"editor": "林编辑"})
    assert done.status_code == 200, done.text
    assert [a["suggestion_id"] for a in done.json()["applied"]] == [s3["id"]]
    got2 = client.get(f"/api/documents/{doc['id']}/final")
    assert got2.json()["finalization_id"] == done.json()["finalization_id"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
