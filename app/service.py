"""合校业务逻辑：底稿、意见、动态合组、裁定生命周期、付印合并。

关键不变量
----------
1. 争议组由 active 意见的区间相交连通分量实时算出（传递相连也同组）。
2. 每个当前争议组对应一个 ``group_tokens`` 令牌；reconcile 时：
   - 成员签名与某个“当前令牌”完全一致 → 复用该令牌（裁定照旧）；
   - 否则铸新令牌；不再出现在当前分组里的令牌置 ``is_current=0``。
3. 因此“合组”会让被合并组的旧令牌失效；“拆组”后即使成员集合恢复，
   拿到的也是新令牌，旧裁定不会复活——旧裁定请求按 409 退回并留痕。
4. 不同连通分量的区间互不相交，所以未受影响组的裁定与其他组互不干扰。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import dumps_json, loads_json, new_id, now_iso
from .grouping import (
    apply_replacements,
    are_disjoint,
    compute_components,
)
from .schemas import APIError, RulingCreate, SuggestionCreate


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def suggestion_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    return {
        "id": d["id"],
        "document_id": d["document_id"],
        "author": d["author"],
        "start": int(d["start"]),
        "end": int(d["end"]),
        "original": d["original"],
        "replacement": d["replacement"],
        "status": d["status"],
        "created_at": d["created_at"],
        "withdrawn_at": d["withdrawn_at"],
    }


def ruling_dict(row: sqlite3.Row, token: sqlite3.Row | None = None) -> dict[str, Any]:
    effective = bool(token["is_current"]) if token is not None else None
    return {
        "id": row["id"],
        "group_id": row["token"],
        "document_id": row["document_id"],
        "editor": row["editor"],
        "decision": row["decision"],
        "adopted_ids": loads_json(row["adopted_ids"], []),
        "note": row["note"],
        "created_at": row["created_at"],
        "effective": effective,
    }


def return_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "document_id": row["document_id"],
        "group_id": row["token"],
        "editor": row["editor"],
        "decision": row["decision"],
        "adopted_ids": loads_json(row["adopted_ids"], []),
        "note": row["note"],
        "reason": row["reason"],
        "current_group_id": row["current_group_id"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# 文档
# ---------------------------------------------------------------------------

def get_document_or_404(conn: sqlite3.Connection, doc_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise APIError(404, "DOCUMENT_NOT_FOUND", f"底稿文档不存在: {doc_id}")
    return row


def create_document(conn: sqlite3.Connection, title: str, base_text: str) -> dict[str, Any]:
    doc_id = new_id("doc")
    conn.execute(
        "INSERT INTO documents (id, title, base_text, grouping_rev, created_at)"
        " VALUES (?, ?, ?, 0, ?)",
        (doc_id, title, base_text, now_iso()),
    )
    conn.commit()
    return document_detail(conn, doc_id)


def list_documents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT d.*,
               (SELECT COUNT(*) FROM suggestions s WHERE s.document_id = d.id) AS suggestion_total,
               (SELECT COUNT(*) FROM suggestions s WHERE s.document_id = d.id AND s.status='active') AS suggestion_active
        FROM documents d ORDER BY d.created_at DESC, d.rowid DESC
        """
    ).fetchall()
    items = []
    for r in rows:
        items.append(
            {
                "id": r["id"],
                "title": r["title"],
                "base_text": r["base_text"],
                "grouping_rev": r["grouping_rev"],
                "suggestion_total": r["suggestion_total"],
                "suggestion_active": r["suggestion_active"],
                "finalized": r["final_text"] is not None,
                "finalized_at": r["finalized_at"],
                "created_at": r["created_at"],
            }
        )
    return items


def document_detail(conn: sqlite3.Connection, doc_id: str) -> dict[str, Any]:
    doc = get_document_or_404(conn, doc_id)
    sugg = conn.execute(
        "SELECT * FROM suggestions WHERE document_id = ? ORDER BY created_at, rowid",
        (doc_id,),
    ).fetchall()
    return {
        "id": doc["id"],
        "title": doc["title"],
        "base_text": doc["base_text"],
        "base_length": len(doc["base_text"]),
        "grouping_rev": doc["grouping_rev"],
        "final_text": doc["final_text"],
        "finalized_at": doc["finalized_at"],
        "last_finalization_id": doc["last_finalization_id"],
        "created_at": doc["created_at"],
        "suggestions": [suggestion_dict(r) for r in sugg],
    }


# ---------------------------------------------------------------------------
# 意见
# ---------------------------------------------------------------------------

def add_suggestion(
    conn: sqlite3.Connection, doc_id: str, payload: SuggestionCreate
) -> dict[str, Any]:
    doc = get_document_or_404(conn, doc_id)
    base = doc["base_text"]
    start, end = payload.start, payload.end
    if not (0 <= start < end <= len(base)):
        raise APIError(
            400,
            "INVALID_INTERVAL",
            f"字符区间越界或为空：要求 0 <= start < end <= {len(base)}，"
            f"收到 start={start}, end={end}",
            {"base_length": len(base), "start": start, "end": end},
        )
    sid = new_id("sug")
    conn.execute(
        """
        INSERT INTO suggestions
            (id, document_id, author, start, "end", original, replacement,
             status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
        """,
        (
            sid,
            doc_id,
            payload.author,
            start,
            end,
            base[start:end],
            payload.replacement,
            now_iso(),
        ),
    )
    conn.execute(
        "UPDATE documents SET grouping_rev = grouping_rev + 1 WHERE id = ?",
        (doc_id,),
    )
    reconcile_groups(conn, doc_id)
    conn.commit()
    row = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
    return suggestion_dict(row)


def withdraw_suggestion(conn: sqlite3.Connection, suggestion_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM suggestions WHERE id = ?", (suggestion_id,)).fetchone()
    if row is None:
        raise APIError(404, "SUGGESTION_NOT_FOUND", f"意见不存在: {suggestion_id}")
    if row["status"] == "withdrawn":
        return suggestion_dict(row)  # 幂等撤回，不改变分组
    ts = now_iso()
    conn.execute(
        "UPDATE suggestions SET status = 'withdrawn', withdrawn_at = ? WHERE id = ?",
        (ts, suggestion_id),
    )
    conn.execute(
        "UPDATE documents SET grouping_rev = grouping_rev + 1 WHERE id = ?",
        (row["document_id"],),
    )
    reconcile_groups(conn, row["document_id"])
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM suggestions WHERE id = ?", (suggestion_id,)
    ).fetchone()
    return suggestion_dict(updated)


# ---------------------------------------------------------------------------
# 合组 / reconcile
# ---------------------------------------------------------------------------

def _active_suggestion_rows(
    conn: sqlite3.Connection, doc_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM suggestions WHERE document_id = ? AND status = 'active' "
        "ORDER BY start, \"end\", id",
        (doc_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def reconcile_groups(
    conn: sqlite3.Connection, doc_id: str
) -> tuple[list[tuple[sqlite3.Row, Any]], list[Any]]:
    """按当前 active 意见重算连通分量并对齐令牌。

    返回 ``(当前争议组 [(token, Component)], 全部连通分量)``。
    幂等：重复调用不会重复铸令牌，也不会改变结果。
    注意：本函数**不提交事务**，提交/回滚由调用方负责（付印会把它包进
    自己的写事务里，避免“读到一半被并发校改插队”）。
    """
    doc = get_document_or_404(conn, doc_id)
    components = compute_components(_active_suggestion_rows(conn, doc_id))
    conflict_comps = [c for c in components if len(c.members) >= 2]

    current_tokens = conn.execute(
        "SELECT * FROM group_tokens WHERE document_id = ? AND is_current = 1",
        (doc_id,),
    ).fetchall()
    by_signature = {t["signature"]: t for t in current_tokens}

    paired: list[tuple[sqlite3.Row, Any]] = []
    retained: set[str] = set()
    for comp in conflict_comps:
        token = by_signature.get(comp.signature)
        if token is None:
            token_id = new_id("grp")
            conn.execute(
                """
                INSERT INTO group_tokens
                    (token, document_id, rev, signature, member_ids, created_at, is_current)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    token_id,
                    doc_id,
                    doc["grouping_rev"],
                    comp.signature,
                    dumps_json(comp.member_ids),
                    now_iso(),
                ),
            )
            token = conn.execute(
                "SELECT * FROM group_tokens WHERE token = ?", (token_id,)
            ).fetchone()
        retained.add(token["token"])
        paired.append((token, comp))

    for token in current_tokens:
        if token["token"] not in retained:
            conn.execute(
                "UPDATE group_tokens SET is_current = 0 WHERE token = ?",
                (token["token"],),
            )

    return paired, components


def latest_ruling(
    conn: sqlite3.Connection, token_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rulings WHERE token = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (token_id,),
    ).fetchone()


def groups_view(conn: sqlite3.Connection, doc_id: str) -> dict[str, Any]:
    get_document_or_404(conn, doc_id)
    paired, components = reconcile_groups(conn, doc_id)
    conn.commit()  # reconcile 可能铸新令牌；提交并结束隐式事务

    groups_out: list[dict[str, Any]] = []
    for token, comp in paired:
        ruling = latest_ruling(conn, token["token"])
        groups_out.append(
            {
                "group_id": token["token"],
                "rev": token["rev"],
                "signature": token["signature"],
                "member_ids": comp.member_ids,
                "members": [suggestion_dict(m) for m in comp.members],
                "overlap_edges": comp.edges,
                "state": "ruled" if ruling is not None else "open",
                "ruling": ruling_dict(ruling, token) if ruling is not None else None,
            }
        )

    standalone = [c.members[0] for c in components if len(c.members) == 1]
    active_count = sum(len(c.members) for c in components)
    ruled_count = sum(1 for t, _ in paired if latest_ruling(conn, t["token"]) is not None)
    doc = conn.execute("SELECT grouping_rev FROM documents WHERE id = ?", (doc_id,)).fetchone()

    withdrawn_count = conn.execute(
        "SELECT COUNT(*) AS n FROM suggestions WHERE document_id = ? AND status='withdrawn'",
        (doc_id,),
    ).fetchone()["n"]

    return {
        "document_id": doc_id,
        "grouping_rev": doc["grouping_rev"],
        "groups": groups_out,
        "standalone_suggestions": [suggestion_dict(m) for m in standalone],
        "counts": {
            "active_suggestions": active_count,
            "withdrawn_suggestions": withdrawn_count,
            "conflict_groups": len(groups_out),
            "open_groups": len(groups_out) - ruled_count,
            "ruled_groups": ruled_count,
            "conflict_members": sum(len(c.members) for _, c in paired),
            "standalone": len(standalone),
        },
    }


# ---------------------------------------------------------------------------
# 裁定
# ---------------------------------------------------------------------------

def _overlap_pairs(rows: list[dict[str, Any]]) -> list[list[str]]:
    from .grouping import Interval

    ivs = [
        Interval(r["id"], r["author"], int(r["start"]), int(r["end"]))  # type: ignore[arg-type]
        for r in rows
    ]
    pairs = []
    for i in range(len(ivs)):
        for j in range(i + 1, len(ivs)):
            if ivs[i].overlaps(ivs[j]):
                # 规范化顺序，使同一冲突对在任何入参顺序下响应一致。
                pairs.append(sorted([ivs[i].suggestion_id, ivs[j].suggestion_id]))
    return pairs


def adjudicate(
    conn: sqlite3.Connection, token_id: str, payload: RulingCreate
) -> dict[str, Any]:
    token = conn.execute(
        "SELECT * FROM group_tokens WHERE token = ?", (token_id,)
    ).fetchone()
    if token is None:
        raise APIError(404, "GROUP_NOT_FOUND", f"争议组令牌不存在: {token_id}")

    member_ids = loads_json(token["member_ids"], [])

    # 令牌已因增删意见而失效：旧裁定请求一律退回并留痕（即使成员集合恢复）。
    if not token["is_current"]:
        current = conn.execute(
            "SELECT token FROM group_tokens WHERE document_id = ? AND signature = ? "
            "AND is_current = 1",
            (token["document_id"], token["signature"]),
        ).fetchone()
        ret_id = new_id("ret")
        conn.execute(
            """
            INSERT INTO ruling_returns
                (id, document_id, token, editor, decision, adopted_ids, note,
                 reason, current_group_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'group_reorganized', ?, ?)
            """,
            (
                ret_id,
                token["document_id"],
                token_id,
                payload.editor,
                payload.decision,
                dumps_json(payload.adopted_ids),
                payload.note,
                current["token"] if current is not None else None,
                now_iso(),
            ),
        )
        conn.commit()
        raise APIError(
            409,
            "GROUP_STALE",
            "该争议组已因意见的新增或撤回而重组，旧裁定请求已退回；"
            "请重新 GET /groups 获取最新 group_id 后再审。",
            {
                "group_id": token_id,
                "current_group_id": current["token"] if current is not None else None,
                "old_member_ids": member_ids,
                "reason": "group_reorganized",
                "submitted_request": payload.model_dump(),
                "return_record_id": ret_id,
            },
        )

    adopted_ids = list(payload.adopted_ids)
    if payload.decision == "reject_all":
        if adopted_ids:
            raise APIError(
                400,
                "REJECT_ALL_WITH_IDS",
                "decision=reject_all 表示整组全退，adopted_ids 必须为空。",
                {"adopted_ids": adopted_ids},
            )
    else:
        if not adopted_ids:
            raise APIError(
                400,
                "ADOPT_EMPTY",
                "decision=adopt 时必须给出至少一条要采纳的意见 id。",
            )
        if len(set(adopted_ids)) != len(adopted_ids):
            raise APIError(
                400,
                "DUPLICATE_ADOPTED_ID",
                "adopted_ids 中存在重复的意见 id。",
                {"adopted_ids": adopted_ids},
            )
        unknown = [i for i in adopted_ids if i not in member_ids]
        if unknown:
            raise APIError(
                400,
                "ADOPT_NOT_GROUP_MEMBER",
                "只能采纳当前争议组内的意见；以下 id 不属于该组当前成员。",
                {"unknown_ids": unknown, "group_member_ids": member_ids},
            )
        rows = [
            dict(
                conn.execute(
                    "SELECT * FROM suggestions WHERE id = ?", (sid,)
                ).fetchone()
            )
            for sid in adopted_ids
        ]
        missing = [
            sid
            for sid, r in zip(adopted_ids, rows)
            if r is None or r.get("status") != "active"
        ]
        if missing:
            raise APIError(
                400,
                "ADOPTED_SUGGESTION_INACTIVE",
                "待采纳意见不存在或已撤回。",
                {"inactive_ids": missing},
            )
        pairs = _overlap_pairs(rows)
        if pairs:
            raise APIError(
                400,
                "ADOPTED_INTERVALS_OVERLAP",
                "同一次采纳的意见必须两两互不相交；以下区间仍有相交。",
                {"overlapping_pairs": pairs},
            )

    ruling_id = new_id("rul")
    conn.execute(
        """
        INSERT INTO rulings (id, token, document_id, editor, decision, adopted_ids, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ruling_id,
            token_id,
            token["document_id"],
            payload.editor,
            payload.decision,
            dumps_json(adopted_ids),
            payload.note,
            now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM rulings WHERE id = ?", (ruling_id,)).fetchone()
    return ruling_dict(row, token)


def list_rulings(conn: sqlite3.Connection, doc_id: str) -> list[dict[str, Any]]:
    get_document_or_404(conn, doc_id)
    rows = conn.execute(
        """
        SELECT r.*, t.is_current AS token_current
        FROM rulings r JOIN group_tokens t ON t.token = r.token
        WHERE r.document_id = ?
        ORDER BY r.created_at DESC, r.rowid DESC
        """,
        (doc_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = ruling_dict(r)
        d["effective"] = bool(r["token_current"])
        out.append(d)
    return out


def list_returns(conn: sqlite3.Connection, doc_id: str) -> list[dict[str, Any]]:
    get_document_or_404(conn, doc_id)
    rows = conn.execute(
        "SELECT * FROM ruling_returns WHERE document_id = ? ORDER BY created_at DESC, rowid DESC",
        (doc_id,),
    ).fetchall()
    return [return_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 付印
# ---------------------------------------------------------------------------

def finalize_document(
    conn: sqlite3.Connection,
    doc_id: str,
    editor: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """付印合并（并发安全）。

    修复前：读取快照（意见/分组/最新裁定）与写入付印记录之间没有持锁，
    并发的“提交相交意见 / 撤回 / 同组改判”会插在中间先生效，导致接口仍
    保存旧正文、核对明细与裁定历史前后不一。

    修复后：整个“读取 → 校验 → 合并 → 落库”包在同一个 ``BEGIN IMMEDIATE``
    写事务里。SQLite 写事务互斥：本事务一开始，其他连接的提交/撤回/裁定
    都会等它提交后才生效，因此落库的 ``final_text`` 与核对明细必然生成自
    落库当时的最新意见、分组与最新有效裁定（即使改判前后组内意见没变、
    grouping_rev 不变，也一样被序列化挡住）。事务内任何校验失败都整体
    回滚：不新增付印记录，最近一次成功付印仍可照常查询。
    """
    # 关闭 pysqlite 隐式事务，改用手动事务（本连接专属于本次请求）。
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = _finalize_locked(conn, doc_id, editor=editor, note=note)
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return result


def _finalize_locked(
    conn: sqlite3.Connection,
    doc_id: str,
    editor: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """付印主体：必须在已持有写锁的事务内调用（见 finalize_document）。"""
    doc = get_document_or_404(conn, doc_id)
    paired, components = reconcile_groups(conn, doc_id)

    group_reports: list[dict[str, Any]] = []
    chosen_rows: list[dict[str, Any]] = []
    unadjudicated: list[dict[str, Any]] = []

    for token, comp in paired:
        ruling = latest_ruling(conn, token["token"])
        if ruling is None:
            unadjudicated.append(
                {"group_id": token["token"], "member_ids": comp.member_ids}
            )
            continue
        if ruling["decision"] == "adopt":
            ids = loads_json(ruling["adopted_ids"], [])
            rows = [
                dict(
                    conn.execute(
                        "SELECT * FROM suggestions WHERE id = ?", (sid,)
                    ).fetchone()
                )
                for sid in ids
            ]
            if any(r is None or r.get("status") != "active" for r in rows):
                raise APIError(
                    409,
                    "RULING_STATE_CHANGED",
                    "裁定引用的意见已不可用，请重新审理该组。",
                    {"group_id": token["token"]},
                )
            if not are_disjoint(rows):
                raise APIError(
                    409,
                    "RULING_CONFLICT",
                    "组内获准意见存在相交区间，无法合并。",
                    {"group_id": token["token"]},
                )
            chosen_rows.extend(rows)
            group_reports.append(
                {
                    "group_id": token["token"],
                    "decision": "adopt",
                    "adopted_ids": ids,
                    "editor": ruling["editor"],
                    "ruled_at": ruling["created_at"],
                }
            )
        else:
            group_reports.append(
                {
                    "group_id": token["token"],
                    "decision": "reject_all",
                    "adopted_ids": [],
                    "editor": ruling["editor"],
                    "ruled_at": ruling["created_at"],
                }
            )

    if unadjudicated:
        raise APIError(
            409,
            "GROUPS_UNADJUDICATED",
            "仍有争议组未完成裁定，不能付印；请逐组裁定后再试。",
            {"unadjudicated_groups": unadjudicated},
        )

    # 无冲突意见：大小为 1 的连通分量，自动并入。
    auto_included: list[str] = []
    for comp in components:
        if len(comp.members) == 1:
            m = comp.members[0]
            chosen_rows.append(m)
            auto_included.append(m["id"])

    if not are_disjoint(chosen_rows):
        raise APIError(
            409,
            "MERGE_CONFLICT",
            "获准意见与无冲突意见合在一起后仍出现区间相交，已中止合并。",
        )

    final_text = apply_replacements(doc["base_text"], chosen_rows)

    chosen_ids = sorted(r["id"] for r in chosen_rows)
    applied = [
        {
            "suggestion_id": r["id"],
            "author": r["author"],
            "start": int(r["start"]),
            "end": int(r["end"]),
            "original": r["original"],
            "replacement": r["replacement"],
            "source": "group_ruling" if r["id"] not in auto_included else "conflict_free",
        }
        for r in sorted(chosen_rows, key=lambda r: (int(r["start"]), int(r["end"]), r["id"]))
    ]

    # 未入选意见及原因（供编辑核对实际改动）。
    active_rows = _active_suggestion_rows(conn, doc_id)
    chosen_set = set(chosen_ids)
    group_of: dict[str, dict[str, Any]] = {}
    for token, comp in paired:
        for mid in comp.member_ids:
            group_of[mid] = {"group_id": token["token"]}
    latest_by_token: dict[str, sqlite3.Row | None] = {
        t["token"]: latest_ruling(conn, t["token"]) for t, _ in paired
    }
    excluded: list[dict[str, Any]] = []
    for r in active_rows:
        if r["id"] in chosen_set:
            continue
        g = group_of.get(r["id"])
        if g is None:
            reason = "conflict_free_not_selected"  # 理论上单分量必自动入选
        else:
            ruling = latest_by_token[g["group_id"]]
            if ruling is not None and ruling["decision"] == "reject_all":
                reason = "rejected_by_editor"
            else:
                reason = "not_adopted_in_group"
        excluded.append(
            {
                "suggestion_id": r["id"],
                "author": r["author"],
                "start": int(r["start"]),
                "end": int(r["end"]),
                "original": r["original"],
                "replacement": r["replacement"],
                "reason": reason,
                "group_id": g["group_id"] if g else None,
            }
        )
    withdrawn_rows = conn.execute(
        "SELECT * FROM suggestions WHERE document_id = ? AND status='withdrawn' ORDER BY withdrawn_at",
        (doc_id,),
    ).fetchall()
    withdrawn = [suggestion_dict(r) for r in withdrawn_rows]

    fin_id = new_id("fin")
    ts = now_iso()
    result = {
        "finalization_id": fin_id,
        "document_id": doc_id,
        "title": doc["title"],
        "final_text": final_text,
        "base_text": doc["base_text"],
        "finalized_at": ts,
        "request_editor": editor,
        "note": note,
        "applied": applied,
        "auto_included_ids": auto_included,
        "group_rulings": group_reports,
        "excluded": excluded,
        "withdrawn": withdrawn,
        "summary": {
            "base_length": len(doc["base_text"]),
            "final_length": len(final_text),
            "applied_count": len(applied),
            "from_rulings": len(applied) - len(auto_included),
            "conflict_free_auto": len(auto_included),
            "excluded_count": len(excluded),
            "withdrawn_count": len(withdrawn),
            "groups_adjudicated": len(group_reports),
        },
    }
    conn.execute(
        "INSERT INTO finalizations (id, document_id, final_text, chosen_ids, payload, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (fin_id, doc_id, final_text, dumps_json(chosen_ids), dumps_json(result), ts),
    )
    conn.execute(
        "UPDATE documents SET final_text = ?, finalized_at = ?, last_finalization_id = ?"
        " WHERE id = ?",
        (final_text, ts, fin_id, doc_id),
    )
    return result


def latest_finalization(conn: sqlite3.Connection, doc_id: str) -> dict[str, Any]:
    get_document_or_404(conn, doc_id)
    row = conn.execute(
        "SELECT payload FROM finalizations WHERE document_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (doc_id,),
    ).fetchone()
    if row is None:
        raise APIError(404, "NO_FINALIZATION", "该底稿尚未完成付印合并。")
    return loads_json(row["payload"], {})
