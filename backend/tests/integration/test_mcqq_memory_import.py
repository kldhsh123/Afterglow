from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from xuwen.chat_api.routes.memory import MCQQMemberImport, import_mcqq_member

UID = "mcqq:" + "a" * 64


def payload(uid=UID):
    return MCQQMemberImport(
        subject_uid=uid,
        memories=[{"id": "b" * 64, "summary": "Shows interest in puzzle games.", "created_at_ms": 1000}],
    )


def state(*, enabled=True, friends=None, vectors=None):
    return SimpleNamespace(
        settings=SimpleNamespace(
            mcqq_memory_import_enabled=enabled, xuwen_api_key="test",
            all_friend_uids=friends or [UID], embedding_dim=2,
        ),
        embedder=SimpleNamespace(embed_texts=AsyncMock(return_value=vectors or [[0.5, 0.5]])),
        store=SimpleNamespace(upsert_relationship_memories=AsyncMock(return_value=1)),
    )


@pytest.mark.asyncio
async def test_import_preserves_provenance_and_stable_ids():
    app = state()
    assert await import_mcqq_member(payload(), app) == {"imported": 1}
    first = app.store.upsert_relationship_memories.await_args.args[0][0]
    assert first["source"] == "mcqq_group_summary"
    assert first["created_at_ms"] == 1000
    assert "not a direct quote" in first["text"]
    assert first["vector"] == [0.5, 0.5]
    assert await import_mcqq_member(payload(), app) == {"imported": 1}
    assert app.store.upsert_relationship_memories.await_args.args[0][0]["id"] == first["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("options,status", [
    ({"enabled": False}, 404),
    ({"friends": [UID, "other"]}, 409),
    ({"vectors": [[0.0, 0.0]]}, 502),
])
async def test_import_refuses_unconfigured_subject_or_invalid_embedding(options, status):
    app = state(**options)
    with pytest.raises(HTTPException) as error:
        await import_mcqq_member(payload(), app)
    assert error.value.status_code == status
    app.store.upsert_relationship_memories.assert_not_awaited()
