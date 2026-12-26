"""Adaptive 3-6 card diagnostic calibration wizard backend.

The wizard always starts with Goal & Depth Contract and Anchor-Domain Probe,
then adapts KST outer-fringe concept probes with certainty-based marking,
one counterfactual perturbation, prerequisite branching after high-confidence
errors (IOED) and an optional plain-language Feynman check. A quick depth-tier
override bypasses the wizard entirely.
"""

from __future__ import annotations

import copy
import hashlib
import random
from datetime import UTC, datetime
from typing import Any

from app.modules.papers import ir as ir_helpers
from app.modules.papers.mastery import (
    is_mastered,
    normalize_confidence,
    record_misconception,
    update_mastery,
)
from app.modules.papers.settings import (
    DEPTH_TIERS,
    GOAL_DEPTH_TIERS,
    GOALS,
    MASTERY_STAGES,
    STAGE_ORDER,
)

MAX_STEPS = 6
MIN_STEPS = 3
CERTAINTY_OPTIONS = ["guess", "somewhat_sure", "certain"]

GOAL_LABELS = {
    "overview": ("Intuitive overview", "eli12", "Big-picture intuition with minimal math."),
    "first_principles": (
        "First-principles derivation",
        "first_principles",
        "Derive the core result from its assumptions step by step.",
    ),
    "reimplement": (
        "Re-implement",
        "practitioner",
        "Practical implementation details, shapes, and design choices.",
    ),
    "critique": (
        "Peer-review critique",
        "critic",
        "Stress-test claims, scope conditions, baselines, and limitations.",
    ),
    "cross_pollinate": (
        "Cross-pollinate to my field",
        "first_principles",
        "Map the causal mechanism onto your own anchor domain.",
    ),
}

TIER_LABELS = {
    "eli12": ("ELI12", "Plain-language intuition."),
    "first_principles": ("First principles", "Derivations from assumptions."),
    "practitioner": ("Practitioner", "Implementation-ready detail."),
    "critic": ("Critic", "Frontier critique and failure modes."),
}

TIER_TO_DEFAULT_GOAL = {
    "eli12": "overview",
    "first_principles": "first_principles",
    "practitioner": "reimplement",
    "critic": "critique",
}


def _now_iso(now: Any = None) -> str:
    if isinstance(now, str) and now.strip():
        return now.strip()
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=UTC)
    else:
        dt = datetime.now(UTC)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _label_for_domain(domain: str) -> str:
    cleaned = str(domain or "").strip().replace("_", " ").replace("-", " ")
    return cleaned.title() if cleaned else "General"


def _normalize_ir(ir: dict[str, Any] | None) -> dict[str, Any]:
    data = copy.deepcopy(ir or {})
    if "structural" not in data or "metadata" not in data or "blocks" not in data:
        data = ir_helpers.normalize_ir(data)
    return data


def _mastery_map(mastery_records: Any) -> dict[str, dict[str, Any]]:
    if not mastery_records:
        return {}
    if isinstance(mastery_records, dict):
        out: dict[str, dict[str, Any]] = {}
        for key, value in mastery_records.items():
            if isinstance(value, dict):
                out[str(value.get("concept_id") or key)] = value
        return out
    out = {}
    for rec in mastery_records:
        if isinstance(rec, dict) and rec.get("concept_id"):
            out[str(rec["concept_id"])] = rec
    return out


def _elapsed_days(record: dict[str, Any] | None, now: Any = None) -> float:
    if not record:
        return 0.0
    raw = record.get("last_evidence_at") or record.get("updated_at")
    if not raw:
        return 0.0
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        last = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    if isinstance(now, datetime):
        now_dt = now if now.tzinfo else now.replace(tzinfo=UTC)
    else:
        try:
            now_dt = datetime.fromisoformat(str(now).replace("Z", "+00:00")) if now else datetime.now(UTC)
        except ValueError:
            now_dt = datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)
    return max(0.0, (now_dt - last).total_seconds() / 86400.0)


def _record_retrievability(record: dict[str, Any] | None, now: Any = None) -> float:
    if not record:
        return 0.0
    try:
        stability = float(record.get("fsrs_stability") or 0.0)
    except (TypeError, ValueError):
        stability = 0.0
    from app.modules.papers.mastery import retrievability

    return float(retrievability(stability, _elapsed_days(record, now)))


def build_prerequisite_dag(
    ir: dict[str, Any],
    mastery_records: Any = None,
    *,
    now: Any = None,
) -> list[dict[str, Any]]:
    """Return prerequisite nodes with mastered/probe/upcoming statuses."""
    data = _normalize_ir(ir)
    structural = data.get("structural") or {}
    mastery_by_id = _mastery_map(mastery_records)
    raw_nodes: list[dict[str, Any]] = []
    dag_ids: set[str] = set()
    for raw in structural.get("prerequisites") or []:
        if not isinstance(raw, dict):
            continue
        name = ir_helpers.normalize_ws(raw.get("name") or raw.get("concept") or "")
        if not name:
            continue
        cid = ir_helpers.concept_id(raw.get("concept_id") or name)
        depends_on = [
            ir_helpers.concept_id(dep)
            for dep in (raw.get("depends_on") or [])
            if str(dep).strip()
        ]
        probe = raw.get("probe") if isinstance(raw.get("probe"), dict) else {}
        node = {
            "concept_id": cid,
            "name": name,
            "description": ir_helpers.normalize_ws(raw.get("description") or ""),
            "difficulty": int(raw.get("difficulty") or 3),
            "importance": int(raw.get("importance") or 3),
            "depends_on": depends_on,
            "probe": probe,
            "status": "upcoming",
            "mastered": False,
            "stage": "unknown",
            "retrievability": 0.0,
        }
        raw_nodes.append(node)
        dag_ids.add(cid)

    mastered_ids: set[str] = set()
    for node in raw_nodes:
        rec = mastery_by_id.get(node["concept_id"])
        if rec:
            node["stage"] = str(rec.get("stage") or "unknown")
            node["retrievability"] = round(_record_retrievability(rec, now), 4)
            if is_mastered(rec, now=now):
                node["mastered"] = True
                node["status"] = "mastered"
                mastered_ids.add(node["concept_id"])

    # Frontier propagation: probe when every in-DAG prerequisite is mastered.
    changed = True
    while changed:
        changed = False
        for node in raw_nodes:
            if node["status"] == "mastered":
                continue
            deps = [d for d in node["depends_on"] if d in dag_ids]
            if all(dep in mastered_ids for dep in deps):
                new_status = "probe"
            else:
                new_status = "upcoming"
            if node["status"] != new_status:
                node["status"] = new_status
                changed = True
    return raw_nodes


def _goal_options() -> list[dict[str, Any]]:
    return [
        {
            "id": goal,
            "text": GOAL_LABELS[goal][0],
            "label": GOAL_LABELS[goal][0],
            "depth_tier": GOAL_DEPTH_TIERS[goal],
            "description": GOAL_LABELS[goal][2],
        }
        for goal in GOALS
    ]


def _quick_override_tiers() -> list[dict[str, Any]]:
    return [
        {
            "id": tier,
            "depth_tier": tier,
            "label": TIER_LABELS[tier][0],
            "text": TIER_LABELS[tier][0],
            "description": TIER_LABELS[tier][1],
        }
        for tier in DEPTH_TIERS
    ]


def _shuffle_probe_options(probe: dict[str, Any], seed_key: str) -> dict[str, Any]:
    """Deterministically shuffle MC options and keep correct_index aligned."""
    options = [str(o) for o in (probe.get("options") or [])]
    if len(options) < 2:
        return dict(probe)
    try:
        correct_index = int(probe.get("correct_index") or 0)
    except (TypeError, ValueError):
        correct_index = 0
    correct_index = max(0, min(len(options) - 1, correct_index))
    order = list(range(len(options)))
    rng = random.Random(hashlib.sha256(seed_key.encode("utf-8")).digest())
    rng.shuffle(order)
    shuffled_options = [options[i] for i in order]
    new_correct_index = order.index(correct_index)
    out = dict(probe)
    out["options"] = shuffled_options
    out["correct_index"] = new_correct_index
    return out


def _synth_probe(node: dict[str, Any], ir: dict[str, Any]) -> dict[str, Any]:
    name = str(node.get("name") or node.get("concept_id") or "concept")
    desc = str(node.get("description") or "").strip()
    structural = ir.get("structural") or {}
    failure_modes = structural.get("failure_modes") or []
    correct = desc or f"{name} supplies an assumption or mechanism the paper builds on."
    options = [
        correct,
        f"{name} acts as a post-hoc normalization applied only after the main result is computed.",
        f"{name} bounds an auxiliary hyperparameter rather than shaping the core transition.",
        f"{name} summarizes empirical variance observed in the data without entering the derivation.",
    ]
    explanation = desc or f"{name} is a prerequisite concept for the paper's mechanism."
    counterfactual = (
        f"If the assumption behind {name} were removed, what would break first?"
    )
    if failure_modes:
        counterfactual = f"If the assumptions behind {name} failed ({failure_modes[0]}), what breaks?"
    return {
        "question": f"Which statement best captures {name}?",
        "scenario": "",
        "options": options[:4],
        "correct_index": 0,
        "explanation": explanation,
        "counterfactual": counterfactual,
    }


def _ensure_probe(node: dict[str, Any], ir: dict[str, Any]) -> dict[str, Any]:
    probe = node.get("probe")
    if isinstance(probe, dict) and isinstance(probe.get("options"), list) and len(probe["options"]) >= 2:
        options = [str(o) for o in probe["options"] if str(o).strip()]
        if len(options) >= 2:
            try:
                correct_index = int(probe.get("correct_index") or 0)
            except (TypeError, ValueError):
                correct_index = 0
            correct_index = max(0, min(len(options) - 1, correct_index))
            counterfactual = str(probe.get("counterfactual") or "").strip()
            if not counterfactual:
                counterfactual = (
                    f"If the central assumption of {node.get('name')} were removed, what breaks?"
                )
            return {
                "question": str(probe.get("question") or f"Which statement best captures {node.get('name')}?")
                .strip(),
                "scenario": str(probe.get("scenario") or "").strip(),
                "options": options[:6],
                "correct_index": correct_index,
                "explanation": str(probe.get("explanation") or "").strip(),
                "counterfactual": counterfactual,
            }
    return _synth_probe(node, ir)


def _core_novelty_node(ir: dict[str, Any], paper_id: str) -> dict[str, Any]:
    meta = ir.get("metadata") or {}
    structural = ir.get("structural") or {}
    solvent = structural.get("solvent") or {}
    title = str(meta.get("title") or "this paper").strip()
    mechanism = str(
        structural.get("mechanism_summary")
        or solvent.get("mechanism")
        or solvent.get("purpose")
        or meta.get("abstract")
        or title
    ).strip()
    findings = str(solvent.get("findings") or "").strip()
    failure_modes = [str(f) for f in (structural.get("failure_modes") or []) if str(f).strip()]
    correct = mechanism or findings or f"The paper's core novelty: {title}"
    options = [
        correct,
        "It replaces the objective with a tighter auxiliary surrogate while keeping the same update rule.",
        "It reweights observations by local frequency variance prior to standard aggregation.",
        "It applies a post-hoc smoothness constraint solely to stabilize output variance.",
    ]
    counterfactual = (
        str(structural.get("causal_dynamics") or "").strip()
        or (f"What breaks if {failure_modes[0]}?" if failure_modes else "")
        or f"If the central assumption behind {title} is removed, what breaks?"
    )
    cid = f"concept:core-{ir_helpers.slugify(paper_id, max_len=28)}"
    probe = {
        "question": f"What is the core causal mechanism of “{title[:120]}”?",
        "scenario": str(solvent.get("purpose") or solvent.get("background") or "").strip(),
        "options": options,
        "correct_index": 0,
        "explanation": mechanism or findings or title,
        "counterfactual": counterfactual,
    }
    return {
        "concept_id": cid,
        "name": f"Core novelty: {title[:60]}",
        "description": mechanism,
        "difficulty": 4,
        "importance": 5,
        "depends_on": [],
        "probe": probe,
        "status": "probe",
        "mastered": False,
        "stage": "unknown",
        "retrievability": 0.0,
        "is_core": True,
    }


def _make_goal_step(state: dict[str, Any]) -> dict[str, Any]:
    index = len(state["history"]) + 1
    return {
        "step_id": f"{state['calibration_id']}:goal:1",
        "kind": "goal",
        "title": "What do you want from this paper?",
        "prompt": "Pick your goal; this sets the depth tier and which widgets appear.",
        "options": _goal_options(),
        "index": index,
        "max_steps": MAX_STEPS,
    }


def _make_anchor_step(
    state: dict[str, Any], suggested_domains: list[dict[str, Any]], seeds: list[str]
) -> dict[str, Any]:
    index = len(state["history"]) + 1
    return {
        "step_id": f"{state['calibration_id']}:anchor_domains:2",
        "kind": "anchor_domains",
        "title": "Which domains do you know cold?",
        "prompt": "Pick 1–2 anchor domains for cross-domain analogies, or add your own.",
        "allow_custom": True,
        "suggested_domains": suggested_domains,
        "anchor_domain_seeds": seeds,
        "index": index,
        "max_steps": MAX_STEPS,
    }


def _probe_step_from_probe(
    state: dict[str, Any],
    *,
    node: dict[str, Any],
    probe: dict[str, Any],
    kind: str = "probe",
    counterfactual_prompt: str | None = None,
) -> dict[str, Any]:
    state["step_counter"] = int(state.get("step_counter", 0)) + 1
    index = len(state["history"]) + 1
    counter = state["step_counter"]
    step_id = (
        f"{state['calibration_id']}:{kind}:"
        f"{ir_helpers.slugify(node.get('concept_id') or 'concept', max_len=40)}:{counter}"
    )
    seed_key = (
        f"{state.get('paper_id', '')}:{node.get('concept_id', '')}:"
        f"{kind}:{probe.get('question', '')}"
    )
    shuffled_probe = _shuffle_probe_options(probe, seed_key)
    options = [
        {"id": f"opt_{i}", "text": str(text)}
        for i, text in enumerate(shuffled_probe.get("options") or [])
    ]
    if kind == "counterfactual":
        prompt = counterfactual_prompt or str(shuffled_probe.get("counterfactual") or "").strip() or (
            f"What breaks if the central assumption of {node.get('name')} is removed?"
        )
        title = f"Counterfactual check: {node.get('name')}"
    else:
        prompt = str(shuffled_probe.get("question") or f"Which statement best captures {node.get('name')}?").strip()
        title = f"Quick check: {node.get('name')}"
    step: dict[str, Any] = {
        "step_id": step_id,
        "kind": kind,
        "concept_id": node.get("concept_id"),
        "concept_name": node.get("name"),
        "title": title,
        "prompt": prompt,
        "options": options,
        "certainty": list(CERTAINTY_OPTIONS),
        "index": index,
        "max_steps": MAX_STEPS,
    }
    scenario = shuffled_probe.get("scenario")
    if scenario:
        step["scenario"] = scenario
    if kind == "counterfactual":
        step["counterfactual"] = True
        step["flag"] = "counterfactual"
    state["active_probe"] = {
        "step_id": step_id,
        "concept_id": node.get("concept_id"),
        "concept_name": node.get("name"),
        "kind": kind,
        "probe": shuffled_probe,
        "node": {
            "concept_id": node.get("concept_id"),
            "name": node.get("name"),
            "description": node.get("description", ""),
        },
    }
    return step


def _counterfactual_probe(node: dict[str, Any], probe: dict[str, Any], ir: dict[str, Any]) -> dict[str, Any]:
    structural = ir.get("structural") or {}
    failure_modes = [str(f) for f in (structural.get("failure_modes") or []) if str(f).strip()]
    prompt = str(probe.get("counterfactual") or "").strip()
    if not prompt:
        prompt = f"If the central assumption behind {node.get('name')} were removed, what breaks?"
    if failure_modes:
        correct = f"The mechanism breaks: {failure_modes[0]}"
    elif probe.get("explanation"):
        correct = f"The mechanism breaks: {probe['explanation']}"
    else:
        correct = (
            "The causal mechanism fails and the predicted effect disappears when the "
            "assumption is violated."
        )
    options = [
        correct,
        "Performance degrades smoothly while the qualitative guarantee continues to hold.",
        "Transient variance rises briefly, but the system converges to the same equilibrium.",
        "The theoretical bound loosens by a constant factor without altering the causal ordering.",
    ]
    return {
        "question": prompt,
        "scenario": str(probe.get("scenario") or "").strip(),
        "options": options,
        "correct_index": 0,
        "explanation": correct,
        "counterfactual": prompt,
    }


def _frontier_and_weights(
    state: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    dag = state.get("dag") or []
    by_id = {n["concept_id"]: n for n in dag}
    satisfied: set[str] = set(state.get("skipped_concepts") or [])
    satisfied.update(state.get("inferred_mastered") or [])
    for rec in state.get("probed") or []:
        if rec.get("correct"):
            satisfied.add(rec["concept_id"])
    attempted = set()
    for rec in state.get("probed") or []:
        attempted.add(rec["concept_id"])
    attempted.update(state.get("probed_concepts") or [])
    attempted.update(state.get("core_probe_asked_ids") or [])
    # Dependents count for entropy-reduction weighting.
    dependents: dict[str, int] = {cid: 0 for cid in by_id}
    for node in dag:
        for dep in node.get("depends_on") or []:
            if dep in dependents:
                dependents[dep] += 1
    candidates: list[dict[str, Any]] = []
    for node in dag:
        cid = node["concept_id"]
        if cid in attempted or cid in satisfied:
            continue
        if node.get("status") == "mastered":
            continue
        deps = [d for d in (node.get("depends_on") or []) if d in by_id]
        available = all(dep in satisfied for dep in deps)
        node["_frontier"] = available
        candidates.append(node)
    # Prefer frontier nodes, weighted by difficulty * importance * downstream bonus.
    def weight(node: dict[str, Any]) -> float:
        try:
            diff = float(node.get("difficulty") or 3)
            imp = float(node.get("importance") or 3)
        except (TypeError, ValueError):
            diff, imp = 3.0, 3.0
        bonus = 1.0 + 0.35 * dependents.get(node["concept_id"], 0)
        frontier_bonus = 0.5 if node.get("_frontier") else 0.0
        return diff * imp * bonus + frontier_bonus

    candidates.sort(
        key=lambda n: (-weight(n), 0 if n.get("_frontier") else 1, n["concept_id"])
    )
    return candidates, by_id


def _prerequisite_ids_for(cid: str, by_id: dict[str, dict[str, Any]]) -> list[str]:
    """Direct prerequisites first, then deeper ancestors (breadth-first)."""
    out: list[str] = []
    queue = list((by_id.get(cid) or {}).get("depends_on") or [])
    seen: set[str] = set()
    while queue:
        dep = queue.pop(0)
        if dep in seen:
            continue
        seen.add(dep)
        if dep in by_id:
            out.append(dep)
            queue.extend(by_id[dep].get("depends_on") or [])
    return out


def _ancestor_ids_for(cid: str, by_id: dict[str, dict[str, Any]]) -> list[str]:
    return _prerequisite_ids_for(cid, by_id)


def _select_next_step(
    state: dict[str, Any], ir: dict[str, Any], now_iso: str
) -> dict[str, Any] | None:
    answered = len(state.get("history") or [])
    if answered >= MAX_STEPS:
        return None
    dag = state.get("dag") or []
    by_id = {n["concept_id"]: n for n in dag}
    attempted = set()
    for rec in state.get("probed") or []:
        attempted.add(rec["concept_id"])
    attempted.update(state.get("probed_concepts") or [])

    # 1. IOED branch: probe unattempted prerequisites before moving forward.
    branch = [cid for cid in (state.get("branch_queue") or []) if cid in by_id]
    while branch:
        cid = branch.pop(0)
        state["branch_queue"] = branch
        if cid in attempted:
            continue
        if cid in (state.get("skipped_concepts") or []):
            continue
        if cid in (state.get("inferred_mastered") or []):
            continue
        node = dict(by_id[cid])
        probe = _ensure_probe(node, ir)
        node["probe"] = probe
        return _probe_step_from_probe(state, node=node, probe=probe, kind="probe")

    # 2. One counterfactual perturbation after at least one probe.
    probe_records = [r for r in (state.get("probed") or []) if r.get("kind") == "probe"]
    if (
        not state.get("counterfactual_used")
        and probe_records
        and answered + 1 <= MAX_STEPS
    ):
        # Prefer the riskiest/most recent probed concept.
        target_rec = None
        for rec in reversed(probe_records):
            if not rec.get("correct") and rec.get("certainty") in ("certain", "somewhat_sure"):
                target_rec = rec
                break
        if target_rec is None:
            target_rec = probe_records[-1]
        target_cid = target_rec["concept_id"]
        node = by_id.get(target_cid)
        if node is None and (state.get("core_node") or {}).get("concept_id") == target_cid:
            node = state["core_node"]
        if node is not None:
            base_probe = _ensure_probe(node, ir)
            cf_probe = _counterfactual_probe(node, base_probe, ir)
            state["counterfactual_used"] = True
            state["counterfactual_target"] = target_cid
            return _probe_step_from_probe(
                state,
                node=node,
                probe=cf_probe,
                kind="counterfactual",
                counterfactual_prompt=cf_probe["question"],
            )

    # 3. Concept probes (outer-fringe weighted).
    candidates, _ = _frontier_and_weights(state)
    if candidates:
        node = dict(candidates[0])
        if node["concept_id"] == (state.get("core_node") or {}).get("concept_id"):
            state["core_probe_asked"] = True
            state.setdefault("core_probe_asked_ids", []).append(node["concept_id"])
        probe = _ensure_probe(node, ir)
        node["probe"] = probe
        # Store normalized probe for answer evaluation.
        return _probe_step_from_probe(state, node=node, probe=probe, kind="probe")

    # 4. Core-novelty probe when DAG is empty or exhausted.
    core_node = state.get("core_node")
    if core_node and not state.get("core_probe_asked"):
        state["core_probe_asked"] = True
        state.setdefault("core_probe_asked_ids", []).append(core_node["concept_id"])
        if core_node["concept_id"] not in attempted:
            probe = _ensure_probe(core_node, ir)
            return _probe_step_from_probe(state, node=core_node, probe=probe, kind="probe")

    # 5. Optional Feynman sanity check for wrong/uncertain riskiest concept.
    if not state.get("feynman_done") and not state.get("feynman_asked"):
        risky = [
            rec
            for rec in (state.get("probed") or [])
            if not rec.get("correct")
            and rec.get("certainty") in ("certain", "somewhat_sure")
        ]
        if risky and answered + 1 <= MAX_STEPS:
            risky.sort(
                key=lambda r: (
                    0 if r.get("certainty") == "certain" else 1,
                    -int(r.get("_order", 0)),
                )
            )
            target = risky[0]
            state["feynman_asked"] = True
            state["feynman_done"] = True  # answered only once; guard duplicate
            state["feynman_target"] = target["concept_id"]
            state["feynman_concept_name"] = target.get("concept_name") or target["concept_id"]
            state["step_counter"] = int(state.get("step_counter", 0)) + 1
            index = answered + 1
            step_id = (
                f"{state['calibration_id']}:feynman:"
                f"{ir_helpers.slugify(target['concept_id'], max_len=40)}:"
                f"{state['step_counter']}"
            )
            return {
                "step_id": step_id,
                "kind": "feynman",
                "concept_id": target["concept_id"],
                "concept_name": state["feynman_concept_name"],
                "title": f"Feynman check: {state['feynman_concept_name']}",
                "prompt": (
                    f"In one plain-language sentence, explain what {state['feynman_concept_name']} "
                    "means in this paper and what would break if its key assumption failed."
                ),
                "optional": True,
                "expected": "short_text",
                "index": index,
                "max_steps": MAX_STEPS,
            }
    return None


def _mastery_score(correct: bool, certainty: str) -> float:
    if correct:
        if certainty == "certain":
            return 0.95
        if certainty == "somewhat_sure":
            return 0.75
        return 0.45
    if certainty == "certain":
        return 0.05
    if certainty == "somewhat_sure":
        return 0.15
    return 0.2


def _build_vector(state: dict[str, Any], now_iso: str) -> dict[str, Any]:
    goal = state.get("goal") or "overview"
    depth_tier = state.get("depth_tier") or GOAL_DEPTH_TIERS.get(goal, "eli12")
    dag_mastery = dict(state.get("dag_mastery") or {})
    res_skip = state.get("skip_concepts")
    if res_skip is None:
        res_skip = state.get("skipped_concepts")
    vector = {
        "goal": goal,
        "depth_tier": depth_tier,
        "anchor_domains": list(state.get("anchor_domains") or []),
        "dag_mastery": {
            k: round(float(v), 3) for k, v in dag_mastery.items()
        },
        "skip_concepts": list(dict.fromkeys(res_skip or [])),
        "ioed_flags": list(dict.fromkeys(state.get("ioed_flags") or [])),
        "misconceptions": list(dict.fromkeys(state.get("misconceptions") or [])),
        "quick_override": bool(state.get("quick_override", False)),
        "calibrated_at": state.get("calibrated_at") or now_iso,
    }
    feynman_text = str(state.get("feynman_text") or "").strip()
    if feynman_text:
        vector["feynman_text"] = feynman_text
    return vector


def _summary_for(state: dict[str, Any], vector: dict[str, Any], status: str) -> dict[str, Any]:
    return {
        "calibration_id": state.get("calibration_id"),
        "paper_id": state.get("paper_id"),
        "user_id": state.get("user_id"),
        "status": status,
        "goal": vector.get("goal"),
        "depth_tier": vector.get("depth_tier"),
        "estimated_total": state.get("estimated_total"),
        "steps_completed": len(state.get("history") or []),
        "max_steps": MAX_STEPS,
        "probed_concepts": list(
            dict.fromkeys(
                rec.get("concept_id")
                for rec in (state.get("probed") or [])
                if rec.get("concept_id")
            )
        ),
        "skipped_concepts": list(vector.get("skip_concepts") or []),
        "ioed_flags": list(vector.get("ioed_flags") or []),
        "misconceptions": list(vector.get("misconceptions") or []),
        "dag_mastery": dict(vector.get("dag_mastery") or {}),
        "quick_override": bool(vector.get("quick_override")),
    }


def _progress_for(state: dict[str, Any], next_step: dict[str, Any]) -> dict[str, Any]:
    completed = len(state.get("history") or [])
    estimated_total = int(state.get("estimated_total") or MAX_STEPS)
    denom = max(1, min(MAX_STEPS, max(estimated_total, completed + 1)))
    return {
        "index": next_step.get("index", completed + 1),
        "max_steps": MAX_STEPS,
        "estimated_total": estimated_total,
        "steps_completed": completed,
        "percent": min(100, int(round(100.0 * completed / denom))),
    }


def start_calibration(
    graph: Any,
    ir: dict[str, Any],
    personal_context: dict[str, Any] | None,
    *,
    user_id: str,
    paper_id: str,
    include_journal: bool = False,
) -> dict[str, Any]:
    data = _normalize_ir(ir)
    if not data.get("paper_id"):
        data["paper_id"] = paper_id
    evidence_ts = _now_iso()
    try:
        mastery_records = graph.list_mastery(user_id)
    except Exception:  # noqa: BLE001
        mastery_records = []
    mastery_map = _mastery_map(mastery_records)
    dag = build_prerequisite_dag(data, mastery_map, now=evidence_ts)
    for node in dag:
        node["probe"] = _ensure_probe(node, data)

    skipped_concepts: list[str] = []
    mastered_concepts: list[dict[str, Any]] = []
    dag_mastery: dict[str, float] = {}
    for node in dag:
        cid = node["concept_id"]
        rec = mastery_map.get(cid) or {}
        if node.get("status") == "mastered" or is_mastered(rec, now=evidence_ts):
            skipped_concepts.append(cid)
            node["status"] = "mastered"
            node["mastered"] = True
            dag_mastery[cid] = round(
                min(1.0, max(0.0, float(node.get("retrievability") or 0.0))), 3
            )
            mastered_concepts.append(
                {
                    "concept_id": cid,
                    "name": node.get("name"),
                    "stage": rec.get("stage") or node.get("stage") or "working",
                    "retrievability": node.get("retrievability", 1.0),
                    "last_evidence_at": rec.get("last_evidence_at"),
                }
            )
    mastered_summary = {
        "count": len(skipped_concepts),
        "concepts": mastered_concepts,
        "skipped_concepts": list(skipped_concepts),
    }

    context = personal_context or {}
    raw_anchors = context.get("anchor_domains") or []
    suggested_domains: list[dict[str, Any]] = []
    anchor_seeds: list[str] = []
    for entry in raw_anchors:
        if isinstance(entry, dict):
            domain = str(entry.get("domain") or "").strip()
            if not domain:
                continue
            anchor_seeds.append(domain)
            suggested_domains.append(
                {
                    "domain": domain,
                    "label": str(entry.get("label") or _label_for_domain(domain)),
                    "weight": float(entry.get("weight") or 0.0),
                    "source": str(entry.get("source") or "personal_context"),
                }
            )
        elif str(entry).strip():
            domain = str(entry).strip()
            anchor_seeds.append(domain)
            suggested_domains.append(
                {
                    "domain": domain,
                    "label": _label_for_domain(domain),
                    "weight": 1.0,
                    "source": "personal_context",
                }
            )
    if not suggested_domains:
        # Fresh profiles have no memories/notes yet: offer a few neutral
        # cross-domain starting points so the wizard never shows an empty step.
        for domain, label in (
            ("control_theory", "Control theory"),
            ("distributed_systems", "Distributed systems"),
            ("optimization", "Optimization"),
            ("mathematics", "Mathematics & statistics"),
        ):
            anchor_seeds.append(domain)
            suggested_domains.append(
                {
                    "domain": domain,
                    "label": label,
                    "weight": 0.3,
                    "source": "common",
                }
            )

    core_node = _core_novelty_node(data, paper_id)
    remaining = [n for n in dag if n["concept_id"] not in skipped_concepts]
    if remaining:
        estimated_total = 2 + min(4, max(1, len(remaining)))
    else:
        estimated_total = 3
    estimated_total = max(MIN_STEPS, min(MAX_STEPS, estimated_total))
    calibration_id = ir_helpers.new_id("cal", 10)
    state: dict[str, Any] = {
        "calibration_id": calibration_id,
        "paper_id": paper_id,
        "user_id": user_id,
        "include_journal": bool(include_journal),
        "goal": None,
        "depth_tier": None,
        "anchor_domains": list(anchor_seeds),
        "dag": dag,
        "core_node": core_node,
        "skipped_concepts": list(skipped_concepts),
        "inferred_mastered": [],
        "dag_mastery": dag_mastery,
        "ioed_flags": [],
        "misconceptions": [],
        "misconception_details": [],
        "probed": [],
        "probed_concepts": [],
        "branch_queue": [],
        "counterfactual_used": False,
        "counterfactual_target": None,
        "feynman_asked": False,
        "feynman_done": False,
        "feynman_target": None,
        "feynman_concept_name": None,
        "core_probe_asked": False,
        "core_probe_asked_ids": [],
        "active_probe": None,
        "estimated_total": estimated_total,
        "max_steps": MAX_STEPS,
        "quick_override": False,
        "step_counter": 1,
        "history": [],
        "suggested_domains": suggested_domains,
        "calibrated_at": None,
        "_ir_stub": {
            "paper_id": paper_id,
            "metadata": {"title": data.get("metadata", {}).get("title", "")},
            "structural": {
                "failure_modes": list(
                    (data.get("structural") or {}).get("failure_modes") or []
                ),
                "mechanism_summary": (data.get("structural") or {}).get(
                    "mechanism_summary", ""
                ),
            },
        },
    }
    first_step = _make_goal_step(state)
    state["current_step"] = first_step
    graph.save_calibration(
        calibration_id,
        paper_id=paper_id,
        user_id=user_id,
        status="in_progress",
        state=state,
        vector=None,
    )
    dag_counts = {
        "total": len(dag),
        "mastered": len(skipped_concepts),
        "probe": sum(1 for n in dag if n.get("status") == "probe"),
        "upcoming": sum(1 for n in dag if n.get("status") == "upcoming"),
    }
    return {
        "calibration_id": calibration_id,
        "paper_id": paper_id,
        "user_id": user_id,
        "first_step": first_step,
        "step": first_step,
        "estimated_total": estimated_total,
        "max_steps": MAX_STEPS,
        "skipped_concepts": list(skipped_concepts),
        "mastered_summary": mastered_summary,
        "anchor_domain_seeds": list(anchor_seeds),
        "suggested_domains": suggested_domains,
        "quick_override_tiers": _quick_override_tiers(),
        "include_journal": bool(include_journal),
        "dag": dag,
        "dag_summary": dag_counts,
    }


def _parse_goal_answer(answer: Any) -> str:
    raw: Any = answer
    if isinstance(answer, dict):
        for key in ("option_id", "value", "id", "goal", "selected"):
            if answer.get(key):
                raw = answer.get(key)
                break
    if not isinstance(raw, str) or raw.strip() not in GOALS:
        raise ValueError(
            f"invalid goal answer: expected one of {', '.join(GOALS)}"
        )
    return raw.strip()


def _parse_anchor_answer(answer: Any) -> list[str]:
    raw: Any = answer
    if isinstance(answer, dict):
        if "domains" in answer:
            raw = answer.get("domains")
        elif "anchor_domains" in answer:
            raw = answer.get("anchor_domains")
        elif "domain" in answer:
            raw = [answer.get("domain")]
        else:
            raise ValueError("anchor answer requires a 'domains' list")
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("anchor answer requires a list of domains")
    out: list[str] = []
    for item in raw:
        text = ir_helpers.normalize_ws(item)
        if text and text not in out:
            out.append(text)
    return out[:8]


def _parse_probe_answer(answer: Any, options: list[dict[str, Any]]) -> tuple[int, str]:
    if isinstance(answer, bool) or answer is None:
        raise ValueError("probe answer requires option_index/option_id and certainty")
    raw_index: Any = None
    selected: Any = None
    certainty_raw: Any = "somewhat_sure"
    if isinstance(answer, dict):
        certainty_raw = answer.get("certainty", answer.get("confidence", "somewhat_sure"))
        if "option_index" in answer:
            raw_index = answer.get("option_index")
        elif "index" in answer:
            raw_index = answer.get("index")
        for key in ("option_id", "selected", "answer", "value", "option"):
            if key in answer and answer.get(key) is not None:
                selected = answer.get(key)
                break
    elif isinstance(answer, int):
        raw_index = answer
    elif isinstance(answer, str):
        selected = answer
    else:
        raise ValueError("invalid probe answer shape")
    index: int | None = None
    if raw_index is not None:
        try:
            candidate = int(raw_index)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid option_index: {raw_index!r}") from exc
        if not (0 <= candidate < len(options)):
            raise ValueError(f"option_index out of range: {candidate}")
        index = candidate
    elif selected is not None:
        if isinstance(selected, int) and not isinstance(selected, bool):
            if not (0 <= selected < len(options)):
                raise ValueError(f"option index out of range: {selected}")
            index = selected
        else:
            text = str(selected)
            for i, opt in enumerate(options):
                if text == str(opt.get("id")):
                    index = i
                    break
            if index is None and text.isdigit():
                candidate = int(text)
                if 0 <= candidate < len(options):
                    index = candidate
            if index is None:
                for i, opt in enumerate(options):
                    if text == str(opt.get("text")):
                        index = i
                        break
            if index is None:
                raise ValueError(f"unknown option: {text!r}")
    else:
        raise ValueError("probe answer requires option_index or option_id/selected")
    certainty = normalize_confidence(certainty_raw)
    return index, certainty


def _parse_feynman_answer(answer: Any) -> str | None:
    if isinstance(answer, dict) and answer.get("skipped") is True:
        return None
    raw: Any = answer
    if isinstance(answer, dict):
        for key in ("text", "answer", "response", "value"):
            if key in answer:
                raw = answer.get(key)
                break
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("feynman answer requires non-empty text")
    return ir_helpers.normalize_ws(raw)[:2000]


def answer_calibration(
    graph: Any,
    calibration_id: str,
    *,
    user_id: str,
    step_id: str,
    answer: Any,
) -> dict[str, Any]:
    cal = graph.get_calibration(calibration_id)
    if not cal:
        raise ValueError(f"calibration not found: {calibration_id}")
    if cal.get("user_id") != user_id:
        raise ValueError("calibration does not belong to this user")
    state = cal.get("state") or {}
    current = state.get("current_step") or {}
    expected_step_id = current.get("step_id")
    if not expected_step_id or expected_step_id != step_id:
        raise ValueError(
            f"step_id mismatch: expected {expected_step_id!r}, got {step_id!r}"
        )
    now_iso = _now_iso()
    kind = str(current.get("kind") or "")
    next_step: dict[str, Any] | None = None

    if kind == "goal":
        goal = _parse_goal_answer(answer)
        state["goal"] = goal
        state["depth_tier"] = GOAL_DEPTH_TIERS[goal]
        state["history"].append(
            {"step_id": step_id, "kind": kind, "answer": {"goal": goal}}
        )
        suggested = state.get("suggested_domains") or []
        seeds = [
            d["domain"] if isinstance(d, dict) else str(d)
            for d in suggested
            if (d.get("domain") if isinstance(d, dict) else str(d).strip())
        ]
        state["anchor_domains"] = list(dict.fromkeys(state.get("anchor_domains") or seeds))
        next_step = _make_anchor_step(state, suggested, seeds)
    elif kind in ("anchor_domains", "anchor"):
        domains = _parse_anchor_answer(answer)
        state["anchor_domains"] = domains
        state["history"].append(
            {"step_id": step_id, "kind": "anchor_domains", "answer": {"domains": domains}}
        )
        next_step = _select_next_step(state, _ir_stub_from_state(state), now_iso)
    elif kind in ("probe", "counterfactual"):
        active = state.get("active_probe") or {}
        if active.get("step_id") and active.get("step_id") != step_id:
            raise ValueError(f"step_id mismatch for active probe: {active.get('step_id')!r}")
        probe = active.get("probe") or {}
        options = current.get("options") or []
        index, certainty = _parse_probe_answer(answer, options)
        correct_index = int(probe.get("correct_index") or 0)
        correct = index == correct_index
        concept_id = str(active.get("concept_id") or current.get("concept_id") or "")
        concept_name = str(active.get("concept_name") or current.get("concept_name") or concept_id)
        if not concept_id:
            raise ValueError("calibration step has no concept_id")
        score = _mastery_score(correct, certainty)
        if kind == "probe":
            state["dag_mastery"][concept_id] = round(score, 3)
        elif concept_id not in state["dag_mastery"]:
            state["dag_mastery"][concept_id] = round(score, 3)
        if concept_id not in state["probed_concepts"]:
            state["probed_concepts"].append(concept_id)
        order = len(state.get("probed") or [])
        rec: dict[str, Any] = {
            "step_id": step_id,
            "kind": kind,
            "concept_id": concept_id,
            "concept_name": concept_name,
            "correct": correct,
            "certainty": certainty,
            "selected_index": index,
            "score": score,
            "explanation": str(probe.get("explanation") or ""),
            "_order": order,
        }
        if not correct and certainty == "certain":
            state["ioed_flags"].append(concept_id)
            misconception_text = (
                f"{concept_name}: high-confidence error"
                + (f" — {probe.get('explanation')}" if probe.get("explanation") else "")
            )
            state["misconceptions"].append(misconception_text)
            state["misconception_details"].append(
                {
                    "concept_id": concept_id,
                    "concept_name": concept_name,
                    "text": misconception_text,
                    "correction": str(probe.get("explanation") or ""),
                }
            )
            rec["misconception"] = misconception_text
        elif not correct and certainty == "somewhat_sure" and probe.get("explanation"):
            rec["misconception"] = f"{concept_name}: {probe.get('explanation')}"
            if rec["misconception"] not in state["misconceptions"]:
                state["misconceptions"].append(rec["misconception"])
        state["probed"].append(rec)
        state["active_probe"] = None

        if correct:
            if certainty == "certain":
                # Propagate mastery up ancestors and stop probing them.
                dag_by_id = {n["concept_id"]: n for n in state.get("dag") or []}
                for ancestor in _ancestor_ids_for(concept_id, dag_by_id):
                    if ancestor in (state.get("skipped_concepts") or []):
                        continue
                    if ancestor not in state.get("inferred_mastered", []):
                        state.setdefault("inferred_mastered", []).append(ancestor)
                        state["skipped_concepts"].append(ancestor)
                        state["dag_mastery"].setdefault(ancestor, 0.9)
                if concept_id not in state["skipped_concepts"]:
                    state["skipped_concepts"].append(concept_id)
            # Remove prerequisites from pending branch if resolved.
            if state.get("branch_queue") and concept_id in state["branch_queue"]:
                state["branch_queue"] = [
                    c for c in state["branch_queue"] if c != concept_id
                ]
        else:
            if certainty in ("certain", "somewhat_sure"):
                dag_by_id = {n["concept_id"]: n for n in state.get("dag") or []}
                prereqs = _prerequisite_ids_for(concept_id, dag_by_id)
                skipped_initial = set(state.get("skipped_concepts") or [])
                attempted = set(state.get("probed_concepts") or [])
                inferred = set(state.get("inferred_mastered") or [])
                new_branch: list[str] = list(state.get("branch_queue") or [])
                for dep in prereqs:
                    if dep in skipped_initial or dep in inferred or dep in attempted:
                        continue
                    if dep not in new_branch:
                        new_branch.append(dep)
                state["branch_queue"] = [
                    dep
                    for dep in new_branch
                    if dep not in skipped_initial
                    and dep not in inferred
                    and dep not in attempted
                ]
        state["history"].append(
            {
                "step_id": step_id,
                "kind": kind,
                "concept_id": concept_id,
                "answer": {
                    "option_index": index,
                    "certainty": certainty,
                    "correct": correct,
                    "score": score,
                },
            }
        )
        next_step = _select_next_step(state, _ir_stub_from_state(state), now_iso)
    elif kind == "feynman":
        text = _parse_feynman_answer(answer)
        state["feynman_done"] = True
        if text is None:
            state.pop("feynman_text", None)
            history_answer: dict[str, Any] = {"skipped": True}
        else:
            state["feynman_text"] = text
            history_answer = {"text": text}
        state["history"].append(
            {
                "step_id": step_id,
                "kind": kind,
                "concept_id": current.get("concept_id"),
                "answer": history_answer,
            }
        )
        next_step = _select_next_step(state, _ir_stub_from_state(state), now_iso)
    else:
        raise ValueError(f"unsupported calibration step kind: {kind!r}")

    if next_step is None:
        state["current_step"] = None
        state["calibrated_at"] = now_iso
        vector = _build_vector(state, now_iso)
        # Persist mastery evidence and misconceptions on completion.
        for rec in state.get("probed") or []:
            cid = rec.get("concept_id")
            if not cid:
                continue
            try:
                update_mastery(
                    graph,
                    user_id,
                    cid,
                    correct=bool(rec.get("correct")),
                    confidence=rec.get("certainty", "somewhat_sure"),
                    kind=rec.get("kind", "probe"),
                    now=now_iso,
                )
            except Exception:  # noqa: BLE001 - one bad concept must not lose calibration
                pass
            if not rec.get("correct") and rec.get("certainty") == "certain":
                try:
                    record_misconception(
                        graph,
                        user_id=user_id,
                        paper_id=state.get("paper_id"),
                        concept_id=cid,
                        text=rec.get("misconception")
                        or f"{rec.get('concept_name') or cid}: high-confidence error",
                        correction=rec.get("explanation") or "",
                        now=now_iso,
                    )
                except Exception:  # noqa: BLE001
                    pass
        summary = _summary_for(state, vector, "completed")
        graph.save_calibration(
            calibration_id,
            paper_id=state.get("paper_id"),
            user_id=user_id,
            status="completed",
            state=state,
            vector=vector,
        )
        return {"done": True, "vector": vector, "summary": summary}

    state["current_step"] = next_step
    graph.save_calibration(
        calibration_id,
        paper_id=state.get("paper_id"),
        user_id=user_id,
        status="in_progress",
        state=state,
        vector=None,
    )
    return {
        "done": False,
        "next_step": next_step,
        "progress": _progress_for(state, next_step),
    }


def _ir_stub_from_state(state: dict[str, Any]) -> dict[str, Any]:
    """Minimal IR-like structure for probe synthesis during answer steps.

    Probes are already synthesized and stored in state, so only structural
    failure modes are needed for optional counterfactual probes.
    """
    return state.get("_ir_stub") or {"paper_id": state.get("paper_id"), "structural": {}}


def quick_override(
    graph: Any,
    ir: dict[str, Any],
    *,
    user_id: str,
    paper_id: str,
    depth_tier: str,
    goal: str | None = None,
    anchor_domains: list[str] | None = None,
    personal_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if depth_tier not in DEPTH_TIERS:
        raise ValueError(
            f"invalid depth_tier: {depth_tier!r}; expected one of {', '.join(DEPTH_TIERS)}"
        )
    resolved_goal = goal or TIER_TO_DEFAULT_GOAL.get(depth_tier, "overview")
    if resolved_goal not in GOALS:
        raise ValueError(f"invalid goal: {resolved_goal!r}; expected one of {', '.join(GOALS)}")
    data = _normalize_ir(ir)
    if not data.get("paper_id"):
        data["paper_id"] = paper_id
    now_iso = _now_iso()
    try:
        mastery_records = graph.list_mastery(user_id)
    except Exception:  # noqa: BLE001
        mastery_records = []
    mastery_map = _mastery_map(mastery_records)
    dag = build_prerequisite_dag(data, mastery_map, now=now_iso)
    skipped = [n["concept_id"] for n in dag if n.get("status") == "mastered"]
    dag_mastery = {
        n["concept_id"]: round(min(1.0, max(0.0, float(n.get("retrievability") or 0.0))), 3)
        for n in dag
        if n.get("status") == "mastered"
    }
    domains: list[str] = []
    raw_domains: list[Any] = list(anchor_domains or [])
    if not raw_domains and isinstance(personal_context, dict):
        for entry in personal_context.get("anchor_domains") or []:
            if isinstance(entry, dict):
                raw_domains.append(entry.get("domain"))
            else:
                raw_domains.append(entry)
    for item in raw_domains:
        text = ir_helpers.normalize_ws(item)
        if text and text not in domains:
            domains.append(text)
    calibration_id = ir_helpers.new_id("cal", 10)
    vector = {
        "goal": resolved_goal,
        "depth_tier": depth_tier,
        "anchor_domains": domains,
        "dag_mastery": dag_mastery,
        "skip_concepts": skipped,
        "ioed_flags": [],
        "misconceptions": [],
        "quick_override": True,
        "calibrated_at": now_iso,
    }
    state: dict[str, Any] = {
        "calibration_id": calibration_id,
        "paper_id": paper_id,
        "user_id": user_id,
        "goal": resolved_goal,
        "depth_tier": depth_tier,
        "anchor_domains": domains,
        "dag": dag,
        "skipped_concepts": skipped,
        "dag_mastery": dag_mastery,
        "ioed_flags": [],
        "misconceptions": [],
        "probed": [],
        "probed_concepts": [],
        "history": [],
        "quick_override": True,
        "estimated_total": 0,
        "max_steps": MAX_STEPS,
        "current_step": None,
        "step_counter": 0,
        "calibrated_at": now_iso,
    }
    graph.save_calibration(
        calibration_id,
        paper_id=paper_id,
        user_id=user_id,
        status="completed",
        state=state,
        vector=vector,
    )
    summary = _summary_for(state, vector, "completed")
    return {
        "done": True,
        "calibration_id": calibration_id,
        "vector": vector,
        "summary": summary,
    }


def latest_calibration(graph: Any, user_id: str, paper_id: str) -> dict[str, Any] | None:
    items = graph.list_calibrations(user_id, paper_id)
    if not items:
        return None
    return items[0]


def latest_vector(graph: Any, user_id: str, paper_id: str) -> dict[str, Any] | None:
    items = graph.list_calibrations(user_id, paper_id)
    for item in items:
        vector = item.get("vector")
        if isinstance(vector, dict) and vector:
            return vector
    return None


__all__ = [
    "CERTAINTY_OPTIONS",
    "GOAL_LABELS",
    "MAX_STEPS",
    "TIER_LABELS",
    "answer_calibration",
    "build_prerequisite_dag",
    "latest_calibration",
    "latest_vector",
    "quick_override",
    "start_calibration",
]
