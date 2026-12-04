"""SQLite 持久化层（标准库 sqlite3，无额外 ORM 依赖）。

数据库路径由环境变量 ``DB_PATH`` 决定：
- 容器内 Compose 注入 ``/data/proofread.db``（挂载卷）；
- 本地/测试默认 ``data/proofread.db``（相对工作目录）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = "data/proofread.db"


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH", DEFAULT_DB_PATH))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def get_conn() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS documents (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    base_text        TEXT NOT NULL,
    grouping_rev     INTEGER NOT NULL DEFAULT 0,
    final_text       TEXT,
    finalized_at     TEXT,
    last_finalization_id TEXT,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suggestions (
    id            TEXT PRIMARY KEY,
    document_id   TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    author        TEXT NOT NULL,
    start         INTEGER NOT NULL,
    "end"         INTEGER NOT NULL,
    original      TEXT NOT NULL,
    replacement   TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','withdrawn')),
    created_at    TEXT NOT NULL,
    withdrawn_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_suggestions_doc_status
    ON suggestions(document_id, status);

-- 合组令牌：一个“当前争议组”对应一行 current=1 的令牌；
-- 成员集合变化后旧令牌置 current=0，其裁定随之作废（退回）。
CREATE TABLE IF NOT EXISTS group_tokens (
    token        TEXT PRIMARY KEY,
    document_id  TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    rev          INTEGER NOT NULL,
    signature    TEXT NOT NULL,          -- 成员 id 排序后逗号拼接
    member_ids   TEXT NOT NULL,          -- JSON 数组
    created_at   TEXT NOT NULL,
    is_current   INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_tokens_doc_current
    ON group_tokens(document_id, is_current);
CREATE INDEX IF NOT EXISTS idx_tokens_doc_sig
    ON group_tokens(document_id, signature);

CREATE TABLE IF NOT EXISTS rulings (
    id            TEXT PRIMARY KEY,
    token         TEXT NOT NULL REFERENCES group_tokens(token),
    document_id   TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    editor        TEXT NOT NULL,
    decision      TEXT NOT NULL CHECK (decision IN ('adopt','reject_all')),
    adopted_ids   TEXT NOT NULL,         -- JSON 数组
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rulings_token ON rulings(token, created_at);
CREATE INDEX IF NOT EXISTS idx_rulings_doc ON rulings(document_id, created_at);

-- 被退回的旧裁定请求（对已失效令牌提交）留痕，便于审计与演示。
CREATE TABLE IF NOT EXISTS ruling_returns (
    id                TEXT PRIMARY KEY,
    document_id       TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    token             TEXT NOT NULL,
    editor            TEXT,
    decision          TEXT,
    adopted_ids       TEXT,
    note              TEXT,
    reason            TEXT NOT NULL,
    current_group_id  TEXT,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_returns_doc ON ruling_returns(document_id, created_at);

CREATE TABLE IF NOT EXISTS finalizations (
    id            TEXT PRIMARY KEY,
    document_id   TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    final_text    TEXT NOT NULL,
    chosen_ids    TEXT NOT NULL,         -- JSON 数组
    payload       TEXT NOT NULL,         -- JSON 完整核对信息
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_finalizations_doc ON finalizations(document_id, created_at);
"""


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def loads_json(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    return json.loads(value)


def dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
