"""Tests for adaptive calibration wizard backend and prerequisite DAG."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.modules.papers import calibration as cal_mod
from app.modules.papers import mastery as mastery_mod
from app.modules.papers.graph import PapersGraph, connect_papers_db
from app.modules.papers.ir import empty_ir, normalize_ir
from app.modules.papers.settings import DEPTH_TIERS, GOALS


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _probe(question: str = "Which is right?", correct: int = 0) -> dict:
    return {
        "question": question,
        "scenario": "A system drifts from its target.",
        "options": [
            "Correct mechanism",
            "Plausible distractor one",
            "Plausible distractor two",
            "Plausible distractor three",
        ],
        "correct_index": correct,
        "explanation": "The correct mechanism matches the causal structure.",
        "counterfactual": "If the key assumption is removed, what breaks?",
    }


def _make_ir(prereqs: list[dict] | None = None, *, paper_id: str = "p1") -> dict:
    ir = empty_ir(paper_id, "u1")
    ir["metadata"]["title"] = "Feedback Control of Networks"
    ir["metadata"]["abstract"] = "Error-driven feedback stabilizes networks."
    ir["structural"]["mechanism_summary"] = (
        "An error-driven feedback loop corrects deviations to stabilize a system."
    )
    ir["structural"]["mechanism_tags"] = ["feedback_loop", "stability"]
    ir["structural"]["domain_tags"] = ["control_theory"]
    ir["structural"]["failure_modes"] = ["delay causes oscillation"]
    ir["structural"]["solvent"] = {
        "background": "Networks oscillate under delay.",
        "purpose": "Stabilize networks with feedback.",
        "mechanism": "Error-driven correction.",
        "findings": "Correction reduces oscillation.",
    }
    ir["structural"]["prerequisites"] = prereqs or []
    ir["blocks"] = [
        {"id": "b1", "type": "paragraph", "text": "Feedback corrects deviations.", "page": 1}
    ]
    return normalize_ir(ir)


def _chain_ir() -> dict:
    return _make_ir(
        [
            {
                "name": "Feedback",
                "description": "Output compared to target drives correction.",
                "difficulty": 3,
                "importance": 3,
                "probe": _probe("What is feedback?"),
            },
            {
                "name": "Stability",
                "description": "Converges to target over time.",
                "difficulty": 5,
                "importance": 5,
                "depends_on": ["Feedback"],
                "probe": _probe("What is stability?"),
            },
        ]
    )


def _seed_mastered(graph: PapersGraph, concept_id: str, user_id: str = "u1") -> None:
    graph.upsert_mastery(
        user_id,
        concept_id,
        stage="working",
        fsrs_stability=30.0,
        fsrs_difficulty=4.0,
        last_evidence_at=_now_iso(),
    )


def _correct_index(graph: PapersGraph, calibration_id: str) -> int:
    cal = graph.get_calibration(calibration_id)
    active = cal["state"]["active_probe"]
    return int(active["probe"]["correct_index"])


def _wrong_index(graph: PapersGraph, calibration_id: str, step: dict) -> int:
    ci = _correct_index(graph, calibration_id)
    return (ci + 1) % len(step["options"])


def _answer_until_done(
    graph: PapersGraph,
    calibration_id: str,
    *,
    user_id: str = "u1",
    probe_answer: dict | None = None,
    counterfactual_answer: dict | None = None,
    max_iterations: int = 12,
) -> tuple[dict, list[dict]]:
    cal = graph.get_calibration(calibration_id)
    step = cal["state"]["current_step"]
    seen: list[dict] = []
    result: dict = {}
    for _ in range(max_iterations):
        seen.append(step)
        kind = step["kind"]
        if kind == "goal":
            ans = {"option_id": "first_principles"}
        elif kind == "anchor_domains":
            ans = {"domains": ["control_theory"]}
        elif kind == "probe":
            ans = probe_answer or {
                "option_index": _correct_index(graph, calibration_id),
                "certainty": "certain",
            }
        elif kind == "counterfactual":
            ans = counterfactual_answer or {
                "option_index": _correct_index(graph, calibration_id),
                "certainty": "certain",
            }
        elif kind == "feynman":
            ans = {"text": "It compares output to target and corrects error."}
        else:
            raise AssertionError(f"unexpected step kind: {kind}")
        result = cal_mod.answer_calibration(
            graph, calibration_id, user_id=user_id, step_id=step["step_id"], answer=ans
        )
        if result.get("done"):
            return result, seen
        step = result["next_step"]
    raise AssertionError("calibration did not finish within iteration cap")


# ---------------------------------------------------------------------------
# Prerequisite DAG
# ---------------------------------------------------------------------------


def test_build_prerequisite_dag_statuses_and_decay():
    ir = _make_ir(
        [
            {"name": "A", "probe": _probe(), "difficulty": 2, "importance": 2},
            {"name": "B", "depends_on": ["A"], "probe": _probe(), "difficulty": 3, "importance": 3},
            {"name": "C", "depends_on": ["B"], "probe": _probe(), "difficulty": 4, "importance": 4},
        ]
    )
    empty = cal_mod.build_prerequisite_dag(ir)
    assert [n["status"] for n in empty] == ["probe", "upcoming", "upcoming"]
    assert [n["concept_id"] for n in empty] == ["concept:a", "concept:b", "concept:c"]
    assert all("difficulty" in n and "importance" in n for n in empty)

    now = _now_iso()
    mastery_a = {
        "concept:a": {
            "concept_id": "concept:a",
            "stage": "working",
            "fsrs_stability": 30.0,
            "last_evidence_at": now,
        }
    }
    dag = cal_mod.build_prerequisite_dag(ir, mastery_a)
    assert [n["status"] for n in dag] == ["mastered", "probe", "upcoming"]

    mastery_ab = {
        **mastery_a,
        "concept:b": {
            "concept_id": "concept:b",
            "stage": "can_apply",
            "fsrs_stability": 20.0,
            "last_evidence_at": now,
        },
    }
    dag2 = cal_mod.build_prerequisite_dag(ir, mastery_ab)
    assert [n["status"] for n in dag2] == ["mastered", "mastered", "probe"]

    old = (datetime.now(UTC) - timedelta(days=200)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    decayed = {
        "concept:a": {
            "concept_id": "concept:a",
            "stage": "working",
            "fsrs_stability": 1.0,
            "last_evidence_at": old,
        }
    }
    dag3 = cal_mod.build_prerequisite_dag(ir, decayed)
    assert dag3[0]["status"] == "probe"
    assert dag3[0]["mastered"] is False


# ---------------------------------------------------------------------------
# Start payload
# ---------------------------------------------------------------------------


def test_start_calibration_payload_and_skips_mastered(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _chain_ir()
    graph.ingest_ir(ir, user_id="u1")
    _seed_mastered(graph, "concept:feedback")
    personal_context = {
        "anchor_domains": [
            {"domain": "control_theory", "label": "Control theory", "weight": 1.0, "source": "memories"}
        ],
        "familiar_concepts": ["Feedback"],
    }
    payload = cal_mod.start_calibration(
        graph,
        ir,
        personal_context,
        user_id="u1",
        paper_id="p1",
        include_journal=True,
    )
    assert payload["calibration_id"]
    assert payload["paper_id"] == "p1"
    assert payload["max_steps"] == 6
    assert 3 <= payload["estimated_total"] <= 6
    assert payload["include_journal"] is True
    assert payload["skipped_concepts"] == ["concept:feedback"]
    assert payload["mastered_summary"]["count"] == 1
    assert payload["mastered_summary"]["concepts"][0]["concept_id"] == "concept:feedback"
    assert payload["anchor_domain_seeds"] == ["control_theory"]
    assert [t["id"] for t in payload["quick_override_tiers"]] == list(DEPTH_TIERS)
    assert payload["dag_summary"] == {"total": 2, "mastered": 1, "probe": 1, "upcoming": 0}
    assert {n["concept_id"]: n["status"] for n in payload["dag"]} == {
        "concept:feedback": "mastered",
        "concept:stability": "probe",
    }

    first = payload["first_step"]
    assert first["kind"] == "goal"
    assert first["index"] == 1 and first["max_steps"] == 6
    assert [o["id"] for o in first["options"]] == list(GOALS)
    assert {o["id"]: o["depth_tier"] for o in first["options"]} == {
        "overview": "eli12",
        "first_principles": "first_principles",
        "reimplement": "practitioner",
        "critique": "critic",
        "cross_pollinate": "first_principles",
    }
    assert all(o["text"] for o in first["options"])

    saved = graph.get_calibration(payload["calibration_id"])
    assert saved["status"] == "in_progress"
    assert saved["state"]["current_step"]["step_id"] == first["step_id"]
    assert saved["vector"] is None
    assert graph.list_calibrations("u1", "p1")[0]["calibration_id"] == payload["calibration_id"]
    assert cal_mod.latest_vector(graph, "u1", "p1") is None
    graph.close()


# ---------------------------------------------------------------------------
# Full adaptive flows
# ---------------------------------------------------------------------------


def test_full_flow_skip_mastered_counterfactual_vector_and_mastery(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _chain_ir()
    graph.ingest_ir(ir, user_id="u1")
    _seed_mastered(graph, "concept:feedback")
    start = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    cid = start["calibration_id"]
    goall_step = start["first_step"]

    # Wrong step id is rejected with a clear message.
    with pytest.raises(ValueError, match="step_id mismatch"):
        cal_mod.answer_calibration(
            graph, cid, user_id="u1", step_id="bogus", answer={"option_id": "overview"}
        )

    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=goall_step["step_id"], answer={"option_id": "first_principles"}
    )
    assert res["done"] is False
    anchor_step = res["next_step"]
    assert anchor_step["kind"] == "anchor_domains"
    assert anchor_step["allow_custom"] is True
    assert "suggested_domains" in anchor_step
    assert res["progress"]["index"] == 2 and res["progress"]["max_steps"] == 6
    assert res["progress"]["estimated_total"] == start["estimated_total"]

    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=anchor_step["step_id"], answer={"domains": ["control_theory", "optimization"]}
    )
    probe_step = res["next_step"]
    assert probe_step["kind"] == "probe"
    assert probe_step["concept_id"] == "concept:stability"  # feedback is auto-skipped
    assert probe_step["concept_name"] == "Stability"
    assert probe_step["certainty"] == ["guess", "somewhat_sure", "certain"]
    assert probe_step["index"] == 3 and probe_step["max_steps"] == 6
    assert [o["id"] for o in probe_step["options"]] == ["opt_0", "opt_1", "opt_2", "opt_3"]
    assert "scenario" in probe_step and probe_step["scenario"]

    res = cal_mod.answer_calibration(
        graph,
        cid,
        user_id="u1",
        step_id=probe_step["step_id"],
        answer={"option_index": _correct_index(graph, cid), "certainty": "certain"},
    )
    cf_step = res["next_step"]
    assert cf_step["kind"] == "counterfactual"
    assert cf_step["counterfactual"] is True
    assert cf_step["concept_id"] == "concept:stability"

    result, tail_seen = _answer_until_done(graph, cid, user_id="u1")
    seen = [goall_step, anchor_step, probe_step] + tail_seen
    assert result["done"] is True
    assert any(s["kind"] == "counterfactual" for s in seen)
    assert all(3 <= s["index"] <= 6 for s in seen if s["kind"] not in ("goal", "anchor_domains"))
    assert len([s for s in seen if s["kind"] == "counterfactual"]) == 1
    assert 3 <= len(seen) <= 6

    vector = result["vector"]
    assert set(vector.keys()) == {
        "goal",
        "depth_tier",
        "anchor_domains",
        "dag_mastery",
        "skip_concepts",
        "ioed_flags",
        "misconceptions",
        "quick_override",
        "calibrated_at",
    }
    assert vector["goal"] == "first_principles"
    assert vector["depth_tier"] == "first_principles"
    assert vector["anchor_domains"] == ["control_theory", "optimization"]
    assert vector["skip_concepts"][0] == "concept:feedback"
    assert "concept:stability" in vector["skip_concepts"]
    assert vector["dag_mastery"]["concept:feedback"] >= 0.85
    assert vector["dag_mastery"]["concept:stability"] == 0.95
    assert vector["ioed_flags"] == []
    assert vector["misconceptions"] == []
    assert vector["quick_override"] is False
    assert vector["calibrated_at"]

    summary = result["summary"]
    assert summary["calibration_id"] == cid
    assert summary["depth_tier"] == "first_principles"
    assert summary["steps_completed"] == len(seen)

    saved = graph.get_calibration(cid)
    assert saved["status"] == "completed"
    assert saved["vector"] == vector
    assert saved["state"]["current_step"] is None
    assert cal_mod.latest_calibration(graph, "u1", "p1")["calibration_id"] == cid
    assert cal_mod.latest_vector(graph, "u1", "p1") == vector

    rec = graph.get_mastery_record("u1", "concept:stability")
    assert rec is not None
    assert rec["stage"] in ("working", "can_derive", "can_apply", "critique")
    assert mastery_mod.is_mastered(rec) is True
    graph.close()


def test_ioed_wrong_certain_branches_to_prerequisites(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _chain_ir()
    start = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    cid = start["calibration_id"]
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=start["first_step"]["step_id"],
        answer={"value": "critique"},
    )
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=res["next_step"]["step_id"],
        answer={"domains": ["control_theory"]},
    )
    first_probe = res["next_step"]
    # Stability has higher difficulty/importance weight, so it is probed first.
    assert first_probe["kind"] == "probe"
    assert first_probe["concept_id"] == "concept:stability"

    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=first_probe["step_id"],
        answer={"option_index": _wrong_index(graph, cid, first_probe), "certainty": "certain"},  # wrong + certain
    )
    second = res["next_step"]
    assert second["kind"] == "probe"
    assert second["concept_id"] == "concept:feedback"  # prerequisite branch

    state = graph.get_calibration(cid)["state"]
    assert state["ioed_flags"] == ["concept:stability"]
    assert state["misconceptions"]
    assert state["dag_mastery"]["concept:stability"] == 0.05
    assert state["dag_mastery"]["concept:stability"] != state["dag_mastery"].get("concept:feedback")
    graph.close()


def test_ioed_single_concept_feynman_and_misconception_persistence(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir(
        [
            {
                "name": "Stability",
                "description": "Converges to target over time.",
                "difficulty": 4,
                "importance": 5,
                "probe": _probe("What is stability?"),
            }
        ]
    )
    graph.ingest_ir(ir, user_id="u1")
    start = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    cid = start["calibration_id"]
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=start["first_step"]["step_id"],
        answer={"option_id": "overview"},
    )
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=res["next_step"]["step_id"],
        answer={"domains": ["control_theory"]},
    )
    probe_step = res["next_step"]
    assert probe_step["concept_id"] == "concept:stability"
    wrong_1 = _wrong_index(graph, cid, probe_step)
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=probe_step["step_id"],
        answer={"option_id": f"opt_{wrong_1}", "certainty": "certain"},
    )
    cf_step = res["next_step"]
    assert cf_step["kind"] == "counterfactual"
    wrong_2 = _wrong_index(graph, cid, cf_step)
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=cf_step["step_id"],
        answer={"selected": f"opt_{wrong_2}", "certainty": "certain"},
    )
    # Core novelty probe appears before the optional Feynman check.
    core_step = res["next_step"]
    assert core_step["kind"] == "probe"
    assert core_step["concept_id"].startswith("concept:core-")
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=core_step["step_id"],
        answer={"option_index": _correct_index(graph, cid), "certainty": "certain"},
    )
    feynman_step = res["next_step"]
    assert feynman_step["kind"] == "feynman"
    assert feynman_step["optional"] is True
    assert feynman_step["concept_id"] == "concept:stability"
    assert "Stability" in feynman_step["title"]
    assert feynman_step["index"] == 6 and feynman_step["max_steps"] == 6
    # Empty Feynman text is rejected.
    with pytest.raises(ValueError, match="feynman"):
        cal_mod.answer_calibration(
            graph, cid, user_id="u1", step_id=feynman_step["step_id"], answer={"text": "   "}
        )
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=feynman_step["step_id"],
        answer={"text": "Stability means the system converges instead of oscillating forever."},
    )
    assert res["done"] is True
    vector = res["vector"]
    assert vector["ioed_flags"] == ["concept:stability"]
    assert vector["misconceptions"]
    assert vector["dag_mastery"]["concept:stability"] == 0.05
    assert vector["goal"] == "overview"
    assert vector["depth_tier"] == "eli12"
    assert vector["feynman_text"] == (
        "Stability means the system converges instead of oscillating forever."
    )

    misc_nodes = graph.list_nodes(user_id="u1", layer="personal", node_type="misconception")
    assert misc_nodes
    assert misc_nodes[0]["visibility"] == "private_user"
    edges = graph.active_edges(user_id="u1", rel_type="MISCONCEPTION_OF")
    assert edges and edges[0]["dst_id"] == "concept:stability"
    rec = graph.get_mastery_record("u1", "concept:stability")
    assert rec is not None
    assert mastery_mod.is_mastered(rec) is False
    graph.close()


def test_no_prerequisites_synthesizes_core_probe_and_answer_shapes(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir([])
    start = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    cid = start["calibration_id"]
    assert start["estimated_total"] == 3
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=start["first_step"]["step_id"],
        answer={"value": "critique"},
    )
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=res["next_step"]["step_id"],
        answer=["mathematics"],
    )
    core_step = res["next_step"]
    assert core_step["kind"] == "probe"
    assert core_step["concept_id"] == "concept:core-p1"
    assert len(core_step["options"]) >= 2
    assert all(set(opt.keys()) == {"id", "text"} for opt in core_step["options"])
    assert core_step["certainty"] == ["guess", "somewhat_sure", "certain"]

    # Invalid option ids are rejected.
    with pytest.raises(ValueError, match="unknown option"):
        cal_mod.answer_calibration(
            graph, cid, user_id="u1", step_id=core_step["step_id"],
            answer={"option_id": "opt_missing", "certainty": "certain"},
        )
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=core_step["step_id"],
        answer={"option_id": f"opt_{_correct_index(graph, cid)}", "certainty": "certain"},
    )
    cf_step = res["next_step"]
    assert cf_step["kind"] == "counterfactual"
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=cf_step["step_id"],
        answer={"selected": f"opt_{_wrong_index(graph, cid, cf_step)}", "certainty": "guess"},
    )
    assert res["done"] is True
    assert res["vector"]["goal"] == "critique"
    assert res["vector"]["depth_tier"] == "critic"
    assert res["vector"]["anchor_domains"] == ["mathematics"]
    state = graph.get_calibration(cid)["state"]
    assert 3 <= len(state["history"]) <= 6

    # Invalid goal answer raises a clear error.
    start2 = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    with pytest.raises(ValueError, match="invalid goal"):
        cal_mod.answer_calibration(
            graph, start2["calibration_id"], user_id="u1",
            step_id=start2["first_step"]["step_id"], answer={"option_id": "dance"},
        )
    graph.close()


def test_quick_override_and_latest_helpers(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _chain_ir()
    graph.ingest_ir(ir, user_id="u1")
    _seed_mastered(graph, "concept:feedback")

    with pytest.raises(ValueError, match="invalid depth_tier"):
        cal_mod.quick_override(
            graph, ir, user_id="u1", paper_id="p1", depth_tier="shallow"
        )
    with pytest.raises(ValueError, match="invalid goal"):
        cal_mod.quick_override(
            graph, ir, user_id="u1", paper_id="p1", depth_tier="practitioner", goal="dance"
        )

    result = cal_mod.quick_override(
        graph,
        ir,
        user_id="u1",
        paper_id="p1",
        depth_tier="practitioner",
        anchor_domains=["control_theory", "optimization", "control_theory"],
    )
    assert result["done"] is True
    vector = result["vector"]
    assert set(vector.keys()) == {
        "goal",
        "depth_tier",
        "anchor_domains",
        "dag_mastery",
        "skip_concepts",
        "ioed_flags",
        "misconceptions",
        "quick_override",
        "calibrated_at",
    }
    assert vector["quick_override"] is True
    assert vector["depth_tier"] == "practitioner"
    assert vector["goal"] == "reimplement"
    assert vector["anchor_domains"] == ["control_theory", "optimization"]
    assert vector["skip_concepts"] == ["concept:feedback"]
    assert 0.99 <= vector["dag_mastery"]["concept:feedback"] <= 1.0
    assert vector["ioed_flags"] == [] and vector["misconceptions"] == []
    assert vector["calibrated_at"]

    saved = cal_mod.latest_calibration(graph, "u1", "p1")
    assert saved["status"] == "completed"
    assert saved["vector"] == vector
    assert cal_mod.latest_vector(graph, "u1", "p1") == vector
    assert cal_mod.latest_calibration(graph, "u1", "missing") is None
    assert cal_mod.latest_vector(graph, "other", "p1") is None

    second = cal_mod.quick_override(
        graph,
        ir,
        user_id="u1",
        paper_id="p1",
        depth_tier="critic",
        goal="cross_pollinate",
        personal_context={
            "anchor_domains": [
                {"domain": "thermodynamics", "label": "Thermodynamics", "weight": 1.0}
            ]
        },
    )
    assert second["vector"]["goal"] == "cross_pollinate"
    assert second["vector"]["depth_tier"] == "critic"
    assert second["vector"]["anchor_domains"] == ["thermodynamics"]
    assert cal_mod.latest_vector(graph, "u1", "p1") == second["vector"]
    graph.close()


def test_deterministic_shuffle_feynman_skip_and_branch_dedup(tmp_path):
    # Deterministic shuffle distributes correct_index (not hardcoded to 0).
    positions = {
        cal_mod._shuffle_probe_options(_probe(), f"p1:concept:c{i}:probe")["correct_index"]
        for i in range(20)
    }
    assert positions != {0}
    first_shuffle = cal_mod._shuffle_probe_options(_probe(), "p1:concept:c1:probe")
    second_shuffle = cal_mod._shuffle_probe_options(_probe(), "p1:concept:c1:probe")
    assert first_shuffle == second_shuffle

    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    # Feynman {skipped: true} must never store literal "Skipped".
    ir = _make_ir(
        [
            {
                "name": "Stability",
                "description": "Converges to target over time.",
                "difficulty": 4,
                "importance": 5,
                "probe": _probe("What is stability?"),
            }
        ]
    )
    start = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    cid = start["calibration_id"]
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=start["first_step"]["step_id"],
        answer={"option_id": "overview"},
    )
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=res["next_step"]["step_id"],
        answer={"domains": ["control_theory"]},
    )
    step = res["next_step"]
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=step["step_id"],
        answer={"option_index": _wrong_index(graph, cid, step), "certainty": "certain"},
    )
    cf = res["next_step"]
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=cf["step_id"],
        answer={"option_index": _wrong_index(graph, cid, cf), "certainty": "certain"},
    )
    core = res["next_step"]
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=core["step_id"],
        answer={"option_index": _correct_index(graph, cid), "certainty": "certain"},
    )
    feynman = res["next_step"]
    assert feynman["kind"] == "feynman"
    res = cal_mod.answer_calibration(
        graph, cid, user_id="u1", step_id=feynman["step_id"],
        answer={"skipped": True, "text": "Skipped"},
    )
    assert res["done"] is True
    assert "feynman_text" not in res["vector"]
    assert "Skipped" not in str(res["vector"])

    # branch_queue deduplicates already probed concepts.
    chain = _chain_ir()
    start2 = cal_mod.start_calibration(graph, chain, {}, user_id="u1", paper_id="p2")
    cid2 = start2["calibration_id"]
    state2 = graph.get_calibration(cid2)["state"]
    state2["probed_concepts"] = ["concept:feedback"]
    state2["branch_queue"] = ["concept:feedback"]
    next_step = cal_mod._select_next_step(state2, chain, _now_iso())
    assert next_step is not None
    assert next_step["concept_id"] != "concept:feedback"
    graph.close()


def test_counterfactual_mc_guard_prevents_unknown_to_working_jump(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    rec = mastery_mod.update_mastery(
        graph,
        "u1",
        "concept:counterfactual",
        correct=True,
        confidence="certain",
        kind="counterfactual",
        now=_now_iso(),
    )
    assert rec["stage"] == "intuition"
    assert graph.get_mastery_record("u1", "concept:counterfactual")["stage"] == "intuition"
    graph.close()


def test_answer_belongs_to_user_and_unknown_calibration(tmp_path):
    graph = PapersGraph(connect_papers_db(tmp_path / "papers.db"))
    ir = _make_ir([])
    start = cal_mod.start_calibration(graph, ir, {}, user_id="u1", paper_id="p1")
    with pytest.raises(ValueError, match="not found"):
        cal_mod.answer_calibration(
            graph, "missing", user_id="u1", step_id="x", answer={}
        )
    with pytest.raises(ValueError, match="does not belong"):
        cal_mod.answer_calibration(
            graph,
            start["calibration_id"],
            user_id="u2",
            step_id=start["first_step"]["step_id"],
            answer={"option_id": "overview"},
        )
    graph.close()
