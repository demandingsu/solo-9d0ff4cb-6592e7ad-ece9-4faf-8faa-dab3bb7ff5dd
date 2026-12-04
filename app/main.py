"""FastAPI 合校 API 入口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
交互式文档：http://localhost:8000/docs
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware

from . import service
from .db import get_conn, init_db
from .schemas import APIError, FinalizeRequest, RulingCreate, SuggestionCreate, DocumentCreate


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="图录合校 API",
    description=(
        "多位校对员按底稿字符区间提交/撤回替换意见；区间相交（含经第三条相连的传递相交）"
        "自动合组；编辑对每组采纳若干互不相交意见或整组全退；意见增删导致重组时旧裁定退回、"
        "其他组裁定照旧；全部争议裁完后合并获准意见与无冲突意见，返回付印正文。"
    ),
    version="1.0.1",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(APIError)
async def api_error_handler(_request, exc: APIError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


def db_conn() -> Any:
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


# 导入即建表，保证 TestClient（未进入 lifespan 上下文）也可用。
init_db()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["系统"])
def health(conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "service": "proofread-collab-api", "storage": "sqlite"}


# ---------------------------------------------------------------------------
# 底稿文档
# ---------------------------------------------------------------------------

@app.post("/api/documents", response_model=None, status_code=201, tags=["底稿文档"])
def create_document(
    body: DocumentCreate, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    return service.create_document(conn, body.title, body.base_text)


@app.get("/api/documents", tags=["底稿文档"])
def list_documents(conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    return {"items": service.list_documents(conn)}


@app.get("/api/documents/{doc_id}", tags=["底稿文档"])
def get_document(doc_id: str, conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    return service.document_detail(conn, doc_id)


# ---------------------------------------------------------------------------
# 校对意见
# ---------------------------------------------------------------------------

@app.post(
    "/api/documents/{doc_id}/suggestions",
    response_model=None,
    status_code=201,
    tags=["校对意见"],
)
def create_suggestion(
    doc_id: str,
    body: SuggestionCreate,
    conn: sqlite3.Connection = Depends(db_conn),
) -> dict[str, Any]:
    return service.add_suggestion(conn, doc_id, body)


@app.post("/api/suggestions/{suggestion_id}/withdraw", tags=["校对意见"])
def withdraw_suggestion(
    suggestion_id: str, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """撤回一条意见（幂等）；撤回会触发所在组重新合组。"""
    return service.withdraw_suggestion(conn, suggestion_id)


@app.post(
    "/api/documents/{doc_id}/suggestions/{suggestion_id}/withdraw",
    tags=["校对意见"],
)
def withdraw_suggestion_nested(
    doc_id: str,
    suggestion_id: str,
    conn: sqlite3.Connection = Depends(db_conn),
) -> dict[str, Any]:
    """带文档前缀的撤回别名：/api/documents/{doc_id}/suggestions/{sid}/withdraw。"""
    row = conn.execute(
        "SELECT document_id FROM suggestions WHERE id = ?", (suggestion_id,)
    ).fetchone()
    if row is None:
        raise APIError(404, "SUGGESTION_NOT_FOUND", f"意见不存在: {suggestion_id}")
    if row["document_id"] != doc_id:
        raise APIError(404, "SUGGESTION_NOT_FOUND", "该意见不属于此底稿文档。")
    return service.withdraw_suggestion(conn, suggestion_id)


@app.delete("/api/suggestions/{suggestion_id}", tags=["校对意见"])
def delete_suggestion(
    suggestion_id: str, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """DELETE 与 withdraw 等价（领域语义为撤回，不做物理删除）。"""
    return service.withdraw_suggestion(conn, suggestion_id)


# ---------------------------------------------------------------------------
# 合组与裁定
# ---------------------------------------------------------------------------

@app.get("/api/documents/{doc_id}/groups", tags=["合组与裁定"])
def get_groups(doc_id: str, conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    """返回当前争议组（含成员、相交边、最新裁定）与无冲突意见。"""
    return service.groups_view(conn, doc_id)


@app.post("/api/groups/{group_id}/ruling", tags=["合组与裁定"])
def submit_ruling(
    group_id: str,
    body: RulingCreate,
    conn: sqlite3.Connection = Depends(db_conn),
) -> dict[str, Any]:
    """对当前组提交裁定。

    - ``adopt``：``adopted_ids`` 必须是组成员且两两不相交；
    - ``reject_all``：整组全退；
    - 若 ``group_id`` 是重组前的旧令牌，返回 409 ``GROUP_STALE``，
      旧裁定请求记入退回留痕，并在 details 中给出当前组 id。
    """
    return service.adjudicate(conn, group_id, body)


@app.post(
    "/api/documents/{doc_id}/groups/{group_id}/ruling",
    tags=["合组与裁定"],
)
def submit_ruling_nested(
    doc_id: str,
    group_id: str,
    body: RulingCreate,
    conn: sqlite3.Connection = Depends(db_conn),
) -> dict[str, Any]:
    """带文档前缀的裁定别名：/api/documents/{doc_id}/groups/{group_id}/ruling。"""
    token = conn.execute(
        "SELECT document_id FROM group_tokens WHERE token = ?", (group_id,)
    ).fetchone()
    if token is None:
        raise APIError(404, "GROUP_NOT_FOUND", f"争议组令牌不存在: {group_id}")
    if token["document_id"] != doc_id:
        raise APIError(404, "GROUP_NOT_FOUND", "该争议组不属于此底稿文档。")
    return service.adjudicate(conn, group_id, body)


@app.get("/api/documents/{doc_id}/rulings", tags=["合组与裁定"])
def list_rulings(doc_id: str, conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    return {"items": service.list_rulings(conn, doc_id)}


@app.get("/api/documents/{doc_id}/ruling-returns", tags=["合组与裁定"])
def list_ruling_returns(doc_id: str, conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    """被退回的旧裁定请求留痕。"""
    return {"items": service.list_returns(conn, doc_id)}


# ---------------------------------------------------------------------------
# 付印
# ---------------------------------------------------------------------------

@app.post("/api/documents/{doc_id}/finalize", tags=["付印"])
def finalize(
    doc_id: str,
    body: FinalizeRequest | None = None,
    conn: sqlite3.Connection = Depends(db_conn),
) -> dict[str, Any]:
    """所有争议组均有有效裁定后，合并获准意见 + 无冲突意见，返回付印正文与改动核对。

    读取（意见/分组/最新裁定）、合并与落库在同一个写事务内完成：处理期间
    并发的提交/撤回/改判会被序列化到本次付印之前或之后，落库的正文与核对
    明细始终反映落库当时的最新状态。仍有待裁组时返回 409
    ``GROUPS_UNADJUDICATED`` 并列出组号；付印失败不新增记录，最近一次
    成功付印仍可从 ``GET .../final`` 查询。
    """
    body = body or FinalizeRequest()
    return service.finalize_document(conn, doc_id, editor=body.editor, note=body.note)


@app.get("/api/documents/{doc_id}/final", tags=["付印"])
def get_final(doc_id: str, conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    return service.latest_finalization(conn, doc_id)
