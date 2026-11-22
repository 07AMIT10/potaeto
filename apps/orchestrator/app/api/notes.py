"""User-facing notes endpoints at `/v1/notes`."""

from __future__ import annotations

import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.notes import Note, NoteRepo

router = APIRouter(prefix="/v1/notes", tags=["notes"])

NoteSource = Literal["voice", "chat", "manual", "kindle", "audio", "import"]
NoteStatus = Literal["draft", "confirmed", "archived"]
AnchorType = Literal["none", "goal", "book", "audio", "day"]


class NoteCreate(BaseModel):
    """Body for creating a draft note."""

    quote: str = Field(min_length=1, max_length=20_000)
    title: str = Field(default="", max_length=300)
    body: str = Field(default="", max_length=20_000)
    source: NoteSource = "manual"
    anchor_type: AnchorType = "none"
    anchor_id: str | None = None
    anchor_label: str | None = Field(default=None, max_length=300)
    tags: list[str] = Field(default_factory=list)
    captured_at: str | None = None


class NotePatch(BaseModel):
    """Body for editing a note; every field is optional."""

    title: str | None = Field(default=None, max_length=300)
    quote: str | None = Field(default=None, min_length=1, max_length=20_000)
    body: str | None = Field(default=None, max_length=20_000)
    tags: list[str] | None = None
    anchor_type: AnchorType | None = None
    anchor_id: str | None = None
    anchor_label: str | None = Field(default=None, max_length=300)


class NoteResponse(BaseModel):
    """One note as returned on the wire (snake_case)."""

    id: str
    user_id: str
    title: str
    quote: str
    body: str
    source: str
    status: str
    anchor_type: str
    anchor_id: str | None
    anchor_label: str | None
    tags: list[str]
    captured_at: str
    confirmed_at: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_note(cls, note: Note) -> NoteResponse:
        """Build a response model from a repository row."""
        return cls(
            id=note.id,
            user_id=note.user_id,
            title=note.title,
            quote=note.quote,
            body=note.body,
            source=note.source,
            status=note.status,
            anchor_type=note.anchor_type,
            anchor_id=note.anchor_id,
            anchor_label=note.anchor_label,
            tags=note.tags,
            captured_at=note.captured_at,
            confirmed_at=note.confirmed_at,
            created_at=note.created_at,
            updated_at=note.updated_at,
        )


class NoteListResponse(BaseModel):
    """A page of notes plus counts for every lifecycle status."""

    notes: list[NoteResponse]
    counts: dict[str, int]


class NoteCountsResponse(BaseModel):
    """Non-deleted note counts by status."""

    draft: int
    confirmed: int
    archived: int


def _repo(db: sqlite3.Connection) -> NoteRepo:
    return NoteRepo(db)


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="note not found",
    )


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _patch_fields(payload: NotePatch | None) -> dict[str, object]:
    """Return only explicitly supplied, non-null patch fields."""
    if payload is None:
        return {}
    return payload.model_dump(exclude_none=True)


@router.post("", response_model=NoteResponse, status_code=status.HTTP_201_CREATED)
def create_note(
    payload: NoteCreate,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> NoteResponse:
    """Create a note draft for the authenticated user."""
    try:
        note = _repo(db).create_draft(
            ctx.user_id,
            quote=payload.quote,
            title=payload.title,
            body=payload.body,
            source=payload.source,
            anchor_type=payload.anchor_type,
            anchor_id=payload.anchor_id,
            anchor_label=payload.anchor_label,
            tags=payload.tags,
            captured_at=payload.captured_at,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return NoteResponse.from_note(note)


@router.get("", response_model=NoteListResponse)
def list_notes(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    status: NoteStatus | Literal["all"] | None = Query(default=None),
    source: NoteSource | None = Query(default=None),
    anchor_type: AnchorType | None = Query(default=None),
    anchor_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> NoteListResponse:
    """List the authenticated user's notes with search and filters."""
    repo = _repo(db)
    notes = repo.list(
        ctx.user_id,
        status=status,
        source=source,
        anchor_type=anchor_type,
        anchor_id=anchor_id,
        query=q,
        limit=limit,
        offset=offset,
    )
    return NoteListResponse(
        notes=[NoteResponse.from_note(note) for note in notes],
        counts=repo.counts(ctx.user_id),
    )


@router.get("/counts", response_model=NoteCountsResponse)
def note_counts(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> NoteCountsResponse:
    """Return non-deleted note counts by status."""
    counts = _repo(db).counts(ctx.user_id)
    return NoteCountsResponse(
        draft=counts["draft"],
        confirmed=counts["confirmed"],
        archived=counts["archived"],
    )


@router.get("/{note_id}", response_model=NoteResponse)
def get_note(
    note_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> NoteResponse:
    """Fetch one note owned by the authenticated user."""
    try:
        note = _repo(db).get(ctx.user_id, note_id)
    except LookupError as exc:
        raise _not_found() from exc
    return NoteResponse.from_note(note)


@router.patch("/{note_id}", response_model=NoteResponse)
def patch_note(
    note_id: str,
    payload: NotePatch,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> NoteResponse:
    """Edit a note without changing its lifecycle status."""
    try:
        note = _repo(db).update(ctx.user_id, note_id, **_patch_fields(payload))
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return NoteResponse.from_note(note)


@router.post("/{note_id}/confirm", response_model=NoteResponse)
def confirm_note(
    note_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    payload: NotePatch | None = None,
) -> NoteResponse:
    """Confirm a draft, optionally applying corrections."""
    try:
        note = _repo(db).confirm(
            ctx.user_id, note_id, **_patch_fields(payload)
        )
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return NoteResponse.from_note(note)


@router.post("/{note_id}/archive", response_model=NoteResponse)
def archive_note(
    note_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> NoteResponse:
    """Archive a note."""
    try:
        note = _repo(db).archive(ctx.user_id, note_id)
    except LookupError as exc:
        raise _not_found() from exc
    return NoteResponse.from_note(note)


@router.delete("/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_note(
    note_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Soft-delete a note; repeating the call stays a success."""
    _repo(db).delete(ctx.user_id, note_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
