"""Agent tools for the research-paper knowledge layer.

``PaperTools`` exposes read-only chat tools (search, claim, figure, analogies,
mastery). ``PaperJobTools`` exposes the internal write/orchestration tools used
only by the TaskEngine DAG and the scheduled consolidation job runner; those
never enter an interactive chat turn.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.modules.papers.service import PaperService


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


class PaperTools:
    """Read-only wrappers over ``PaperService`` for chat/voice turns."""

    def __init__(self, service: PaperService) -> None:
        self.service = service

    def papers_search(
        self,
        query: str,
        user_id: str = "local-user",
        limit: int = 5,
        paper_id: str | None = None,
    ) -> dict[str, Any]:
        """Search saved papers and claims by keyword; returns matching nodes and explainer cards."""
        try:
            return self.service.search(
                user_id, query, limit=limit, paper_id=paper_id
            )
        except LookupError as exc:
            return _error("not_found", str(exc) or "paper not found")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

    def papers_get_claim(
        self,
        paper_id: str,
        query: str = "",
        unit_id: str | None = None,
        user_id: str = "local-user",
    ) -> dict[str, Any]:
        """Read a saved paper claim with its verbatim quote, scope conditions, and verification status."""
        try:
            return self.service.get_claim(
                user_id, paper_id, query=query, unit_id=unit_id
            )
        except LookupError as exc:
            return _error("not_found", str(exc) or "paper not found")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

    def papers_get_figure(
        self,
        paper_id: str,
        figure_id: str,
        user_id: str = "local-user",
    ) -> dict[str, Any]:
        """Read a saved paper figure's caption, analysis summary, and hotspots (never file paths)."""
        try:
            return self.service.get_figure(user_id, paper_id, figure_id)
        except LookupError as exc:
            return _error("not_found", str(exc) or "paper not found")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

    def papers_find_analogies(
        self,
        paper_id: str,
        anchor_domain: str = "",
        limit: int = 3,
        user_id: str = "local-user",
    ) -> dict[str, Any]:
        """Return persisted cross-domain analogies for a paper, falling back to graph candidates."""
        try:
            return self.service.find_analogies(
                user_id, paper_id, anchor_domain=anchor_domain, limit=limit
            )
        except LookupError as exc:
            return _error("not_found", str(exc) or "paper not found")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

    def papers_get_insights(
        self,
        paper_id: str,
        limit: int = 20,
        user_id: str = "local-user",
    ) -> dict[str, Any]:
        """Read saved personal insights for a paper."""
        try:
            data = self.service.list_insights(user_id, paper_id, limit=limit)
            return {"ok": True, "paper_id": paper_id, **data}
        except LookupError as exc:
            return _error("not_found", str(exc) or "paper not found")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

    def papers_get_mastery(
        self,
        concept_id: str = "",
        user_id: str = "local-user",
    ) -> dict[str, Any]:
        """Read concept mastery records (FSRS stage/stability) for a concept or the whole library."""
        try:
            return self.service.get_mastery(user_id, concept_id=concept_id)
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the read-only agent-facing tool map."""
        return {
            "papers_search": self.papers_search,
            "papers_get_claim": self.papers_get_claim,
            "papers_get_figure": self.papers_get_figure,
            "papers_find_analogies": self.papers_find_analogies,
            "papers_get_insights": self.papers_get_insights,
            "papers_get_mastery": self.papers_get_mastery,
        }


class PaperJobTools:
    """Internal DAG/job tools for ingestion, compilation and consolidation."""

    def __init__(self, service: PaperService) -> None:
        self.service = service

    async def paper_ingest(
        self, paper_id: str, user_id: str = ""
    ) -> dict[str, Any]:
        """Internal job tool: run the full paper acquisition/parse/analyze/ingest pipeline."""
        summary = await self.service.run_ingest(paper_id, user_id or None)
        return {"ok": True, "paper_id": paper_id, "paper": summary}

    async def paper_compile(
        self,
        paper_id: str,
        user_id: str = "",
        calibration_id: str = "",
        include_journal: bool = False,
        explainer_id: str = "",
    ) -> dict[str, Any]:
        """Internal job tool: compile the calibrated interaction explainer artifact."""
        result = await self.service.run_compile(
            paper_id,
            user_id,
            calibration_id or None,
            include_journal=bool(include_journal),
            explainer_id=explainer_id or None,
        )
        if isinstance(result, dict):
            result.setdefault("ok", True)
            return result
        return {"ok": True, "result": result}

    async def paper_consolidate(self) -> dict[str, Any]:
        """Internal job tool: process pending paper telemetry and mastery updates."""
        result = await self.service.consolidate()
        if not isinstance(result, dict):
            result = {"result": result}
        result.setdefault("ok", True)
        return result

    def as_job_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return only the internal orchestration tools for the background registries."""
        return {
            "paper_ingest": self.paper_ingest,
            "paper_compile": self.paper_compile,
            "paper_consolidate": self.paper_consolidate,
        }


__all__ = ["PaperJobTools", "PaperTools"]
