"""Pydantic 请求模型（同时用于生成 /docs 的请求体 schema）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class DocumentCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200, description="图录页标题")
    base_text: str = Field(..., min_length=1, max_length=200_000, description="校对底稿原文（字符偏移以此为准）")


class SuggestionCreate(BaseModel):
    author: str = Field(..., min_length=1, max_length=64, description="校对员署名")
    start: int = Field(..., ge=0, description="区间起点（含），相对底稿字符下标")
    end: int = Field(..., ge=1, description="区间终点（不含）")
    replacement: str = Field(
        ..., max_length=200_000, description="替换文本；传空字符串表示删除该区间"
    )

    @field_validator("author")
    @classmethod
    def strip_author(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("author 不能为空")
        return v


class RulingCreate(BaseModel):
    editor: str = Field(..., min_length=1, max_length=64, description="责任编辑署名")
    decision: Literal["adopt", "reject_all"] = Field(
        ..., description="adopt=采纳 adopted_ids 中几条互不相交的意见；reject_all=整组全退"
    )
    adopted_ids: list[str] = Field(
        default_factory=list,
        description="decision=adopt 时要采纳的意见 id；组内两两不得相交",
    )
    note: str = Field(default="", max_length=2000)

    @field_validator("editor")
    @classmethod
    def strip_editor(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("editor 不能为空")
        return v


class FinalizeRequest(BaseModel):
    editor: str | None = Field(default=None, max_length=64)
    note: str = Field(default="", max_length=2000)


class APIError(Exception):
    """业务错误；由 main 中的处理器统一转成 {"error": {...}}。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
