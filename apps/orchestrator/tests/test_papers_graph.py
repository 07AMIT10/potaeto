"""Tests for papers.db sidecar graph, dual vectors, ingestion and mastery."""

from __future__ import annotations

import copy
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.modules.papers import graph as graph_mod
from app.modules.papers import mastery as mastery_mod
from app.modules.papers.graph import PapersGraph, connect_papers_db
from app.modules.papers.ir import empty_ir, normalize_ir


def _sample_ir(paper_id: str = "p1", title: str = "Feedback Control of Networks") -> dict:
    ir = empty_ir(paper_id, "u1")
    ir["metadata"]["title"] = title
    ir["metadata"]["authors"] = ["Alex Example"]
    ir["metadata"]["abstract"] = "We study error-driven feedback loops that stabilize a network."
    ir["blocks"] = [
        {
            "id": "b1",
            "type": "paragraph",
            "text": "A feedback controller compares measured output to a target and corrects error.",
            "page": 1,
        },
        {
            "id": "b2",
            "type": "paragraph",
            "text": "Proportional correction reduces oscillation across network nodes.",
            "page": 1,
        },
    ]
    ir["sections"] = [
        {"id": "sec_1", "title": "Introduction", "level": 1, "page": 1, "blocks": ["b1", "b2"]}
    ]
    ir["figures"] = [
        {
            "id": "fig_1",
            "label": "Figure 1",
            "caption": "Closed-loop response converges after perturbation.",
            "page": 2,
            "crop_relpath": "crops/fig_1.png",
            "analysis": {"trend_summary": "Oscillation decays over time.", "confidence": 0.8},
        }
    ]
    ir["tables"] = [
        {
            "id": "tbl_1",
            "label": "Table 1",
            "caption": "Gain vs settling time.",
            "page": 2,
            "html": "<table><tr><td>2</td><td>1.4</td></tr></table>",
        }
    ]
    ir["equations"] = [
        {
            "id": "eq_1",
            "label": "(1)",
            "raw_latex": r"u(t) = k_p e(t)",
            "context": "Proportional feedback law.",
            "terms": ["u", "k_p", "e"],
        }
    ]
    ir["rhetorical_units"] = [
        {
            "id": "ru_1",
            "type": "claim",
            "text": "Proportional feedback reduces oscillation.",
            "quote": "Proportional correction reduces oscillation",
            "scope_conditions": ["linear systems"],
        },
        {
            "id": "ru_2",
            "type": "evidence",
            "text": "Closed-loop response converges after perturbation.",
            "quote": "Closed-loop response converges after perturbation",
            "scope_conditions": ["linear systems"],
            "supports": ["ru_1"],
        },
    ]
    structural = ir["structural"]
    structural["solvent"] = {
        "background": "Networks oscillate under delay.",
        "purpose": "Stabilize networks with feedback.",
        "mechanism": "An error-driven feedback loop corrects deviations.",
        "findings": "Proportional correction reduces oscillation.",
    }
    structural["mechanism_summary"] = (
        "An error-driven feedback loop corrects deviations to stabilize a system."
    )
    structural["mechanism_tags"] = ["feedback_loop", "stability"]
    structural["causal_triples"] = [
        {"cause": "error signal", "effect": "corrective action", "relation": "drives"}
    ]
    structural["state_variables"] = ["error", "control gain", "oscillation"]
    structural["domain_tags"] = ["control_theory", "distributed_systems"]
    structural["failure_modes"] = ["delay causes oscillation"]
    structural["prerequisites"] = [
        {
            "name": "Feedback",
            "description": "Output is compared with a target to drive correction.",
            "difficulty": 2,
            "importance": 4,
            "probe": {
                "question": "What defines feedback?",
                "options": ["Output compared to target drives correction", "Random noise", "Ignoring output", "Feedforward only"],
                "correct_index": 0,
                "explanation": "Feedback uses the error between output and target.",
                "counterfactual": "If feedback is removed, what breaks?",
            },
        },
        {
            "name": "Stability",
            "description": "A system converges to a target instead of oscillating forever.",
            "difficulty": 4,
            "importance": 5,
            "depends_on": ["Feedback"],
            "probe": {
                "question": "What is stability?",
                "options": ["Converging to target", "Oscillating forever", "Exploding", "No output"],
                "correct_index": 0,
                "explanation": "Stability means convergence to the target.",
                "counterfactual": "If damping goes to zero, what breaks?",
            },
        },
    ]
    return normalize_ir(ir)


def test_schema_creation_and_vec_extension_guard(tmp_path, monkeypatch):
    path = tmp_path / "papers.db"
    conn = connect_papers_db(path)
    graph = PapersGraph(conn)
    names = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
    }
    for expected in (
        "nodes",
        "edges",
        "nodes_fts",
        "paper_vectors",
        "concept_mastery",
        "paper_calibrations",
        "paper_explainers",
        "telemetry_events",
        "analogy_feedback",
    ):
        assert expected in names
    assert graph.vec_enabled is True
    assert "vec_surface" in names and "vec_structural" in names
    conn.close()

    # Simulate an environment where sqlite-vec cannot load: schema + fallback work.
    monkeypatch.setattr(graph_mod, "load_vec_extension", lambda c: False)
    fallback_path = tmp_path / "papers_novec.db"
    conn2 = connect_papers_db(fallback_path)
    graph2 = PapersGraph(conn2)
    assert graph2.vec_enabled is False
    graph2.upsert_node(
        "chunk:x:1",
        user_id="u1",
        paper_id="x",
        node_type="chunk",
        layer="raw",
        title="Fallback chunk",
        content="vector fallback text about entropy and feedback",
        visibility="public_paper",
    )
    graph2.index_vectors("chunk:x:1", "vector fallback text about entropy and feedback")
    assert graph2.search("entropy feedback", user_id="u1")[0]["node_id"] == "chunk:x:1"
    assert graph2.structural_search("entropy feedback", user_id="u1")[0]["node_id"] == "chunk:x:1"
    assert conn2.execute("SELECT COUNT(*) FROM paper_vectors").fetchone()[0] == 2
    conn2.close()


def test_nodes_search_edges_ppr_and_user_scoping(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    graph.upsert_node(
        "paper:a",
        user_id="u1",
        paper_id="a",
        node_type="paper",
        layer="raw",
        title="Attention Is All You Need",
        content="Transformer attention mechanism over sequences",
        visibility="public_paper",
    )
    graph.upsert_node(
        "chunk:a:1",
        user_id="u1",
        paper_id="a",
        node_type="chunk",
        layer="raw",
        title="Method",
        content="Scaled dot-product attention computes softmax scores.",
        visibility="public_paper",
    )
    graph.upsert_node(
        "chunk:a:2",
        user_id="u1",
        paper_id="a",
        node_type="chunk",
        layer="raw",
        title="Results",
        content="The model reaches state of the art translation scores.",
        visibility="public_paper",
    )
    graph.upsert_node(
        "paper:b",
        user_id="u2",
        paper_id="b",
        node_type="paper",
        layer="raw",
        title="Private other user",
        content="Scaled dot-product attention belongs to another user",
        visibility="public_paper",
    )
    for nid, text in (
        ("paper:a", "Transformer attention mechanism over sequences"),
        ("chunk:a:1", "Scaled dot-product attention computes softmax scores."),
        ("chunk:a:2", "The model reaches state of the art translation scores."),
    ):
        graph.index_vectors(nid, text, text)

    results = graph.search("scaled dot product attention", user_id="u1", limit=5)
    ids = [r["node_id"] for r in results]
    assert "chunk:a:1" in ids
    assert "paper:b" not in ids
    assert all(r["user_id"] == "u1" for r in results)
    # FTS punctuation/failure resilience
    assert isinstance(graph.search("softmax!!! (scores) ???", user_id="u1"), list)
    assert graph.search("   ", user_id="u1") == []

    structural = graph.structural_search("softmax attention scores", user_id="u1")
    assert structural and structural[0]["node_id"] == "chunk:a:1"
    assert graph.structural_search("softmax attention scores", user_id="u2") == []

    graph.add_edge("paper:a", "chunk:a:1", "HAS_CHUNK", user_id="u1", weight=2.0)
    graph.add_edge("chunk:a:1", "chunk:a:2", "SUPPORTS", user_id="u1")
    graph.add_edge("paper:b", "chunk:a:2", "CROSS_USER", user_id="u2")
    assert len(graph.active_edges(user_id="u1")) == 2
    assert len(graph.active_edges(user_id="u1", rel_type="SUPPORTS")) == 1
    ppr = graph.ppr(["paper:a"], user_id="u1", top_k=5)
    assert {row["node_id"] for row in ppr} == {"paper:a", "chunk:a:1", "chunk:a:2"}
    assert all(0.0 < row["score"] <= 1.0 for row in ppr)
    assert sum(row["score"] for row in ppr) == pytest.approx(1.0, abs=1e-4)
    assert graph.ppr(["paper:a"], user_id="u2") == []
    assert graph.ppr(["paper:b"], user_id="u2")[0]["node_id"] == "paper:b"
    assert graph.ppr(["missing"], user_id="u1") == []

    edge = graph.active_edges(user_id="u1", rel_type="SUPPORTS")[0]
    assert graph.expire_edge(edge["edge_id"]) is True
    assert graph.expire_edge(edge["edge_id"]) is False
    assert graph.active_edges(user_id="u1", rel_type="SUPPORTS") == []
    graph.close()


def test_ingest_ir_idempotent_visibility_and_edges(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _sample_ir("p1")
    summary = graph.ingest_ir(ir, user_id="u1")
    assert summary["paper_id"] == "p1"
    assert summary["nodes_created"] >= 8
    assert summary["chunks"] == 2

    paper_node = graph.get_node("paper:p1")
    assert paper_node["visibility"] == "public_paper"
    assert paper_node["layer"] == "raw"
    assert paper_node["user_id"] == "u1"

    nodes = graph.list_nodes(user_id="u1", limit=1000)
    types = {n["node_type"] for n in nodes}
    assert {"paper", "section", "chunk", "figure", "table", "equation", "claim", "evidence", "concept", "schema"} <= types
    assert all(n["visibility"] == "public_paper" for n in nodes)
    assert all(n["layer"] in ("raw", "rhetorical", "abstracted") for n in nodes)

    concept = graph.get_node("concept:feedback")
    assert concept["paper_id"] is None
    assert concept["visibility"] == "public_paper"
    assert "p1" in concept["json_payload"]["paper_ids"]

    rels = {(e["rel_type"], e["src_id"], e["dst_id"]) for e in graph.active_edges(user_id="u1")}
    assert ("PREREQUISITE_OF", "concept:feedback", "concept:stability") in rels
    assert ("MENTIONS", "paper:p1", "concept:feedback") in rels
    support = [r for r in rels if r[0] == "SUPPORTS"]
    assert support and support[0][1].startswith("evidence:p1:")
    assert any(r[0] == "INSTANTIATES_SCHEMA" and r[1] == "paper:p1" for r in rels)

    # Both vector spaces are populated for the paper node.
    spaces = {
        row[0]
        for row in graph.conn.execute(
            "SELECT space FROM paper_vectors WHERE node_id = 'paper:p1'"
        )
    }
    assert spaces == {"surface", "structural"}
    if graph.vec_enabled:
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM vec_surface WHERE node_id = 'paper:p1'"
        ).fetchone()[0] == 1
        assert graph.conn.execute(
            "SELECT COUNT(*) FROM vec_structural WHERE node_id = 'paper:p1'"
        ).fetchone()[0] == 1

    # Personal layer is preserved across re-ingest.
    graph.upsert_node(
        "insight:keep",
        user_id="u1",
        paper_id="p1",
        node_type="insight",
        layer="personal",
        title="My note",
        content="Keep this across re-ingest",
        visibility="private_user",
    )
    node_count_before = len(graph.list_nodes(user_id="u1", limit=1000))
    graph.ingest_ir(ir, user_id="u1")
    assert graph.get_node("insight:keep") is not None
    assert graph.get_node("insight:keep")["layer"] == "personal"
    assert len(graph.list_nodes(user_id="u1", limit=1000)) == node_count_before
    # Schema id is deterministic and reused.
    assert graph.get_node("schema:feedback-loop") is not None
    assert "schema:feedback-loop" in summary["schemas"]
    # Other user sees nothing.
    assert graph.list_nodes(user_id="other") == []
    graph.close()


def test_analogy_candidates_cross_domain_gate(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir1 = _sample_ir("p1", "Feedback Networks")
    ir2 = _sample_ir("p2", "Thermodynamic Equilibration")
    ir2["metadata"]["title"] = "Thermodynamic Equilibration"
    ir2["structural"]["domain_tags"] = ["thermodynamics"]
    ir2["structural"]["mechanism_summary"] = (
        "An error-driven feedback loop corrects deviations to stabilize a physical system."
    )
    ir2["structural"]["mechanism_tags"] = ["feedback_loop", "stability"]
    ir2["structural"]["prerequisites"] = [
        {"name": "Equilibrium", "description": "Balance of driving forces", "difficulty": 3, "importance": 3}
    ]
    graph.ingest_ir(ir1, user_id="u1")
    graph.ingest_ir(ir2, user_id="u1")

    candidates = graph.analogy_candidates(
        user_id="u1", paper_id="p1", anchor_domains=["thermodynamics"], limit=5
    )
    assert candidates
    assert all(c["paper_id"] != "p1" for c in candidates)
    top = candidates[0]
    for key in ("node_id", "paper_id", "score", "structural_sim", "surface_sim", "title", "summary", "domain_tags"):
        assert key in top
    assert top["structural_sim"] > 0.3
    # Candidate from matching anchor domain should beat a non-matching anchor.
    other = graph.analogy_candidates(
        user_id="u1", paper_id="p1", anchor_domains=["chemistry"], limit=5
    )
    assert other[0]["score"] <= top["score"]
    # Other user sees none.
    assert graph.analogy_candidates(user_id="u2", paper_id="p1", anchor_domains=["thermodynamics"]) == []
    graph.close()


def test_mastery_fsrs_decay_and_graph_evidence(tmp_path):
    assert mastery_mod.retrievability(10.0, 0.0) == pytest.approx(1.0)
    assert mastery_mod.retrievability(10.0, 10.0) == pytest.approx(0.9, abs=1e-6)
    assert mastery_mod.retrievability(10.0, 40.0) < 0.9
    assert mastery_mod.retrievability(0.0, 5.0) == 0.0

    easy = mastery_mod.update_fsrs(2.0, 5.0, "easy")
    good = mastery_mod.update_fsrs(2.0, 5.0, "good")
    again = mastery_mod.update_fsrs(2.0, 5.0, "again")
    assert easy.stability > good.stability > again.stability
    assert again.difficulty > 5.0
    assert easy.difficulty < 5.0

    now = datetime.now(UTC)
    now_iso = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    old_iso = (now - timedelta(days=365)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    fresh = {
        "stage": "working",
        "fsrs_stability": 10.0,
        "last_evidence_at": now_iso,
        "updated_at": now_iso,
    }
    assert mastery_mod.is_mastered(fresh, now=now) is True
    assert mastery_mod.is_mastered({**fresh, "stage": "intuition"}, now=now) is False
    assert mastery_mod.is_mastered({**fresh, "last_evidence_at": old_iso}, now=now) is False
    assert mastery_mod.is_mastered({**fresh, "fsrs_stability": 0.0}, now=now) is False
    assert mastery_mod.is_mastered(None, now=now) is False

    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    rec = mastery_mod.update_mastery(
        graph, "u1", "concept:feedback", correct=True, confidence="certain", now=now_iso
    )
    # A single MC probe must not jump unknown -> working.
    assert rec["stage"] == "intuition"
    assert rec["fsrs_stability"] > 0
    assert rec["last_evidence_at"] == now_iso
    assert mastery_mod.is_mastered(rec, now=now_iso) is False
    assert graph.get_mastery_record("u1", "concept:feedback")["stage"] == "intuition"

    rec2 = mastery_mod.update_mastery(
        graph, "u1", "concept:feedback", correct=True, confidence="somewhat_sure", now=now_iso
    )
    assert rec2["stage"] == "working"
    assert mastery_mod.is_mastered(rec2, now=now_iso) is True
    rec3 = mastery_mod.update_mastery(
        graph, "u1", "concept:feedback", correct=False, confidence="certain", now=now_iso
    )
    assert rec3["stage"] == "unknown"
    assert mastery_mod.is_mastered(rec3, now=now_iso) is False
    assert rec3["fsrs_difficulty"] > rec2["fsrs_difficulty"]

    # Concept difficulty affects Elo gain.
    easy_elo = mastery_mod.update_mastery(
        graph, "u1", "concept:diff-easy", correct=True, confidence="certain",
        concept_difficulty=1, now=now_iso,
    )["elo_rating"]
    hard_elo = mastery_mod.update_mastery(
        graph, "u1", "concept:diff-hard", correct=True, confidence="certain",
        concept_difficulty=5, now=now_iso,
    )["elo_rating"]
    assert hard_elo > easy_elo

    # Unknown concept never crashes; misconception node + lazily created concept stub are private.
    misc = mastery_mod.record_misconception(
        graph,
        user_id="u1",
        paper_id="p1",
        concept_id="concept:unknown",
        text="Thought feedback was feedforward only",
        correction="Feedback compares output to target",
        now=now_iso,
    )
    node = graph.get_node(misc["node_id"])
    assert node["layer"] == "personal"
    assert node["visibility"] == "private_user"
    assert node["node_type"] == "misconception"
    stub_concept = graph.get_node("concept:unknown")
    assert stub_concept is not None
    assert stub_concept["visibility"] == "private_user"
    assert stub_concept["layer"] == "personal"
    edges = graph.active_edges(user_id="u1", dst_id="concept:unknown", rel_type="MISCONCEPTION_OF")
    assert len(edges) == 1

    unknown = mastery_mod.update_mastery(
        graph, "u1", "concept:never-seen", correct=False, confidence="guess", now=now_iso
    )
    assert unknown["stage"] == "unknown"
    summary = graph.mastery_summary("u1")
    assert summary["total"] >= 2
    assert summary["by_stage"]["working"] >= 0
    assert isinstance(graph.get_mastery("u1", "concept:feedback"), dict)
    assert graph.get_mastery_record("u1", "concept:unknown") is None
    assert isinstance(graph.get_mastery("u1"), list)
    graph.close()


def STAGE_INDEX(stage: str) -> int:
    from app.modules.papers.settings import STAGE_ORDER

    return STAGE_ORDER.get(stage, 0)


def test_calibration_explainer_telemetry_promotion_feedback_shapes(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _sample_ir("p1")
    graph.ingest_ir(ir, user_id="u1")
    cal_state = {"current_step": None, "history": []}
    cal = graph.save_calibration(
        "cal1",
        paper_id="p1",
        user_id="u1",
        status="completed",
        state=cal_state,
        vector={"goal": "overview"},
    )
    assert cal["calibration_id"] == "cal1"
    assert cal["state"] == cal_state and cal["vector"] == {"goal": "overview"}
    assert graph.get_calibration("cal1")["status"] == "completed"
    assert [c["calibration_id"] for c in graph.list_calibrations("u1", "p1")] == ["cal1"]
    assert graph.list_calibrations("u2") == []
    graph.save_calibration("cal1", paper_id="p1", user_id="u1", status="in_progress", state={"a": 1})
    assert graph.get_calibration("cal1")["vector"] == {"goal": "overview"}

    exp = graph.save_explainer(
        "exp1",
        paper_id="p1",
        user_id="u1",
        calibration_id="cal1",
        calibration={"goal": "overview"},
        html_relpath="p1/explainers/exp1.html",
        public_html_relpath="p1/explainers/exp1.public.html",
        qa_report={"ok": True, "checks": {}},
    )
    for key in (
        "explainer_id",
        "paper_id",
        "user_id",
        "calibration_id",
        "calibration",
        "html_relpath",
        "public_html_relpath",
        "qa_report",
        "created_at",
        "updated_at",
    ):
        assert key in exp
    assert exp["calibration"] == {"goal": "overview"}
    assert exp["qa_report"]["ok"] is True
    assert graph.get_explainer("exp1")["html_relpath"].endswith("exp1.html")
    assert [e["explainer_id"] for e in graph.list_explainers("u1", "p1")] == ["exp1"]
    assert graph.list_explainers("u2", "p1") == []

    ev1 = graph.record_event(
        paper_id="p1", user_id="u1", event_type="QUIZ_ANSWER", payload={"correct": True}
    )
    ev2 = graph.record_event(
        paper_id="p1", user_id="u1", event_type="SAVE_INSIGHT", payload={"text": "note"}, explainer_id="exp1"
    )
    pending = graph.pending_events()
    assert {e["event_id"] for e in pending} == {ev1, ev2}
    assert pending[0]["payload"] == {"correct": True}
    assert graph.mark_event_processed(ev1) is True
    assert [e["event_id"] for e in graph.pending_events()] == [ev2]
    assert graph.mark_event_processed(ev1) is False

    schema_id = graph.promote_schema(
        "Feedback Loop", user_id="u1", description="Abstract loop", source_node_ids=["paper:p1"]
    )
    assert schema_id == "schema:feedback-loop"
    node = graph.get_node(schema_id)
    assert node["visibility"] == "public_paper"
    assert node["layer"] == "abstracted"
    assert node["paper_id"] is None
    again = graph.promote_schema(
        "Feedback Loop", user_id="u1", description="Updated", source_node_ids=["paper:p1"]
    )
    assert again == schema_id
    assert len(graph.active_edges(user_id="u1", dst_id=schema_id, rel_type="INSTANTIATES_SCHEMA")) == 1

    clicked = graph.record_analogy_feedback(
        user_id="u1",
        paper_id="p1",
        explainer_id="exp1",
        analogy_id="analogy:a1",
        verdict="clicked",
        schema_label="Amortized Bottleneck",
        schema_summary="Shared bottleneck invariant",
        source_domain="control_theory",
    )
    assert clicked["promoted"] is True
    assert clicked["schema_node_id"] == "schema:amortized-bottleneck"
    assert clicked["verdict"] == "clicked"
    assert graph.get_node(clicked["schema_node_id"])["visibility"] == "public_paper"
    assert graph.get_node("analogy:a1")["layer"] == "personal"
    assert graph.active_edges(user_id="u1", rel_type="EXPLAINS_CLICKED")
    flopped = graph.record_analogy_feedback(
        user_id="u1",
        paper_id="p1",
        analogy_id="analogy:a2",
        verdict="flopped",
        source_domain="control_theory",
    )
    assert flopped["promoted"] is False
    assert flopped["verdict"] == "flopped"
    assert graph.active_edges(user_id="u1", rel_type="EXPLAINS_FLOPPED")
    graph.close()


def test_grounded_supports_causal_edges_per_node_vectors_and_rollback(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _sample_ir("p1")
    ir["rhetorical_units"].append(
        {
            "id": "ru_3",
            "type": "evidence",
            "text": "Unrelated latency appendix measurement.",
            "quote": "Unrelated latency appendix measurement",
        }
    )
    graph.ingest_ir(ir, user_id="u1")

    paper_node = graph.get_node("paper:p1")
    assert paper_node["json_payload"]["causal_triples"]
    assert paper_node["json_payload"]["state_variables"] == ["error", "control gain", "oscillation"]
    assert paper_node["json_payload"]["failure_modes"] == ["delay causes oscillation"]
    causes = graph.active_edges(user_id="u1", rel_type="CAUSES")
    assert causes and causes[0]["src_id"].startswith("var:p1:") and causes[0]["dst_id"].startswith("var:p1:")

    support_edges = graph.active_edges(user_id="u1", rel_type="SUPPORTS")
    assert {e["src_id"] for e in support_edges} == {"evidence:p1:ru-2"}

    # Structural vectors are per-node rather than identical paper-level copies.
    c1 = graph._vector_blob("chunk:p1:0001", "structural")
    c2 = graph._vector_blob("chunk:p1:0002", "structural")
    pvec = graph._vector_blob("paper:p1", "structural")
    assert c1 and c2 and pvec
    assert c1 != c2
    assert c1 != pvec

    # Transactional ingest rolls back cleanly if an error occurs mid-ingest.
    original_promote = graph.promote_schema
    def boom(*args, **kwargs):
        raise RuntimeError("boom")
    graph.promote_schema = boom
    with pytest.raises(RuntimeError, match="boom"):
        graph.ingest_ir(_sample_ir("p1", "Changed Title"), user_id="u1")
    graph.promote_schema = original_promote
    assert graph.get_node("paper:p1")["title"] == "Feedback Control of Networks"
    graph.close()


def test_fts_math_tokens_order_by_flop_guard_feedback_ranking_and_delete(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir1 = _sample_ir("p1", "Alpha Equations")
    ir1["equations"][0]["raw_latex"] = r"u(t) = k_p \alpha_t e(t)"
    ir1["equations"][0]["context"] = "Feedback law with k_p and α_t scaling."
    ir2 = _sample_ir("p2", "Thermodynamic Loop")
    ir2["structural"]["domain_tags"] = ["thermodynamics"]
    ir3 = _sample_ir("p3", "Acoustic Loop")
    ir3["structural"]["domain_tags"] = ["acoustics"]
    graph.ingest_ir(ir1, user_id="u1")
    graph.ingest_ir(ir2, user_id="u1")
    graph.ingest_ir(ir3, user_id="u1")

    fts_q = graph._fts_query("k_p α_t")
    assert "k_p" in fts_q and "α_t" in fts_q
    hits = graph.search("k_p α_t", user_id="u1", paper_id="p1")
    assert hits and any(h["node_type"] == "equation" for h in hits)

    asc = [n["node_id"] for n in graph.list_nodes(user_id="u1", node_type="paper", order_by="ASC")]
    desc = [n["node_id"] for n in graph.list_nodes(user_id="u1", node_type="paper", order_by="DESC")]
    assert desc == list(reversed(asc))

    # Flopped verdict on a paper with no paper node must NOT promote a public schema.
    schemas_before = {
        n["node_id"] for n in graph.list_nodes(user_id="u1", node_type="schema")
    }
    flopped = graph.record_analogy_feedback(
        user_id="u1",
        paper_id="nonexistent_paper",
        analogy_id="analogy:bad-flop",
        verdict="flopped",
        schema_label="Never Promote Flop",
        source_domain="acoustics",
    )
    assert flopped["promoted"] is False
    schemas_after = {
        n["node_id"] for n in graph.list_nodes(user_id="u1", node_type="schema")
    }
    assert schemas_after == schemas_before
    assert graph.get_node("schema:never-promote-flop") is None

    # Clicked/flopped feedback shifts analogy candidate ranking.
    graph.record_analogy_feedback(
        user_id="u1",
        paper_id="p1",
        analogy_id="analogy:good-p2",
        verdict="clicked",
        schema_label="Feedback Loop",
        source_domain="thermodynamics",
        source_node_id="paper:p2",
    )
    graph.record_analogy_feedback(
        user_id="u1",
        paper_id="p1",
        analogy_id="analogy:bad-p3",
        verdict="flopped",
        source_domain="acoustics",
        source_node_id="paper:p3",
    )
    cands = graph.analogy_candidates(user_id="u1", paper_id="p1", limit=10)
    by_id = {c["node_id"]: c for c in cands}
    assert by_id["paper:p2"]["score"] > by_id["paper:p3"]["score"]

    # pending_events SQL filter and record_event_failure retry/dead-letter.
    e_u1 = graph.record_event(paper_id="p1", user_id="u1", event_type="CONFUSION_SIGNAL", payload={})
    e_u2 = graph.record_event(paper_id="p1", user_id="u2", event_type="CONFUSION_SIGNAL", payload={})
    assert [e["event_id"] for e in graph.pending_events(user_id="u1")] == [e_u1]
    assert [e["event_id"] for e in graph.pending_events(user_id="u2")] == [e_u2]
    f1 = graph.record_event_failure(e_u1, "boom 1", max_attempts=2)
    assert f1["attempts"] == 1 and f1["dead_lettered"] is False
    assert [e["event_id"] for e in graph.pending_events(user_id="u1")] == [e_u1]
    f2 = graph.record_event_failure(e_u1, "boom 2", max_attempts=2)
    assert f2["attempts"] == 2 and f2["dead_lettered"] is True
    assert graph.pending_events(user_id="u1") == []

    # delete_paper_data removes all layers and prunes concept paper_ids.
    graph.upsert_node(
        "insight:del",
        user_id="u1",
        paper_id="p1",
        node_type="insight",
        layer="personal",
        title="Gone",
        content="Should be deleted",
        visibility="private_user",
    )
    deleted = graph.delete_paper_data("p1", "u1")
    assert deleted["nodes"] > 0
    assert graph.get_node("paper:p1") is None
    assert graph.get_node("insight:del") is None
    assert "p1" not in (graph.get_node("concept:feedback")["json_payload"]["paper_ids"])
    graph.close()
