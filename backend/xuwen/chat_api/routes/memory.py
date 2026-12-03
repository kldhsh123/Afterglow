"""/memory/* 路由：暂停 / 恢复回写、软删除、统计、检索调试。"""

from __future__ import annotations

import hashlib
import math
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from xuwen.chat_api.schemas import (
    MemorySearchRequest,
    MemorySearchResponse,
    MemoryStatsResponse,
    to_search_hit,
)
from xuwen.chat_api.state import AppState, get_state
from xuwen.core.models import RetrievalQuery
from xuwen.core.time import now_ms
from xuwen.error_i18n import error_text
from xuwen.memory.schema import (
    TABLE_FRIEND_MESSAGES,
    TABLE_LIVE_MESSAGES,
    TABLE_RESPONSE_PAIRS,
)

router = APIRouter(prefix="/memory", tags=["memory"])


class MCQQMemberSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary: str = Field(min_length=1, max_length=4000)
    created_at_ms: int = Field(ge=0, le=4102444800000)


class MCQQMemberImport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_uid: str = Field(pattern=r"^mcqq:[0-9a-f]{64}$")
    memories: list[MCQQMemberSummary] = Field(min_length=1, max_length=100)


@router.post("/import/mcqq-member")
async def import_mcqq_member(
    payload: MCQQMemberImport,
    state: AppState = Depends(get_state),
) -> dict[str, int]:
    settings = state.settings
    if not settings.mcqq_memory_import_enabled or settings.xuwen_api_key is None:
        raise HTTPException(status_code=404, detail="MCQQ member memory import is disabled")
    if settings.all_friend_uids != [payload.subject_uid]:
        raise HTTPException(status_code=409, detail="This instance is configured for a different subject")

    records = {entry.id: entry for entry in payload.memories}
    if len(records) != len(payload.memories):
        raise HTTPException(status_code=422, detail="Duplicate MCQQ memory ID")
    texts = [f"[MCQQBridge group summary, not a direct quote] {entry.summary}" for entry in records.values()]
    try:
        vectors = await state.embedder.embed_texts(texts)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Could not embed the MCQQ memory batch") from exc
    if len(vectors) != len(texts) or any(
        len(vector) != settings.embedding_dim or not all(math.isfinite(value) for value in vector)
        or not any(vector)
        for vector in vectors
    ):
        raise HTTPException(status_code=502, detail="Embedding provider returned invalid MCQQ vectors")

    updated = now_ms()
    rows = [
        {
            "id": "mcqq-" + hashlib.sha256(f"{payload.subject_uid}:{entry.id}".encode()).hexdigest(),
            "text": text,
            "vector": vector,
            "kind": "note",
            "source": "mcqq_group_summary",
            "importance": 1,
            "created_at_ms": entry.created_at_ms,
            "updated_at_ms": updated,
        }
        for entry, text, vector in zip(records.values(), texts, vectors, strict=True)
    ]
    return {"imported": await state.store.upsert_relationship_memories(rows)}


@router.get("/stats", response_model=MemoryStatsResponse)
async def stats(state: AppState = Depends(get_state)) -> MemoryStatsResponse:
    s = await state.store.stats()
    return MemoryStatsResponse(
        friend_messages=s.friend_messages,
        dialogue_windows=s.dialogue_windows,
        history_images=s.history_images,
        response_pairs=s.response_pairs,
        live_messages=s.live_messages,
        relationship_memories=s.relationship_memories,
        writeback_enabled=state.settings.writeback_enabled,
        writeback_paused=state.writeback.stats.paused,
    )


@router.post("/writeback/pause")
async def pause_writeback(state: AppState = Depends(get_state)) -> dict[str, Any]:
    state.writeback.pause()
    return {"status": "paused"}


@router.post("/writeback/resume")
async def resume_writeback(state: AppState = Depends(get_state)) -> dict[str, Any]:
    state.writeback.resume()
    return {"status": "running"}


@router.delete("/{table}/{memory_id}")
async def delete_memory(
    table: str,
    memory_id: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    """软删除某张表里的一行。"""
    allowed = {TABLE_FRIEND_MESSAGES, TABLE_LIVE_MESSAGES, TABLE_RESPONSE_PAIRS}
    if table not in allowed:
        raise HTTPException(
            status_code=400,
            detail=error_text("Only these tables can be deleted from: {p0}", p0=sorted(allowed)),
        )
    ok = await state.store.soft_delete(table, memory_id)
    if not ok:
        raise HTTPException(status_code=404, detail=error_text("Record not found"))
    return {"status": "deleted", "table": table, "id": memory_id}


@router.post("/search", response_model=MemorySearchResponse)
async def search(
    req: MemorySearchRequest,
    request: Request,
    state: AppState = Depends(get_state),
) -> MemorySearchResponse:
    """调试用接口：直接看检索融合结果，不调用 LLM。"""
    trace_id = str(getattr(request.state, "request_id", "") or "")
    if not req.query.strip():
        return _empty_search_response(trace_id)
    result = await state.retriever.retrieve(
        RetrievalQuery(
            query_text=req.query,
            conversation_id=req.conversation_id,
            final_k=req.top_k,
        )
    )
    return MemorySearchResponse(
        fused=[to_search_hit(c) for c in result.fused],
        response_pairs=[to_search_hit(c) for c in result.response_pairs],
        friend_examples=[to_search_hit(c) for c in result.friend_examples],
        dialogue_windows=[to_search_hit(c) for c in result.dialogue_windows],
        history_images=[to_search_hit(c) for c in result.history_images],
        recent_live=[to_search_hit(c) for c in result.recent_live],
        trace_id=trace_id,
    )


def _empty_search_response(trace_id: str = "") -> MemorySearchResponse:
    return MemorySearchResponse(
        fused=[],
        response_pairs=[],
        friend_examples=[],
        dialogue_windows=[],
        history_images=[],
        recent_live=[],
        trace_id=trace_id,
    )
