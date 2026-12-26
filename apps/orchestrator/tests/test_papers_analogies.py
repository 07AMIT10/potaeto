"""Tests for analogies, personal context collection, and telemetry consolidation."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from app.db.connection import connect_db, run_migrations
from app.modules.papers import analogies as analogies_mod
from app.modules.papers import calibration as calibration_mod
from app.modules.papers import consolidate as consolidate_mod
from app.modules.papers import mastery as mastery_mod
from app.modules.papers import personal_context as context_mod
from app.modules.papers.graph import PapersGraph, connect_papers_db
from app.modules.papers.ir import empty_ir, normalize_ir
from app.modules.papers.llm import PaperModelError
from app.modules.papers.settings import PROMPT_VERSIONS


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _make_ir(
    paper_id: str = "p1",
    title: str = "Feedback Control of Networks",
    *,
    domain_tags: list[str] | None = None,
    mechanism_tags: list[str] | None = None,
    mechanism_summary: str | None = None,
    claim_text: str = "Proportional feedback reduces oscillation.",
    claim_scope: list[str] | None = None,
    extra_claims: list[dict] | None = None,
    prereq_name: str = "Feedback",
) -> dict:
    ir = empty_ir(paper_id, "u1")
    ir["metadata"]["title"] = title
    ir["metadata"]["abstract"] = "Error-driven feedback stabilizes networks."
    ir["blocks"] = [
        {"id": "b1", "type": "paragraph", "text": claim_text, "page": 1}
    ]
    ir["sections"] = [
        {"id": "sec_1", "title": "Introduction", "level": 1, "page": 1, "blocks": ["b1"]}
    ]
    units = [
        {
            "id": "ru_1",
            "type": "claim",
            "text": claim_text,
            "quote": claim_text,
            "scope_conditions": claim_scope if claim_scope is not None else ["linear systems"],
        }
    ]
    if extra_claims:
        units.extend(extra_claims)
    ir["rhetorical_units"] = units
    structural = ir["structural"]
    structural["mechanism_summary"] = (
        mechanism_summary
        or "An error-driven feedback loop corrects deviations to stabilize a system."
    )
    structural["mechanism_tags"] = mechanism_tags or ["feedback_loop", "stability"]
    structural["domain_tags"] = domain_tags or ["control_theory"]
    structural["failure_modes"] = ["delay causes oscillation"]
    structural["solvent"] = {
        "background": "Networks oscillate under delay.",
        "purpose": "Stabilize networks with feedback.",
        "mechanism": "Error-driven correction.",
        "findings": "Correction reduces oscillation.",
    }
    structural["prerequisites"] = [
        {
            "name": prereq_name,
            "description": "Output compared to target drives correction.",
            "difficulty": 3,
            "importance": 4,
            "probe": {
                "question": "What is feedback?",
                "options": ["Output compared to target drives correction", "Noise", "Nothing", "Feedforward"],
                "correct_index": 0,
                "explanation": "Feedback compares output to target.",
                "counterfactual": "If feedback is removed, what breaks?",
            },
        }
    ]
    return normalize_ir(ir)


class AsyncFakeLLM:
    def __init__(self, raw=None, *, error=None):
        self.raw = raw
        self.error = error
        self.calls: list[tuple[str, str, dict]] = []

    def _respond(self, mode: str, prompt: str, kwargs: dict):
        self.calls.append((mode, prompt, kwargs))
        if self.error is not None:
            raise self.error
        return self.raw

    async def complete_json(self, prompt: str, **kwargs):
        return self._respond("complete_json", prompt, kwargs)

    async def cached_json(self, prompt: str, **kwargs):
        return self._respond("cached_json", prompt, kwargs)


class SyncFakeLLM:
    def __init__(self, raw=None, *, error=None):
        self.raw = raw
        self.error = error
        self.calls: list[tuple[str, str, dict]] = []

    def _respond(self, mode: str, prompt: str, kwargs: dict):
        self.calls.append((mode, prompt, kwargs))
        if self.error is not None:
            raise self.error
        return self.raw

    def complete_json(self, prompt: str, **kwargs):
        return self._respond("complete_json", prompt, kwargs)

    def cached_json(self, prompt: str, **kwargs):
        return self._respond("cached_json", prompt, kwargs)


# ---------------------------------------------------------------------------
# Analogies
# ---------------------------------------------------------------------------


def _valid_llm_card() -> dict:
    return {
        "analogy_id": "an-valid-1",
        "title": "Feedback loop ↔ thermodynamic restoring force",
        "source_domain": "thermodynamics",
        "target_domain": "control_theory",
        "structural_mapping": [
            {
                "source_role": "Restoring force toward equilibrium",
                "paper_mechanism": "Error-driven corrective action",
                "shared_invariant": "Deviation from a set point generates a counteracting response",
            },
            {
                "source_role": "Viscous damping",
                "paper_mechanism": "Proportional gain",
                "shared_invariant": "Dissipation controls oscillation amplitude",
            },
        ],
        "disanalogies": [
            "Thermodynamic equilibrium is statistical while the controller is deterministic.",
            "Units and timescales differ between heat flow and signal correction.",
        ],
        "formal_escape_hatch": "Check the linear ODE stability condition before transferring thermodynamic bounds.",
        "schema_label": "restoring_feedback",
        "schema_summary": "Deviation-driven counteraction stabilizes a system.",
        "transfer_prompt": "Where does restoring feedback appear in your thermodynamic models?",
        "confidence": 0.82,
    }


async def _generate_analogies(ir, llm, graph, *, cache=None, max_analogies=3, context=None):
    calibration = {
        "goal": "first_principles",
        "depth_tier": "first_principles",
        "anchor_domains": ["thermodynamics"],
    }
    personal_context = context or {
        "anchor_domains": [
            {"domain": "thermodynamics", "label": "Thermodynamics", "weight": 1.0, "source": "memories"}
        ],
        "familiar_concepts": ["Entropy", "Equilibrium"],
        "interests": ["heat engines"],
    }
    return await analogies_mod.generate_analogies(
        ir,
        calibration,
        personal_context,
        llm,
        graph,
        user_id="u1",
        paper_id=ir["paper_id"],
        cache=cache,
        max_analogies=max_analogies,
    )


def test_verify_analogy_checks_correspondence_and_breakdown():
    card = _valid_llm_card()
    assert analogies_mod.verify_analogy(card) == {
        "correspondence_ok": True,
        "breakdown_ok": True,
    }
    no_mapping = {**card, "structural_mapping": []}
    assert analogies_mod.verify_analogy(no_mapping)["correspondence_ok"] is False
    missing_field = {
        **card,
        "structural_mapping": [
            {"source_role": "a", "paper_mechanism": "", "shared_invariant": "c"}
        ],
    }
    assert analogies_mod.verify_analogy(missing_field)["correspondence_ok"] is False
    one_dis = {**card, "disanalogies": ["only one"]}
    assert analogies_mod.verify_analogy(one_dis)["breakdown_ok"] is False
    no_hatch = {**card, "formal_escape_hatch": ""}
    assert analogies_mod.verify_analogy(no_hatch)["breakdown_ok"] is False
    assert analogies_mod.verify_analogy(None) == {
        "correspondence_ok": False,
        "breakdown_ok": False,
    }


@pytest.mark.asyncio
async def test_generate_analogies_llm_verifier_and_idempotent_persistence(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir("p1")
    graph.ingest_ir(ir, user_id="u1")
    llm = AsyncFakeLLM({"analogies": [_valid_llm_card()]})
    cards = await _generate_analogies(ir, llm, graph)
    assert len(cards) == 1
    card = cards[0]
    assert set(card.keys()) == {
        "analogy_id",
        "title",
        "source_domain",
        "target_domain",
        "structural_mapping",
        "disanalogies",
        "formal_escape_hatch",
        "schema_label",
        "schema_summary",
        "transfer_prompt",
        "confidence",
        "source",
        "verifier",
    }
    assert card["source"] == "llm"
    assert card["verifier"] == {"correspondence_ok": True, "breakdown_ok": True}
    assert card["analogy_id"] == "analogy:an-valid-1"
    assert llm.calls[0][0] == "complete_json"
    node = graph.get_node(card["analogy_id"])
    assert node["layer"] == "personal"
    assert node["visibility"] == "private_user"
    assert node["paper_id"] == "p1"
    assert node["node_type"] == "analogy"
    edges = graph.active_edges(user_id="u1", src_id=card["analogy_id"], rel_type="ANALOGOUS_TO")
    assert edges

    # Cached call uses cached_json with the analogies prompt version.
    cached_llm = AsyncFakeLLM({"analogies": [_valid_llm_card()]})
    cards2 = await _generate_analogies(ir, cached_llm, graph, cache=object())
    assert cards2[0]["analogy_id"] == card["analogy_id"]
    assert cached_llm.calls[0][0] == "cached_json"
    assert cached_llm.calls[0][2]["cache_tag"] == PROMPT_VERSIONS["analogies"]
    assert cached_llm.calls[0][2]["paper_id"] == "p1"
    analogies = graph.list_nodes(user_id="u1", node_type="analogy")
    assert len(analogies) == 1
    graph.close()


@pytest.mark.asyncio
async def test_generate_analogies_fallback_and_error_propagation(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir("p1")
    graph.ingest_ir(ir, user_id="u1")

    # Invalid card content triggers deterministic graph fallback.
    bad_llm = AsyncFakeLLM({"analogies": [{"title": "missing everything"}]})
    cards = await _generate_analogies(ir, bad_llm, graph)
    assert 1 <= len(cards) <= 3
    for card in cards:
        assert card["source"] == "graph"
        assert card["verifier"] == {"correspondence_ok": True, "breakdown_ok": True}
        assert len(card["disanalogies"]) >= 2
        assert card["formal_escape_hatch"]
        assert card["structural_mapping"]
    ids = [c["analogy_id"] for c in cards]
    assert len(set(ids)) == len(ids)
    count_before = len(graph.list_nodes(user_id="u1", node_type="analogy"))
    cards_again = await _generate_analogies(ir, AsyncFakeLLM({}), graph)
    assert [c["analogy_id"] for c in cards_again] == ids
    assert len(graph.list_nodes(user_id="u1", node_type="analogy")) == count_before

    # invalid_json model errors degrade to fallback, auth errors propagate loudly.
    invalid_json_llm = AsyncFakeLLM(error=PaperModelError("invalid_json", "bad json"))
    fallback_cards = await _generate_analogies(ir, invalid_json_llm, graph)
    assert fallback_cards and fallback_cards[0]["source"] == "graph"
    auth_llm = AsyncFakeLLM(error=PaperModelError("provider_auth", "expired key"))
    with pytest.raises(PaperModelError) as excinfo:
        await _generate_analogies(ir, auth_llm, graph)
    assert excinfo.value.code == "provider_auth"
    graph.close()


@pytest.mark.asyncio
async def test_record_analogy_feedback_promotes_schema_and_records_flop(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir("p1")
    graph.ingest_ir(ir, user_id="u1")
    cards = await _generate_analogies(
        ir, AsyncFakeLLM({"analogies": [_valid_llm_card()]}), graph
    )
    analogy_id = cards[0]["analogy_id"]
    result = analogies_mod.record_analogy_feedback(
        graph,
        user_id="u1",
        paper_id="p1",
        explainer_id="exp1",
        analogy_id=analogy_id,
        verdict="clicked",
    )
    assert result["promoted"] is True
    assert result["verdict"] == "clicked"
    assert result["schema_node_id"] == "schema:restoring-feedback"
    schema = graph.get_node("schema:restoring-feedback")
    assert schema["visibility"] == "public_paper"
    assert schema["layer"] == "abstracted"
    assert graph.active_edges(user_id="u1", rel_type="EXPLAINS_CLICKED")
    edges = graph.active_edges(
        user_id="u1", src_id=analogy_id, rel_type="INSTANTIATES_SCHEMA"
    )
    assert edges and edges[0]["dst_id"] == "schema:restoring-feedback"

    flopped = analogies_mod.record_analogy_feedback(
        graph,
        user_id="u1",
        paper_id="p1",
        explainer_id="exp1",
        analogy_id="analogy:other-card",
        verdict="flopped",
        source_domain="chemistry",
    )
    assert flopped["promoted"] is False
    assert flopped["verdict"] == "flopped"
    assert graph.active_edges(user_id="u1", rel_type="EXPLAINS_FLOPPED")
    with pytest.raises(ValueError):
        analogies_mod.record_analogy_feedback(
            graph,
            user_id="u1",
            paper_id="p1",
            analogy_id=analogy_id,
            verdict="maybe",
        )
    graph.close()


# ---------------------------------------------------------------------------
# Personal context
# ---------------------------------------------------------------------------


def _migrated_memory_db() -> sqlite3.Connection:
    conn = connect_db(":memory:")
    run_migrations(conn)
    conn.execute("INSERT INTO users(id, name) VALUES ('u1', 'Alex')")
    conn.execute("INSERT INTO users(id, name) VALUES ('u2', 'Other')")
    now = "2026-01-02 03:04:05"
    memories = [
        ("m1", "u1", "I deeply enjoy control theory feedback loops", "interest", 0),
        ("m2", "u1", "We use neural machine learning models for attention", "fact", 0),
        ("m3", "u1", "Deleted memory keyword thermodynamics", "fact", 1),
        ("m4", "u2", "Other user loves chemistry catalysts", "fact", 0),
    ]
    for mid, uid, content, kind, deleted in memories:
        conn.execute(
            "INSERT INTO memories(id, user_id, content, kind, source, status, deleted, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, 'user', 'active', ?, ?, ?)",
            (mid, uid, content, kind, deleted, now, now),
        )
    conn.execute(
        "INSERT INTO conversations(id, user_id, entity_id, title) VALUES ('c1', 'u1', 'e1', 'Research chat')"
    )
    conn.execute(
        "INSERT INTO conversations(id, user_id, entity_id, title) VALUES ('c2', 'u2', 'e2', 'Other chat')"
    )
    conn.execute(
        "INSERT INTO conversation_summaries(conversation_id, summary, updated_at) "
        "VALUES ('c1', 'We discussed convex optimization and lagrangian duality.', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO conversation_summaries(conversation_id, summary, updated_at) "
        "VALUES ('c2', 'Other user discussed clinical medicine trials.', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO notes(id, user_id, title, quote, body, source, status, tags_json, "
        "captured_at, created_at, updated_at, deleted_at) VALUES "
        "('n1', 'u1', 'Notes on optimization', 'Convex problems', 'Lagrangian constraints matter', "
        "'manual', 'confirmed', '[\"optimization\", \"reading\"]', ?, ?, ?, NULL)",
        (now, now, now),
    )
    conn.execute(
        "INSERT INTO notes(id, user_id, title, quote, body, source, status, tags_json, "
        "captured_at, created_at, updated_at, deleted_at) VALUES "
        "('n2', 'u1', 'Deleted note', 'thermodynamics entropy', '', 'manual', 'confirmed', '[]', ?, ?, ?, ?)",
        (now, now, now, now),
    )
    journal_rows = [
        ("j1", "u1", "server_verified", "done", None, {"facts": ["I read about enthalpy and thermodynamics"], "open_loops": ["quantum optics"]}),
        ("j2", "u1", "receiving", "done", None, {"facts": ["pre-state zebrafish"]}),
        ("j3", "u1", "server_verified", "pending", None, {"facts": ["pending state zebrafish"]}),
        ("j4", "u1", "server_verified", "done", now, {"facts": ["deleted state zebrafish"]}),
        ("j5", "u2", "server_verified", "done", None, {"facts": ["other user cryptography"]}),
    ]
    for idx, (jid, uid, state, summary_status, deleted_at, summary) in enumerate(journal_rows):
        conn.execute(
            "INSERT INTO journal_entries(id, user_id, device_id, session_id, captured_at, "
            "state, summary_status, summary_json, deleted_at, created_at, updated_at) "
            "VALUES (?, ?, 'dev1', ?, ?, ?, ?, ?, ?, ?, ?)",
            (jid, uid, f"sess{idx}", now, state, summary_status, json.dumps(summary), deleted_at, now, now),
        )
    conn.commit()
    return conn


def test_collect_personal_context_journal_opt_in_and_isolation(tmp_path):
    app_db = _migrated_memory_db()
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir(
        "p1",
        "Distributed Systems Consensus Control",
        domain_tags=["distributed_systems"],
        prereq_name="Feedback",
    )
    graph.ingest_ir(ir, user_id="u1")
    graph.upsert_mastery(
        "u1", "concept:feedback", stage="working", fsrs_stability=10.0,
        last_evidence_at=_now_iso(),
    )
    graph.upsert_node(
        "insight:u1:1",
        user_id="u1",
        paper_id="p1",
        node_type="insight",
        layer="personal",
        title="My insight",
        content="Consensus is a feedback loop across nodes",
        visibility="private_user",
    )
    changes_before = app_db.total_changes

    ctx = context_mod.collect_personal_context(app_db, graph, "u1", limit=40)
    assert app_db.total_changes == changes_before
    assert ctx["private_user_only"] is True
    assert ctx["journal_included"] is False
    assert "journal" not in ctx["sources_used"]
    assert all(s["source"] != "journal" for s in ctx["lesson_snippets"])
    assert all(s["visibility"] == "private_user" for s in ctx["lesson_snippets"])
    assert all(set(s.keys()) == {"text", "source", "visibility"} for s in ctx["lesson_snippets"])
    assert all(set(d.keys()) == {"domain", "label", "weight", "source"} for d in ctx["anchor_domains"])
    weights = [d["weight"] for d in ctx["anchor_domains"]]
    assert weights == sorted(weights, reverse=True)
    domains = {d["domain"] for d in ctx["anchor_domains"]}
    assert "control_theory" in domains
    assert "machine_learning" in domains
    assert "optimization" in domains
    assert "distributed_systems" in domains
    assert "thermodynamics" not in domains  # only in deleted/journal rows
    assert "Feedback" in ctx["familiar_concepts"]
    assert ctx["interests"]
    joined = " ".join(s["text"] for s in ctx["lesson_snippets"])
    assert "zebrafish" not in joined  # unverified/pending/deleted journal excluded
    assert "cryptography" not in joined  # other user excluded
    assert "Deleted memory" not in joined
    assert "Deleted note" not in joined
    assert "Chemistry" not in " ".join(ctx["interests"])
    assert "memories" in ctx["sources_used"]
    assert "conversation_summaries" in ctx["sources_used"]
    assert "notes" in ctx["sources_used"]
    assert "papers" in ctx["sources_used"]
    assert "concept_mastery" in ctx["sources_used"]

    ctx_journal = context_mod.collect_personal_context(
        app_db, graph, "u1", include_journal=True, limit=40
    )
    assert ctx_journal["journal_included"] is True
    assert "journal" in ctx_journal["sources_used"]
    journal_snippets = [
        s for s in ctx_journal["lesson_snippets"] if s["source"] == "journal"
    ]
    assert journal_snippets
    assert all(s["visibility"] == "private_user" for s in journal_snippets)
    assert all(s["visibility"] == "private_user" for s in ctx_journal["lesson_snippets"])
    assert any("enthalpy" in s["text"] for s in journal_snippets)
    joined_j = " ".join(s["text"] for s in ctx_journal["lesson_snippets"])
    assert "zebrafish" not in joined_j
    assert "cryptography" not in joined_j
    thermo = [d for d in ctx_journal["anchor_domains"] if d["domain"] == "thermodynamics"]
    assert thermo and thermo[0]["source"] == "journal"
    graph.close()
    app_db.close()


def test_collect_personal_context_missing_tables_and_fallback_tokens():
    bare = sqlite3.connect(":memory:")
    empty = context_mod.collect_personal_context(bare, None, "u1")
    assert empty["anchor_domains"] == []
    assert empty["familiar_concepts"] == []
    assert empty["lesson_snippets"] == []
    assert empty["private_user_only"] is True
    assert empty["journal_included"] is False
    bare.close()

    conn = _migrated_memory_db()
    conn.execute("DELETE FROM memories")
    conn.execute("DELETE FROM conversation_summaries")
    conn.execute("DELETE FROM notes")
    conn.execute(
        "INSERT INTO memories(id, user_id, content, kind, source, status, deleted, "
        "created_at, updated_at) VALUES ('mx', 'u1', "
        "'widgets frobnicators gadgets and frameworkless doodads', "
        "'fact', 'user', 'active', 0, datetime('now'), datetime('now'))"
    )
    conn.commit()
    ctx = context_mod.collect_personal_context(conn, None, "u1")
    assert ctx["anchor_domains"]
    assert any(
        d["domain"] in {"widgets", "frobnicators", "gadgets", "doodads"}
        for d in ctx["anchor_domains"]
    )
    assert ctx["private_user_only"] is True
    conn.close()


# ---------------------------------------------------------------------------
# Consolidation
# ---------------------------------------------------------------------------


def test_process_pending_telemetry_idempotent_and_never_writes_memories(tmp_path):
    app_db = connect_db(":memory:")
    run_migrations(app_db)
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir("p1")
    graph.ingest_ir(ir, user_id="u1")
    events = [
        ("QUIZ_ANSWER", {"concept_id": "concept:feedback", "correct": True, "certainty": "certain"}),
        ("QUIZ_ANSWER", {"concept_id": "concept:stability", "correct": False, "certainty": "certain", "question": "What is stability?"}),
        ("POE_ANSWER", {"concept_id": "concept:poe-concept", "correct": False, "certainty": "somewhat_sure"}),
        (
            "ANALOGY_FEEDBACK",
            {
                "analogy_id": "analogy:telemetry-a1",
                "verdict": "clicked",
                "schema_label": "Amortized Bottleneck",
                "schema_summary": "Shared bottleneck invariant",
                "source_domain": "control_theory",
            },
        ),
        ("CONFUSION_SIGNAL", {"text": "Confused about damping", "node_id": "concept:feedback"}),
        ("EXPLAIN_SELECTION", {"text": "Equation 1", "term": "k_p"}),
        ("MICRO_EXP_RESULT", {"experiment_id": "exp-1", "observation": "gain 2 oscillates"}),
        ("SAVE_INSIGHT", {"text": "Great insight about feedback loops", "title": "Insight"}),
    ]
    event_ids = [
        graph.record_event(paper_id="p1", user_id="u1", event_type=etype, payload=payload)
        for etype, payload in events
    ]
    malformed_id = graph.record_event(
        paper_id="p1", user_id="u1", event_type="QUIZ_ANSWER", payload="not-json"
    )
    event_ids.append(malformed_id)
    other_user_event = graph.record_event(
        paper_id="p1", user_id="u2", event_type="CONFUSION_SIGNAL", payload={"text": "other"}
    )
    # A user-scoped pass only processes matching events and leaves the others pending.
    counts_u2 = consolidate_mod.process_pending_telemetry(graph, app_db, user_id="u2")
    assert counts_u2["processed"] == 1
    assert counts_u2["confusion"] == 1
    remaining = graph.pending_events()
    assert len(remaining) == len(event_ids)

    node_count_before = len(graph.list_nodes(user_id="u1", limit=1000))
    memory_count_before = app_db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    counts = consolidate_mod.process_pending_telemetry(graph, app_db, user_id="u1")
    assert counts["processed"] == len(event_ids)
    assert counts["failed"] == 0
    assert counts["quiz"] == 2  # malformed quiz payload skipped safely as ignored
    assert counts["poe"] == 1
    assert counts["analogy"] == 1
    assert counts["confusion"] == 1
    assert counts["explain_selection"] == 1
    assert counts["micro_experiment"] == 1
    assert counts["insight"] == 1
    assert counts["ignored"] == 1
    assert graph.pending_events() == []

    # Never writes global memories during telemetry consolidation.
    assert app_db.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == memory_count_before == 0
    assert graph.get_mastery_record("u1", "concept:feedback")["stage"] == "intuition"
    assert graph.get_mastery_record("u1", "concept:poe-concept") is not None
    personal_types = {
        n["node_type"]
        for n in graph.list_nodes(user_id="u1", layer="personal", limit=100)
    }
    assert {"misconception", "confusion", "explain_selection", "micro_experiment", "insight"} <= personal_types
    assert all(
        n["visibility"] == "private_user"
        for n in graph.list_nodes(user_id="u1", layer="personal", limit=100)
    )
    assert graph.active_edges(user_id="u1", rel_type="MISCONCEPTION_OF")
    assert graph.active_edges(user_id="u1", rel_type="CONFUSION_ABOUT")
    assert graph.active_edges(user_id="u1", rel_type="SELECTED_FROM")
    assert graph.active_edges(user_id="u1", rel_type="EXPLAINS_CLICKED")
    assert graph.get_node("schema:amortized-bottleneck")["visibility"] == "public_paper"
    assert graph.conn.execute("SELECT COUNT(*) FROM analogy_feedback").fetchone()[0] == 1
    assert len(graph.list_nodes(user_id="u1", limit=1000)) >= node_count_before

    # Idempotent second pass is a no-op.
    nodes_after = len(graph.list_nodes(user_id="u1", limit=1000))
    counts2 = consolidate_mod.process_pending_telemetry(graph, app_db, user_id="u1")
    assert counts2["processed"] == 0
    assert counts2["quiz"] == 0 and counts2["insight"] == 0
    assert len(graph.list_nodes(user_id="u1", limit=1000)) == nodes_after
    assert app_db.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
    graph.close()
    app_db.close()


def test_save_insight_layer3_and_explicit_memory_boundary(tmp_path):
    app_db = connect_db(":memory:")
    run_migrations(app_db)
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    graph.ingest_ir(_make_ir("p1"), user_id="u1")
    memories_before = app_db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    result = consolidate_mod.save_insight(
        app_db,
        graph,
        user_id="u1",
        paper_id="p1",
        explainer_id="exp1",
        text="Bridges feedback control and consensus.",
        save_to_memory=False,
        title="Bridge",
    )
    assert result["ok"] is True
    assert result["saved_to_memory"] is False
    assert result["memory_id"] is None
    assert app_db.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == memories_before
    node = graph.get_node(result["node_id"])
    assert node["layer"] == "personal"
    assert node["visibility"] == "private_user"
    assert node["node_type"] == "insight"
    assert node["paper_id"] == "p1"
    assert node["content"] == "Bridges feedback control and consensus."
    again = consolidate_mod.save_insight(
        app_db,
        graph,
        user_id="u1",
        paper_id="p1",
        explainer_id="exp1",
        text="Bridges feedback control and consensus.",
        save_to_memory=False,
    )
    assert again["node_id"] == result["node_id"]
    assert len(graph.list_nodes(user_id="u1", node_type="insight")) == 1

    saved = consolidate_mod.save_insight(
        app_db,
        graph,
        user_id="u1",
        paper_id="p1",
        explainer_id="exp1",
        analogy_id="analogy:x",
        text="Explicit save goes to global memory.",
        save_to_memory=True,
        title="Saved",
    )
    assert saved["saved_to_memory"] is True
    assert saved["memory_id"]
    row = app_db.execute(
        "SELECT * FROM memories WHERE id = ?", (saved["memory_id"],)
    ).fetchone()
    assert row["content"] == "Explicit save goes to global memory."
    assert row["kind"] == "insight"
    assert row["source"] == "paper_explainer"
    assert row["user_confirmed"] == 1
    assert row["confidence"] == pytest.approx(0.9)
    assert row["scope"] == "global"
    assert row["user_id"] == "u1"
    assert "p1" in (row["source_ref"] or "")
    assert "exp1" in (row["source_ref"] or "")
    assert app_db.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == memories_before + 1

    with pytest.raises(ValueError):
        consolidate_mod.save_insight(
            None,
            graph,
            user_id="u1",
            paper_id="p1",
            text="needs app db",
            save_to_memory=True,
        )
    graph.close()
    app_db.close()


def test_detect_contradictions_scope_check_bitemporal_and_supersedes(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    p1 = _make_ir(
        "p1",
        "Small-model feedback",
        domain_tags=["control_theory"],
        claim_text="Feedback reduces oscillation in small models.",
        claim_scope=["small models"],
    )
    p2 = _make_ir(
        "p2",
        "Large-model feedback",
        domain_tags=["control_theory"],
        claim_text="Feedback increases oscillation in large models.",
        claim_scope=["large models"],
        extra_claims=[
            {
                "id": "ru_2",
                "type": "claim",
                "text": "Feedback reduces oscillation in small models.",
                "quote": "Feedback reduces oscillation in small models.",
                "scope_conditions": ["small models"],
            }
        ],
    )
    graph.ingest_ir(p1, user_id="u1")
    graph.ingest_ir(p2, user_id="u1")
    p1_claim = graph.list_nodes(user_id="u1", paper_id="p1", node_type="claim")[0]["node_id"]
    p2_claims = graph.list_nodes(user_id="u1", paper_id="p2", node_type="claim")
    p2_disjoint = [n["node_id"] for n in p2_claims if "large models" in (n["json_payload"].get("scope_conditions") or [])][0]
    p2_compatible = [n["node_id"] for n in p2_claims if "small models" in (n["json_payload"].get("scope_conditions") or [])][0]

    # No LLM -> deterministic no-op.
    assert consolidate_mod.detect_contradictions(
        graph, p1, None, user_id="u1", paper_id="p1"
    ) == []

    llm1 = SyncFakeLLM(
        {
            "contradictions": [
                {
                    "source_claim_id": p1_claim,
                    "target_claim_id": p2_compatible,
                    "relation": "SUPERSEDES",
                    "reason": "Newer result with same scope",
                    "scope_compatible": True,
                    "confidence": 0.9,
                },
                {
                    "source_claim_id": p1_claim,
                    "target_claim_id": p2_disjoint,
                    "relation": "CONTRADICTS",
                    "reason": "Regime difference must not be labeled a contradiction",
                    "scope_compatible": True,
                    "confidence": 0.9,
                },
            ]
        }
    )
    results = consolidate_mod.detect_contradictions(
        graph, p1, llm1, user_id="u1", paper_id="p1"
    )
    assert len(results) == 1
    edge = results[0]
    assert edge["rel_type"] == "SUPERSEDES"
    assert edge["src_id"] == p1_claim and edge["dst_id"] == p2_compatible
    assert edge["valid_at"]
    assert edge["scope_compatible"] is True
    active = graph.active_edges(user_id="u1", rel_type="SUPERSEDES")
    assert len(active) == 1
    assert active[0]["valid_at"] and active[0]["expired_at"] is None
    assert graph.get_node(p1_claim) is not None and graph.get_node(p2_compatible) is not None
    # No edge was created for the disjoint-scope pair.
    assert graph.active_edges(user_id="u1", rel_type="CONTRADICTS") == []

    # A newer paper supersedes the same prior claim: expire the prior edge, keep nodes.
    p3 = _make_ir(
        "p3",
        "Newer small-model result",
        domain_tags=["control_theory"],
        claim_text="Feedback eliminates oscillation in small models.",
        claim_scope=["small models"],
    )
    graph.ingest_ir(p3, user_id="u1")
    p3_claim = graph.list_nodes(user_id="u1", paper_id="p3", node_type="claim")[0]["node_id"]
    llm2 = SyncFakeLLM(
        {
            "contradictions": [
                {
                    "source_claim_id": p3_claim,
                    "target_claim_id": p2_compatible,
                    "relation": "SUPERSEDES",
                    "reason": "Even newer result",
                    "scope_compatible": True,
                    "confidence": 0.8,
                }
            ]
        }
    )
    results2 = consolidate_mod.detect_contradictions(
        graph, p3, llm2, user_id="u1", paper_id="p3"
    )
    assert len(results2) == 1
    assert edge["edge_id"] in results2[0]["expired_edge_ids"]
    active2 = graph.active_edges(
        user_id="u1", dst_id=p2_compatible, rel_type="SUPERSEDES"
    )
    assert [e["edge_id"] for e in active2] == [results2[0]["edge_id"]]
    old_row = graph.conn.execute(
        "SELECT expired_at FROM edges WHERE edge_id = ?", (edge["edge_id"],)
    ).fetchone()
    assert old_row["expired_at"]
    assert graph.get_node(p1_claim) is not None and graph.get_node(p2_compatible) is not None
    assert graph.get_node(p2_disjoint) is not None
    graph.close()


@pytest.mark.asyncio
async def test_analogies_preserve_domain_persist_source_node_and_context_rules(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    p1 = _make_ir("p1", "Feedback Networks")
    p2 = _make_ir(
        "p2",
        "Hydraulic Equilibrium",
        domain_tags=["fluid_dynamics"],
        mechanism_summary="An error-driven feedback loop corrects deviations to stabilize a system.",
    )
    graph.ingest_ir(p1, user_id="u1")
    graph.ingest_ir(p2, user_id="u1")

    off_anchor = _valid_llm_card()
    off_anchor["analogy_id"] = "an-fluid-1"
    off_anchor["source_domain"] = "fluid_dynamics"
    cards = await _generate_analogies(
        p1, AsyncFakeLLM({"analogies": [off_anchor]}), graph, max_analogies=2
    )
    llm_card = next(c for c in cards if c["source"] == "llm")
    assert llm_card["source_domain"] == "fluid_dynamics"
    assert llm_card["matched_anchor"] is False
    assert any(c["source_domain"] == "thermodynamics" for c in cards)
    persisted = graph.get_node(llm_card["analogy_id"])
    assert persisted["json_payload"]["source_node_id"]

    # Ambiguous single-word domain keyword alone must not trigger a domain.
    app_db = connect_db(":memory:")
    run_migrations(app_db)
    app_db.execute("INSERT INTO users(id, name) VALUES ('u1', 'Alex')")
    app_db.execute(
        "INSERT INTO memories(id, user_id, content, kind, source, status, deleted, "
        "created_at, updated_at) VALUES ('m1', 'u1', "
        "'I cleaned the filter and got feedback today', 'fact', 'user', 'active', 0, "
        "datetime('now'), datetime('now'))"
    )
    app_db.commit()
    ctx = context_mod.collect_personal_context(app_db, None, "u1")
    curated_domains = {d["domain"] for d in ctx["anchor_domains"] if d["source"] == "memories"}
    assert "signal_processing" not in curated_domains
    assert "control_theory" not in curated_domains
    assert context_mod.canonicalize_domain("statistics") == "mathematics"
    app_db.close()
    graph.close()


@pytest.mark.asyncio
async def test_consolidation_failure_retries_and_contradictions_async(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    p1 = _make_ir("p1", "Claim A", domain_tags=["control_theory"], claim_scope=["linear"])
    p2 = _make_ir("p2", "Claim B", domain_tags=["control_theory"], claim_scope=["linear"])
    graph.ingest_ir(p1, user_id="u1")
    graph.ingest_ir(p2, user_id="u1")

    # Event processing failure must not mark_event_processed on first attempt.
    eid = graph.record_event(
        paper_id="p1",
        user_id="u1",
        event_type="ANALOGY_FEEDBACK",
        payload={"analogy_id": "a1", "verdict": "clicked"},
    )
    orig = analogies_mod.record_analogy_feedback
    def fail_feedback(*args, **kwargs):
        raise RuntimeError("transient db error")
    analogies_mod.record_analogy_feedback = fail_feedback
    try:
        counts = consolidate_mod.process_pending_telemetry(graph, user_id="u1")
    finally:
        analogies_mod.record_analogy_feedback = orig
    assert counts["failed"] == 1
    assert counts["processed"] == 0
    pending = graph.pending_events(user_id="u1")
    assert len(pending) == 1 and pending[0]["event_id"] == eid
    assert pending[0]["attempts"] == 1
    assert "transient db error" in (pending[0]["last_error"] or "")

    # Sync detect_contradictions refuses async LLM inside a running loop.
    p1_claim = graph.list_nodes(user_id="u1", paper_id="p1", node_type="claim")[0]["node_id"]
    p2_claim = graph.list_nodes(user_id="u1", paper_id="p2", node_type="claim")[0]["node_id"]
    async_llm = AsyncFakeLLM(
        {
            "contradictions": [
                {
                    "source_claim_id": p1_claim,
                    "target_claim_id": p2_claim,
                    "relation": "CONTRADICTS",
                    "reason": "Direct conflict",
                    "scope_compatible": True,
                    "confidence": 0.8,
                }
            ]
        }
    )
    with pytest.raises(RuntimeError, match="detect_contradictions_async"):
        consolidate_mod.detect_contradictions(
            graph, p1, async_llm, user_id="u1", paper_id="p1"
        )
    res = await consolidate_mod.detect_contradictions_async(
        graph, p1, async_llm, user_id="u1", paper_id="p1"
    )
    assert len(res) == 1 and res[0]["rel_type"] == "CONTRADICTS"
    graph.close()
