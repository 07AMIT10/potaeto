"""Memory governance endpoints at `/v1/memory`."""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.modules.memory.repo import Memory, MemoryRepo
from app.modules.memory.graph import build_memory_graph
from app.modules.memory.service import MemoryService

router = APIRouter(prefix="/v1/memory", tags=["memory"])


class MemoryResponse(BaseModel):
    id: str
    user_id: str
    entity_id: str | None
    kind: str
    content: str
    source: str | None
    source_ref: str | None
    confidence: float
    sensitivity: str
    scope: str
    status: str
    valid_from: str | None
    valid_to: str | None
    supersedes: str | None
    user_confirmed: bool
    created_at: str
    updated_at: str
    rrf_score: float | None = None

    @classmethod
    def from_memory(cls, m: Memory) -> MemoryResponse:
        return cls(
            id=m.id,
            user_id=m.user_id,
            entity_id=m.entity_id,
            kind=m.kind,
            content=m.content,
            source=m.source,
            source_ref=m.source_ref,
            confidence=m.confidence,
            sensitivity=m.sensitivity,
            scope=m.scope,
            status=m.status,
            valid_from=m.valid_from,
            valid_to=m.valid_to,
            supersedes=m.supersedes,
            user_confirmed=bool(m.user_confirmed),
            created_at=m.created_at,
            updated_at=m.updated_at,
            rrf_score=getattr(m, "rrf_score", None),
        )


class MemoryListResponse(BaseModel):
    memories: list[MemoryResponse]


class GraphNodeResponse(BaseModel):
    id: str
    title: str
    type: str
    importance: float
    confidence: float
    degree: int
    project: str
    status: str


class GraphLinkResponse(BaseModel):
    source: str
    target: str
    kind: str


class MemoryGraphResponse(BaseModel):
    nodes: list[GraphNodeResponse]
    links: list[GraphLinkResponse]


class SupersedeRequest(BaseModel):
    content: str = Field(min_length=1)


@router.get("/graph", response_model=MemoryGraphResponse)
def get_memory_graph(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> MemoryGraphResponse:
    """Return unified knowledge graph nodes and links for 3D/2D visualization."""
    result = build_memory_graph(db=db)
    return MemoryGraphResponse(
        nodes=[GraphNodeResponse(**n) for n in result["nodes"]],
        links=[GraphLinkResponse(**l) for l in result["links"]],
    )


@router.get("", response_model=MemoryListResponse)
def list_memories(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> MemoryListResponse:
    """List memories for the authenticated user, optionally filtered by status."""
    repo = MemoryRepo(db)
    memories = repo.list(
        user_id=ctx.user_id,
        status=status if status else None,
        limit=limit,
    )
    return MemoryListResponse(memories=[MemoryResponse.from_memory(m) for m in memories])


@router.get("/search", response_model=MemoryListResponse)
def search_memories(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    q: str = Query(min_length=1),
    limit: int = Query(default=10, ge=1, le=50),
    rrf_k: int = Query(default=60, ge=1, le=100),
) -> MemoryListResponse:
    """Hybrid search memories for the authenticated user using vector KNN + FTS RRF."""
    repo = MemoryRepo(db)
    memories = repo.hybrid_search(
        query=q,
        top_k=limit,
        rrf_k=rrf_k,
        user_id=ctx.user_id,
    )
    return MemoryListResponse(memories=[MemoryResponse.from_memory(m) for m in memories])


@router.post("/{memory_id}/retract")
def retract_memory(
    memory_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Retract a memory by id."""
    service = MemoryService(db)
    try:
        service.retract(memory_id)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"memory {memory_id} not found",
        ) from exc
    return {"status": "retracted", "id": memory_id}


@router.post("/{memory_id}/restore")
def restore_memory(
    memory_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Put a retracted memory back; only a retracted memory can be restored."""
    service = MemoryService(db)
    try:
        memory = service.recall(memory_id)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="memory not found",
        ) from exc
    if memory.user_id != ctx.user_id:
        # Same response as a missing id: never confirm another user's memory
        # exists (IDOR).
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="memory not found",
        )
    try:
        restored = service.restore(memory)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return {
        "status": restored.status,
        "id": restored.id,
        "valid_to": restored.valid_to,
    }


@router.post("/{memory_id}/supersede")
def supersede_memory(
    memory_id: str,
    req: SupersedeRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Supersede a memory with new content."""
    service = MemoryService(db)
    try:
        new_id = service.supersede(memory_id, content=req.content)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"memory {memory_id} not found",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    return {"superseded": memory_id, "by": new_id}


@router.post("/{memory_id}/confirm")
def confirm_memory(
    memory_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Confirm a candidate memory."""
    service = MemoryService(db)
    try:
        service.confirm(memory_id)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"memory {memory_id} not found",
        ) from exc
    return {"confirmed": memory_id, "user_confirmed": True}
