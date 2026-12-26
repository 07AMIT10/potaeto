"""Research paper pipeline HTTP API at ``/v1/papers``.

Every route requires a paired device except ``GET /v1/papers/media/{token}``,
which is fetched by iframes and ``<img>`` tags that cannot attach bearer
headers; it is authenticated by a short-lived HMAC token scoped to one user,
paper, artifact/explainer, or crop path. Foreign papers are indistinguishable
from missing ones (404). Model configuration failures surface loudly as 502
with a readable detail string.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, model_validator

from app.auth.dependencies import AuthContext, require_device
from app.modules.papers.ir import slugify
from app.modules.papers.llm import PaperModelError
from app.modules.papers.service import PaperNotFoundError, PaperService
from app.modules.papers.settings import ACTIVE_STATUSES, PaperSettings
from app.modules.papers.storage import clean_id
from app.modules.papers.tokens import PaperTokenError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/papers", tags=["papers"])

_UPLOAD_CHUNK_SIZE = 1024 * 1024
_CROP_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


# ── request models ───────────────────────────────────────────────────


class CreatePaperRequest(BaseModel):
    input: str = ""
    arxiv_id: str | None = None
    arxiv_url: str | None = None
    doi: str | None = None
    url: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _pick_input(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw = data.get("input")
        if isinstance(raw, str) and raw.strip():
            return {**data, "input": raw.strip()}
        for key in ("arxiv_id", "arxiv_url", "doi", "url"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return {**data, "input": value.strip()}
        return data

    @model_validator(mode="after")
    def _validate_input(self) -> CreatePaperRequest:
        if not str(self.input or "").strip():
            raise ValueError("input is required")
        self.input = str(self.input).strip()
        return self


class OverrideRequest(BaseModel):
    depth_tier: Literal["eli12", "first_principles", "practitioner", "critic"]
    goal: str | None = None
    anchor_domains: list[str] | None = None


class AnswerRequest(BaseModel):
    calibration_id: str = Field(min_length=1)
    step_id: str = Field(min_length=1)
    answer: dict[str, Any] = Field(default_factory=dict)


class StartCalibrationRequest(BaseModel):
    include_journal: bool = False


class CreateExplainerRequest(BaseModel):
    calibration_id: str | None = None
    include_journal: bool = False


class EventRequest(BaseModel):
    explainer_id: str | None = None
    event_type: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


class InsightRequest(BaseModel):
    explainer_id: str | None = Field(default=None, max_length=200)
    analogy_id: str | None = Field(default=None, max_length=300)
    schema_tag: str | None = Field(default=None, max_length=120)
    section_id: str | None = Field(default=None, max_length=200)
    text: str = Field(min_length=1, max_length=8000)
    save_to_memory: bool = False


class ExplainSelectionRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    term: str | None = Field(default=None, max_length=300)
    section_id: str | None = Field(default=None, max_length=200)
    explainer_id: str | None = Field(default=None, max_length=200)
    depth_tier: str | None = Field(default=None, max_length=64)


# ── service + error helpers ──────────────────────────────────────────


def _service(request: Request) -> PaperService:
    state = request.app.state
    service = getattr(state, "paper_service", None)
    if service is None:
        from app.config import get_settings
        from app.modules.papers.storage import resolve_papers_paths

        settings = getattr(state, "settings", None) or get_settings()
        paths = getattr(state, "paper_paths", None) or resolve_papers_paths(settings)
        service = PaperService(state.db, settings, paths=paths)
        state.paper_service = service
        state.paper_paths = service.paths
        return service
    # Tests (conftest) may swap ``app.state.db`` after create_app; keep the
    # service pointed at the app's live connection so its registry works.
    live_db = getattr(state, "db", None)
    if live_db is not None and getattr(service, "app_db", None) is not live_db:
        try:
            service.app_db = live_db
            service.repo = service.repo.__class__(live_db)
        except Exception:
            logger.debug("papers: could not rebind paper service db", exc_info=True)
    return service


@contextmanager
def _paper_errors() -> Iterator[None]:
    try:
        yield
    except HTTPException:
        raise
    except PaperModelError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=exc.message or str(exc),
        ) from exc
    except PaperNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc) or "paper not found",
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc) or "not found",
        ) from exc
    except ValueError as exc:
        message = str(exc) or "invalid request"
        if "calibration_required" in message:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="calibration_required",
            ) from exc
        if message.startswith("payload_too_large"):
            raise HTTPException(
                status_code=413,
                detail=message,
            ) from exc
        if "does not belong" in message or "belongs to" in message:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="not found",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        ) from exc


def _artifact_url(service: PaperService, token: str) -> str:
    return f"/v1/papers/media/{token}"


def _signed_crop_url(
    service: PaperService, user_id: str, paper_id: str, relpath: str
) -> str | None:
    target = str(relpath or "").strip()
    if not target:
        return None
    try:
        token = service.tokens.issue(
            "crop", user_id, paper_id, relpath=target
        )
    except ValueError:
        return None
    return _artifact_url(service, token)


def _enrich_figure(
    service: PaperService, user_id: str, paper_id: str, figure: dict[str, Any]
) -> dict[str, Any]:
    out = dict(figure)
    rel = str(out.pop("crop_relpath", "") or "")
    out["image_url"] = _signed_crop_url(service, user_id, paper_id, rel)
    return out


def _enrich_explainer(paper_id: str, explainer: dict[str, Any]) -> dict[str, Any]:
    explainer_id = str(explainer.get("explainer_id") or "")
    safe_paper = quote(paper_id, safe="_-")
    safe_explainer = quote(explainer_id, safe="_-")
    out = dict(explainer)
    out.update(
        {
            "view_url": (
                f"/papers/view?id={safe_paper}&explainer={safe_explainer}"
            ),
            "view_token_url": (
                f"/v1/papers/{safe_paper}/explainers/"
                f"{safe_explainer}/view-token"
            ),
            "download_url": (
                f"/v1/papers/{safe_paper}/explainers/"
                f"{safe_explainer}/download"
            ),
            "public_download_url": (
                f"/v1/papers/{safe_paper}/explainers/"
                f"{safe_explainer}/download?strip_personal=1"
            ),
        }
    )
    return out


def _managed_file(service: PaperService, rel: str) -> Path:
    if not rel:
        raise PaperNotFoundError("explainer file not found")
    try:
        path = service.paths.managed_path(rel)
    except ValueError as exc:
        raise PaperNotFoundError("explainer file not found") from exc
    if not path.is_file():
        raise PaperNotFoundError("explainer file not found")
    return path


def _download_filename(title: str, *, strip_personal: bool = False) -> str:
    suffix = "-explainer-public.html" if strip_personal else "-explainer.html"
    return f"{slugify(title)}{suffix}"


def _html_headers(*, attachment_filename: str | None = None) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": PaperSettings.ARTIFACT_CSP,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
    }
    if attachment_filename:
        headers["Content-Disposition"] = (
            f'attachment; filename="{attachment_filename}"'
        )
    return headers


# ── library / config / search / mastery / media ──────────────────────


@router.get("/config")
async def get_paper_config(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    del ctx
    service = _service(request)
    try:
        return await service.preflight()
    except PaperModelError as exc:
        config = service.build_config()
        config["configured"] = False
        config["error"] = exc.message or str(exc)
        return config
    except Exception as exc:  # noqa: BLE001 - config endpoint never raises
        config = service.build_config()
        config["configured"] = False
        config["error"] = f"{type(exc).__name__}: {exc}"
        return config


@router.get("")
async def list_papers(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    return {"papers": service.list_papers(ctx.user_id)}


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_paper(
    req: CreatePaperRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        # Fail loudly before persisting anything when the pinned model is
        # missing/invalid, so the user fixes config instead of waiting on a
        # queued paper that will fail at the analysis stage.
        await service.preflight()
        return await service.create_from_input(ctx.user_id, req.input)


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_paper(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    file: Annotated[UploadFile, File()],
    title: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    service = _service(request)
    max_bytes = service._limits().max_pdf_bytes
    filename = file.filename or ""
    data = bytearray()
    try:
        while True:
            chunk = await file.read(_UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"PDF exceeds maximum size of {max_bytes} bytes",
                )
    finally:
        await file.close()
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="uploaded file is empty; expected a PDF",
        )
    with _paper_errors():
        await service.preflight()
        return await service.create_from_upload(
            ctx.user_id, bytes(data), filename=filename, title=title or ""
        )


@router.get("/search")
async def search_papers(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    q: str = Query(default="", max_length=500),
    limit: int = Query(default=5, ge=1, le=20),
    paper_id: str | None = Query(default=None),
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.search(
            ctx.user_id, q, limit=limit, paper_id=paper_id
        )


@router.get("/analogies")
async def paper_analogies(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    paper_id: str = Query(...),
    anchor_domain: str = Query(default=""),
    limit: int = Query(default=3, ge=1, le=10),
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.find_analogies(
            ctx.user_id,
            paper_id,
            anchor_domain=anchor_domain,
            limit=limit,
        )


@router.get("/mastery")
async def paper_mastery(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    concept_id: str = Query(default=""),
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.get_mastery(ctx.user_id, concept_id=concept_id)


@router.get("/media/{token}")
def get_paper_media(token: str, request: Request) -> Response:
    service = _service(request)
    try:
        payload = service.tokens.verify(token)
    except PaperTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid or expired media token",
        ) from exc
    kind = payload["k"]
    user_id = payload["u"]
    paper_id = payload["p"]
    target = payload["e"]
    try:
        service.get_paper(paper_id, user_id)
    except PaperNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="paper not found",
        ) from exc

    if kind in ("artifact", "public_artifact", "download", "public_download"):
        is_public = kind in ("public_artifact", "public_download")
        is_download = kind in ("download", "public_download")
        try:
            service.get_explainer(paper_id, user_id, target)
        except PaperNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="explainer not found",
            ) from exc
        path = service.paths.explainer_path(paper_id, target, public=is_public)
        if not path.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="explainer not found",
            )
        headers = _html_headers()
        if is_download:
            try:
                title = str(
                    service.get_paper(paper_id, user_id).get("title") or "paper"
                )
            except Exception:  # noqa: BLE001 - filename fallback only
                title = "paper"
            headers["Content-Disposition"] = (
                f'attachment; filename="{_download_filename(title, strip_personal=is_public)}"'
            )
        return FileResponse(
            path=str(path),
            media_type="text/html; charset=utf-8",
            headers=headers,
        )

    # Crop: strictly inside ``<paper_id>/crops/``.
    rel = str(target or "")
    parts = Path(rel).parts
    if (
        not rel.startswith("crops/")
        or "\\" in rel
        or "\x00" in rel
        or len(parts) < 2
        or parts[0] != "crops"
        or any(part in ("", ".", "..") for part in parts)
        or Path(rel).is_absolute()
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid crop path",
        )
    try:
        safe_paper = clean_id(paper_id, "paper")
        crops_root = service.paths.crops_dir(safe_paper).resolve()
        path = service.paths.managed_path(f"{safe_paper}/{rel}").resolve()
        path.relative_to(crops_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid crop path",
        ) from exc
    if not path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="crop not found",
        )
    media_type = _CROP_MEDIA_TYPES.get(path.suffix.lower())
    if media_type is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="crop not found",
        )
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="crop not found",
        ) from exc
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
            "Referrer-Policy": "no-referrer",
        },
    )


# ── per-paper detail / IR / retry ────────────────────────────────────


@router.get("/{paper_id}")
async def get_paper_detail(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        detail = service.detail(paper_id, ctx.user_id)
    detail["figures"] = [
        _enrich_figure(service, ctx.user_id, paper_id, fig)
        for fig in detail.get("figures") or []
    ]
    explainers = [
        _enrich_explainer(paper_id, item)
        for item in detail.get("explainers") or []
    ]
    detail["explainers"] = explainers
    detail["latest_explainer"] = explainers[0] if explainers else None
    return detail


@router.delete("/{paper_id}")
async def delete_paper(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.delete_paper(paper_id, ctx.user_id)


@router.get("/{paper_id}/ir")
async def get_paper_ir(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.load_ir(paper_id, ctx.user_id)


@router.post("/{paper_id}/ingest/retry")
async def retry_ingest(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        row = service.get_paper(paper_id, ctx.user_id)
        if str(row.get("status") or "") in ACTIVE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="paper ingest is already in progress",
            )
        service.update_paper(
            paper_id,
            status="queued",
            stage="queued",
            progress=0.0,
            message="Queued for ingestion",
            error=None,
        )
        await service.start_ingest(paper_id, ctx.user_id)
        summary = service.paper_summary(
            service.get_paper(paper_id, ctx.user_id)
        )
    return {
        "ok": True,
        "paper_id": paper_id,
        "status": summary["status"],
        "paper": summary,
    }


# ── calibration ──────────────────────────────────────────────────────


@router.get("/{paper_id}/calibration")
async def get_paper_calibration(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.get_calibration_state(paper_id, ctx.user_id)


@router.post("/{paper_id}/calibration/start")
async def start_paper_calibration(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    req: StartCalibrationRequest | None = None,
) -> dict[str, Any]:
    service = _service(request)
    include_journal = bool(req.include_journal) if req is not None else False
    with _paper_errors():
        return service.start_calibration(
            ctx.user_id, paper_id, include_journal=include_journal
        )


@router.post("/{paper_id}/calibration/answer")
async def answer_paper_calibration(
    paper_id: str,
    req: AnswerRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.answer_calibration(
            ctx.user_id,
            paper_id,
            req.calibration_id,
            req.step_id,
            req.answer,
        )


@router.post("/{paper_id}/calibration/override")
async def override_paper_calibration(
    paper_id: str,
    req: OverrideRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.quick_override(
            ctx.user_id,
            paper_id,
            req.depth_tier,
            goal=req.goal,
            anchor_domains=req.anchor_domains,
        )


# ── explainers ───────────────────────────────────────────────────────


@router.post("/{paper_id}/explainers", status_code=status.HTTP_202_ACCEPTED)
async def create_paper_explainer(
    paper_id: str,
    req: CreateExplainerRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        result = await service.start_compile(
            paper_id,
            ctx.user_id,
            req.calibration_id,
            include_journal=bool(req.include_journal),
        )
    response: dict[str, Any] = {
        "status": result.get("status", "compiling"),
        "paper_id": paper_id,
        "task_id": result.get("task_id"),
        "explainer_id": result.get("explainer_id"),
    }
    return response


@router.get("/{paper_id}/explainers")
async def list_paper_explainers(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        items = service.list_explainers(paper_id, ctx.user_id)
    return {
        "explainers": [_enrich_explainer(paper_id, item) for item in items]
    }


@router.get("/{paper_id}/explainers/{explainer_id}/view-token")
async def get_explainer_view_token(
    paper_id: str,
    explainer_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    strip_personal: bool = Query(default=False),
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        record = service.get_explainer(paper_id, ctx.user_id, explainer_id)
        summary = service.explainer_summary(record)
        if strip_personal:
            public_rel = str(record.get("public_html_relpath") or "")
            _managed_file(service, public_rel)
            kind = "public_artifact"
        else:
            _managed_file(service, str(record.get("html_relpath") or ""))
            kind = "artifact"
        token, expires_at = service.tokens.issue_with_expiry(
            kind, ctx.user_id, paper_id, explainer_id=explainer_id
        )
    return {
        "token": token,
        "url": _artifact_url(service, token),
        "explainer_id": explainer_id,
        "paper_id": paper_id,
        "size_bytes": summary["size_bytes"],
        "qa_ok": summary["qa_ok"],
        "public_available": summary["public_available"],
        "expires_at": expires_at,
        "created_at": summary["created_at"],
    }


@router.get("/{paper_id}/explainers/{explainer_id}/download-token")
async def get_explainer_download_token(
    paper_id: str,
    explainer_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    strip_personal: bool = Query(default=False),
) -> dict[str, Any]:
    """Short-lived signed URL for native apps to open the save in a browser."""
    service = _service(request)
    with _paper_errors():
        record = service.get_explainer(paper_id, ctx.user_id, explainer_id)
        summary = service.explainer_summary(record)
        rel = str(
            record.get(
                "public_html_relpath" if strip_personal else "html_relpath"
            )
            or ""
        )
        path = _managed_file(service, rel)
        kind = "public_download" if strip_personal else "download"
        token, expires_at = service.tokens.issue_with_expiry(
            kind, ctx.user_id, paper_id, explainer_id=explainer_id
        )
        title = str(
            service.get_paper(paper_id, ctx.user_id).get("title") or "paper"
        )
        filename = _download_filename(title, strip_personal=bool(strip_personal))
        size_bytes = path.stat().st_size
    return {
        "url": _artifact_url(service, token),
        "filename": filename,
        "size_bytes": size_bytes,
        "strip_personal": bool(strip_personal),
        "qa_ok": summary["qa_ok"],
        "public_available": summary["public_available"],
        "expires_at": expires_at,
    }


@router.get("/{paper_id}/explainers/{explainer_id}/download")
async def download_paper_explainer(
    paper_id: str,
    explainer_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    strip_personal: bool = Query(default=False),
) -> Response:
    service = _service(request)
    with _paper_errors():
        record = service.get_explainer(paper_id, ctx.user_id, explainer_id)
        rel = str(
            record.get(
                "public_html_relpath" if strip_personal else "html_relpath"
            )
            or ""
        )
        path = _managed_file(service, rel)
        title = str(
            service.get_paper(paper_id, ctx.user_id).get("title")
            or "paper"
        )
    filename = _download_filename(title, strip_personal=bool(strip_personal))
    return FileResponse(
        path=str(path),
        media_type="text/html; charset=utf-8",
        headers=_html_headers(attachment_filename=filename),
    )


# ── telemetry events + insights ──────────────────────────────────────


@router.post("/{paper_id}/events")
async def record_paper_event(
    paper_id: str,
    req: EventRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        service.record_event(
            ctx.user_id,
            paper_id,
            req.explainer_id,
            req.event_type,
            req.payload,
        )
    return {"ok": True}


@router.get("/{paper_id}/insights")
async def list_paper_insights(
    paper_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return service.list_insights(ctx.user_id, paper_id, limit=limit)


@router.post("/{paper_id}/insights")
async def save_paper_insight(
    paper_id: str,
    req: InsightRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        result = service.save_insight(
            ctx.user_id,
            paper_id,
            req.text,
            explainer_id=req.explainer_id,
            analogy_id=req.analogy_id,
            schema_tag=req.schema_tag,
            section_id=req.section_id,
            save_to_memory=bool(req.save_to_memory),
        )
    return result


@router.post("/{paper_id}/explain-selection")
async def explain_paper_selection(
    paper_id: str,
    req: ExplainSelectionRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> dict[str, Any]:
    service = _service(request)
    with _paper_errors():
        return await service.explain_selection(
            ctx.user_id,
            paper_id,
            req.text,
            term=req.term,
            section_id=req.section_id,
            explainer_id=req.explainer_id,
            depth_tier=req.depth_tier,
        )


__all__ = ["router"]
