"""Tests for the deterministic + LLM explainer compiler."""

from __future__ import annotations

import asyncio
import base64
import copy
import html as html_mod
import json
import re
from pathlib import Path

import pytest
from PIL import Image

from app.modules.papers import compiler
from app.modules.papers.compiler import (
    blueprint_text,
    build_blueprint,
    compile_explainer,
    compile_with_qa,
    deterministic_blueprint,
    repair_blueprint,
    sanitize_blueprint,
)
from app.modules.papers.ir import normalize_ir, ungrounded_numbers
from app.modules.papers.llm import PaperModelError
from app.modules.papers.qa import run_fast_qa
from app.modules.papers.settings import ARTIFACT_CSP
from app.modules.papers.storage import PaperPaths


def _make_fixture(tmp_path: Path):
    paths = PaperPaths(tmp_path / "papers")
    paths.ensure()
    crop_rel = "p1/crops/fig1.png"
    crop_path = paths.managed_path(crop_rel)
    crop_path.parent.mkdir(parents=True, exist_ok=True)
    # Small synthetic 800x500 figure crop.
    img = Image.new("RGB", (800, 500), (245, 244, 238))
    for x in range(80, 720):
        for y in range(420 - (x - 80) // 2, 420 - (x - 80) // 2 + 6):
            if 0 <= y < 500:
                img.putpixel((x, y), (0, 114, 178))
    img.save(crop_path, format="PNG")

    raw_ir = {
        "paper_id": "p1",
        "user_id": "u1",
        "metadata": {
            "title": "Feedback Loops in Sparse Credit Assignment",
            "authors": ["Ada Example", "Lin Demo"],
            "abstract": (
                "We study how a feedback loop improves accuracy from 71.2% to 84.5% "
                "on a controlled benchmark. The mechanism reuses a cached signal and "
                "reduces delayed credit error across 3 task families."
            ),
            "year": "2024",
            "venue": "Journal of Example Systems",
            "doi": "10.1000/example.2024.1",
            "arxiv_id": "2401.00001",
        },
        "sections": [
            {
                "id": "sec_intro",
                "title": "Introduction",
                "level": 1,
                "page": 1,
                "blocks": ["b1", "b2"],
            },
            {
                "id": "sec_method",
                "title": "Method",
                "level": 1,
                "page": 2,
                "blocks": ["b3", "b4"],
            },
        ],
        "blocks": [
            {
                "id": "b1",
                "section_id": "sec_intro",
                "page": 1,
                "type": "paragraph",
                "text": (
                    "Sparse feedback makes credit assignment hard. Our feedback loop "
                    "raises accuracy from 71.2% to 84.5% while keeping the amortized "
                    "bottleneck small."
                ),
            },
            {
                "id": "b2",
                "section_id": "sec_intro",
                "page": 1,
                "type": "paragraph",
                "text": (
                    "The paper reports a 13.3 point gain over the baseline under a "
                    "delayed reward schedule. We measure the rate-distortion tradeoff "
                    "between signal reuse and error."
                ),
            },
            {
                "id": "b3",
                "section_id": "sec_method",
                "page": 2,
                "type": "paragraph",
                "text": (
                    "The method updates a shared table after each delayed outcome and "
                    "uses a gain term alpha to scale the correction."
                ),
            },
            {
                "id": "b4",
                "section_id": "sec_method",
                "page": 2,
                "type": "paragraph",
                "text": (
                    "A failure mode appears when the delay grows: the stored signal "
                    "goes stale and the correction overshoots the target."
                ),
            },
        ],
        "figures": [
            {
                "id": "fig1",
                "label": "Figure 1",
                "caption": "Accuracy rises from 71.2% to 84.5% as the feedback gain increases.",
                "crop_relpath": crop_rel,
                "page": 1,
                "section_id": "sec_intro",
                "analysis": {
                    "plot_type": "line",
                    "axis": {"x_label": "Feedback gain", "y_label": "Accuracy"},
                    "series": [{"name": "ours", "values": [71.2, 78.0, 84.5]}],
                    "trend_summary": "Accuracy rises from 71.2% to 84.5% as feedback gain increases.",
                    "uncertainty_notes": "Error bars are small in the reported plot.",
                    "confidence": 0.87,
                },
                "hotspots": [
                    {
                        "id": "hs_gain",
                        "label": "Gain axis",
                        "explanation": "The horizontal axis shows feedback gain.",
                        "bbox_norm": [0.1, 0.72, 0.8, 0.16],
                    },
                    {
                        "id": "hs_peak",
                        "label": "Peak accuracy",
                        "explanation": "The upper right region reaches 84.5% accuracy.",
                        "bbox_norm": [0.62, 0.12, 0.28, 0.2],
                    },
                ],
            }
        ],
        "tables": [
            {
                "id": "tbl1",
                "label": "Table 1",
                "caption": "Ablation of the feedback loop on accuracy.",
                "section_id": "sec_method",
                "units": "accuracy in percent",
                "html": (
                    "<table class='paper-table'><thead><tr><th>Variant</th>"
                    "<th colspan='2'>Accuracy <em>(%)</em></th></tr></thead><tbody>"
                    "<tr><td>Baseline</td><td>71.2</td><td><sup>**</sup></td></tr>"
                    "<tr><td>Ours</td><td><strong>84.5</strong><sup>***</sup></td><td><b>13.3</b></td></tr>"
                    "<tr><td>No loop</td><td><u>72.0</u></td><td><sub>ns</sub></td></tr>"
                    "</tbody></table>"
                ),
                "footnotes": ["Significance stars follow the paper's stated convention."],
                "analysis": {},
            }
        ],
        "equations": [
            {
                "id": "eq1",
                "label": "(1)",
                "raw_latex": r"\mathcal{L} = \alpha \cdot R + \beta \cdot D",
                "context": "The objective combines correction R and delay term D.",
                "terms": ["L", "alpha", "R", "beta", "D"],
                "page": 2,
                "verification": {"notes": "Balanced LaTeX; dimensionless terms."},
            }
        ],
        "symbols": [
            {"symbol": "L", "name": "loss", "role": "objective", "dimension": "dimensionless", "unit": ""},
            {"symbol": "alpha", "name": "feedback gain", "role": "parameter", "dimension": "dimensionless", "unit": ""},
            {"symbol": "R", "name": "correction", "role": "variable", "dimension": "accuracy points", "unit": "%"},
            {"symbol": "beta", "name": "delay weight", "role": "parameter", "dimension": "dimensionless", "unit": ""},
            {"symbol": "D", "name": "delay", "role": "variable", "dimension": "steps", "unit": ""},
        ],
        "references": [
            {"id": "ref1", "label": "[1]", "raw": "Example et al. Feedback loops, 2024."},
            {"id": "ref2", "label": "[2]", "raw": "Demo et al. Sparse credit, 2024."},
        ],
        "rhetorical_units": [
            {
                "id": "ru1",
                "type": "claim",
                "text": "The feedback loop raises accuracy from 71.2% to 84.5%.",
                "quote": "raises accuracy from 71.2% to 84.5%",
                "scope_conditions": ["controlled benchmark"],
            }
        ],
        "structural": {
            "solvent": {
                "background": "Sparse and delayed feedback makes credit assignment difficult.",
                "purpose": "A feedback loop with signal reuse improves accuracy from 71.2% to 84.5%.",
                "mechanism": "A shared table is updated after delayed outcomes and scaled by a gain term.",
                "findings": "The gain rises accuracy but stale signals create a failure mode under long delays.",
            },
            "abstract_ladder": {
                "eli12": "A feedback loop helps a learner learn from delayed results.",
                "first_principles": "Delayed credit is corrected by reusing a shared signal with a gain.",
                "practitioner": "Update a shared table after delayed outcomes and tune the gain.",
                "critic": "Check scope conditions and stale-signal failure modes under long delays.",
            },
            "mechanism_summary": "A feedback loop reuses a shared signal to correct delayed credit.",
            "mechanism_tags": ["feedback_loop", "rate_distortion_tradeoff"],
            "causal_triples": [
                {"cause": "feedback gain", "effect": "accuracy"},
                {"cause": "delay", "effect": "stale signal"},
            ],
            "state_variables": ["feedback gain", "delay", "stored signal"],
            "causal_dynamics": "Higher gain raises accuracy until delayed signals become stale.",
            "failure_modes": ["Stale stored signals overshoot the target when the delay grows."],
            "domain_tags": ["machine learning", "systems"],
            "prerequisites": [
                {
                    "id": "pre1",
                    "name": "Credit assignment",
                    "description": "Attributing an outcome to earlier decisions.",
                    "difficulty": 2,
                    "importance": 5,
                    "depends_on": [],
                    "probe": {
                        "question": "What does credit assignment do?",
                        "scenario": "A delayed reward follows several actions.",
                        "options": [
                            "It links outcomes to the actions that helped produce them.",
                            "It removes all feedback from the system.",
                            "It only counts publication dates.",
                        ],
                        "correct_index": 0,
                        "explanation": "Credit assignment links outcomes to contributing earlier actions.",
                        "counterfactual": "Without it, delayed feedback cannot guide earlier steps.",
                    },
                },
                {
                    "id": "pre2",
                    "name": "Feedback loop",
                    "description": "A loop that uses output to adjust the next step.",
                    "difficulty": 2,
                    "importance": 4,
                    "depends_on": ["concept:credit-assignment"],
                    "probe": {
                        "question": "Which statement describes a feedback loop?",
                        "options": [
                            "Output feeds back to adjust the next step.",
                            "Output is ignored forever.",
                            "The loop only runs after publication.",
                        ],
                        "correct_index": 0,
                        "explanation": "A feedback loop feeds output back into the process.",
                    },
                },
                {
                    "id": "pre3",
                    "name": "Rate-distortion tradeoff",
                    "description": "Compressing a signal trades fidelity for size.",
                    "difficulty": 3,
                    "importance": 3,
                    "probe": {
                        "question": "What does a rate-distortion tradeoff compare?",
                        "options": [
                            "Compression rate against reconstruction error.",
                            "Author count against page count.",
                            "Font size against citation style.",
                        ],
                        "correct_index": 0,
                        "explanation": "It balances compressed rate and distortion.",
                    },
                },
            ],
        },
    }
    ir = normalize_ir(raw_ir)
    calibration = {
        "vector": {
            "depth_tier": "first_principles",
            "goal": "first_principles",
            "anchor_domains": [
                {"domain": "marine_biology", "label": "Marine Biology", "weight": 1.0}
            ],
            "confidence": {"depth_tier": "certain", "goal": "somewhat_sure"},
        },
        "status": "complete",
    }
    personal_context = {
        "anchor_domains": [
            {"domain": "marine_biology", "label": "Marine Biology", "weight": 1.0, "source": "profile"}
        ],
        "familiar_concepts": ["feedback"],
        "interests": ["coral reefs"],
        "lesson_snippets": [
            {"text": "My tide-pool lesson explained feedback loops in coral reefs.", "source": "lesson", "visibility": "private_user"}
        ],
        "journal_included": False,
        "private_user_only": True,
    }
    analogies = [
        {
            "analogy_id": "analogy_1",
            "title": "Thermostat feedback as a lens on the paper",
            "source_domain": "Marine Biology",
            "target_domain": "machine learning",
            "structural_mapping": [
                {"source_role": "Coral reef temperature sensor", "paper_mechanism": "Stored signal", "shared_invariant": "Measures a gap to a target"},
                {"source_role": "Tidal current", "paper_mechanism": "Delayed outcome", "shared_invariant": "Introduces delay"},
            ],
            "disanalogies": [
                "Coral reefs are physical ecosystems, not learned tables.",
                "The analogy ignores the paper's exact gain term.",
            ],
            "formal_escape_hatch": r"The mapping stops at \mathcal{L} = \alpha \cdot R + \beta \cdot D.",
            "schema_label": "schema:feedback-loop",
            "schema_summary": "Output feeds back to adjust the next correction.",
            "transfer_prompt": "Where does this loop appear in another domain?",
            "confidence": 0.8,
            "source": "test",
        }
    ]
    return paths, ir, calibration, personal_context, analogies


class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    async def complete_json(self, prompt, *, system=None, **kwargs):
        self.calls += 1
        value = self.responses.pop(0) if self.responses else self.responses  # noqa: F841
        if callable(value):
            value = value(prompt)
        if isinstance(value, Exception):
            raise value
        return value


class CachedFakeLLM:
    def __init__(self, response):
        self.response = response
        self.cached_calls = []
        self.complete_calls = 0

    async def complete_json(self, prompt, **kwargs):
        self.complete_calls += 1
        return self.response

    async def cached_json(self, prompt, **kwargs):
        self.cached_calls.append(kwargs)
        return self.response


def test_deterministic_blueprint_schema_and_grounding(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)

    required = {
        "title", "subtitle", "one_sentence", "tiers", "sections", "equation_dissections",
        "figure_overlays", "simulations", "poe_gates", "analogy_cards", "isomorphism_radar",
        "micro_experiments", "glossary", "quiz", "source_refs",
    }
    assert required <= set(bp.keys())
    assert bp["title"] == "Feedback Loops in Sparse Credit Assignment"
    assert set(bp["tiers"].keys()) == {"eli12", "first_principles", "practitioner", "critic"}
    for tier in bp["tiers"].values():
        assert tier["summary"]
    assert len(bp["sections"]) >= 1
    assert all("body_md" in s and s["body_md"] for s in bp["sections"])

    assert len(bp["equation_dissections"]) == 1
    diss = bp["equation_dissections"][0]
    assert diss["equation_id"] == "eq1"
    assert diss["steps"] and diss["term_notes"] and "alpha" in diss["units"]

    assert len(bp["figure_overlays"]) == 1
    overlay = bp["figure_overlays"][0]
    assert overlay["figure_id"] == "fig1"
    assert len(overlay["hotspots"]) == 2
    assert overlay["bespoke"]["label"] == "Illustrative model"

    assert len(bp["simulations"]) >= 1
    assert bp["simulations"][0]["kind"] == "slider_plot"
    assert any(s["kind"] == "dag" for s in bp["simulations"])

    assert len(bp["poe_gates"]) >= 1
    gate = bp["poe_gates"][0]
    assert gate["figure_id"] == "fig1"
    assert len(gate["options"]) >= 2
    assert any(s.get("poe_id") == gate["id"] for s in bp["sections"])

    assert len(bp["analogy_cards"]) >= 1
    card = bp["analogy_cards"][0]
    assert len(card["disanalogies"]) >= 2
    assert card["formal_escape_hatch"]
    assert len(card["structural_mapping"]) >= 1

    radar = bp["isomorphism_radar"]
    assert radar["schema_tag"] and len(radar["twins"]) >= 2 and radar["transfer_prompt"]

    assert len(bp["micro_experiments"]) >= 1
    assert len(bp["glossary"]) >= 4
    assert any(g["symbol"] == "alpha" for g in bp["glossary"])
    assert len(bp["quiz"]) == 3
    assert bp["quiz"][0]["options"][0].startswith("It links outcomes")
    assert len(bp["source_refs"]) == 2

    # Grounding invariant for the deterministic scaffold.
    assert ungrounded_numbers(blueprint_text(bp), ir) == []
    assert "Reading confidence" not in json.dumps(bp)
    assert "Reading confidence" not in blueprint_text(bp)
    # Deterministic across calls.
    assert json.dumps(bp, sort_keys=True) == json.dumps(
        deterministic_blueprint(ir, calibration, personal_context, analogies), sort_keys=True
    )


def test_deterministic_blueprint_fallbacks_without_figures_or_analogies(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bare = normalize_ir({"paper_id": "bare", "metadata": {"title": "Bare Paper"}})
    bp = deterministic_blueprint(bare, {}, {}, [])
    assert bp["sections"] and bp["tiers"]["eli12"]["summary"]
    assert len(bp["analogy_cards"]) >= 1
    assert len(bp["analogy_cards"][0]["disanalogies"]) >= 2
    assert len(bp["micro_experiments"]) >= 1
    assert len(bp["quiz"]) >= 1
    assert bp["poe_gates"] == []
    assert ungrounded_numbers(blueprint_text(bp), bare) == []


def test_build_blueprint_merges_llm_fields_and_cache(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    base = deterministic_blueprint(ir, calibration, personal_context, analogies)
    llm_partial = {
        "title": "LLM Improved Title",
        "one_sentence": "A feedback loop raises accuracy from 71.2% to 84.5% under delay.",
        "tiers": {"eli12": {"summary": "A plain-language LLM summary of loops."}},
        "sections": [
            {
                "id": "sec_intro",
                "title": "Opening",
                "tier_focus": "eli12",
                "body_md": "LLM prose about 71.2% and 84.5%.",
            }
        ],
        "analogy_cards": [
            {
                "analogy_id": "analogy_llm",
                "title": "LLM analogy",
                "source_domain": "Ecology",
                "target_domain": "machine learning",
                "structural_mapping": [
                    {"source_role": "Predator", "paper_mechanism": "Feedback", "shared_invariant": "Adjustment"}
                ],
                "disanalogies": ["Only one supplied."],
                "schema_label": "schema:feedback-loop",
            }
        ],
        "isomorphism_radar": {
            "schema_tag": "schema:feedback-loop",
            "twins": [
                {"domain": "Ecology", "example": "Predator cycle", "structure": "Feedback"},
                {"domain": "Control", "example": "Thermostat", "structure": "Set point"},
            ],
        },
    }
    llm = CachedFakeLLM(llm_partial)
    bp = asyncio.run(
        build_blueprint(
            ir,
            calibration,
            personal_context,
            analogies,
            llm,
            cache=object(),
            paper_id="p1",
        )
    )
    assert llm.cached_calls, "cached_json should be used when cache and paper_id are supplied"
    assert llm.complete_calls == 0
    # The paper's real title is preserved verbatim; framing goes in subtitle.
    assert bp["title"] == "Feedback Loops in Sparse Credit Assignment"
    assert bp["one_sentence"].startswith("A feedback loop")
    assert bp["tiers"]["eli12"]["summary"].startswith("A plain-language")
    assert bp["tiers"]["critic"]["summary"] == base["tiers"]["critic"]["summary"]
    assert bp["sections"][0]["title"] == "Opening"
    assert bp["sections"][0]["body_md"].startswith("LLM prose")
    # Missing deterministic fields filled in.
    assert bp["equation_dissections"] and bp["figure_overlays"] and bp["simulations"]
    assert bp["poe_gates"] and bp["micro_experiments"] and bp["quiz"] and bp["glossary"]
    # Missing section references repaired.
    all_fig_refs = {fid for s in bp["sections"] for fid in s["figure_ids"]}
    assert "fig1" in all_fig_refs
    # Analogy card filled disanalogies + escape hatch.
    card = bp["analogy_cards"][0]
    assert card["title"] == "LLM analogy"
    assert len(card["disanalogies"]) >= 2
    assert card["formal_escape_hatch"]


def test_build_blueprint_invalid_structure_falls_back_and_auth_propagates(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bad = FakeLLM([{"unrelated": "value"}])
    bp_bad = asyncio.run(build_blueprint(ir, calibration, personal_context, analogies, bad))
    assert bp_bad["title"] == "Feedback Loops in Sparse Credit Assignment"
    assert bp_bad.get("_warnings")

    invalid_json = FakeLLM([PaperModelError("invalid_json", "bad json")])
    bp_invalid = asyncio.run(build_blueprint(ir, calibration, personal_context, analogies, invalid_json))
    assert bp_invalid["title"] == ir["metadata"]["title"]
    assert bp_invalid.get("_warnings")

    auth = FakeLLM([PaperModelError("provider_auth", "expired key")])
    with pytest.raises(PaperModelError) as excinfo:
        asyncio.run(build_blueprint(ir, calibration, personal_context, analogies, auth))
    assert excinfo.value.code == "provider_auth"

    # llm=None -> deterministic gracefully
    bp_none = asyncio.run(build_blueprint(ir, calibration, personal_context, analogies, None))
    assert bp_none["title"] == ir["metadata"]["title"]


def test_repair_blueprint_strips_ungrounded_numbers_deterministically(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bp["sections"][0]["body_md"] += (
        " In an invented trial accuracy jumped to 97.3% across 1234 samples in 2099."
    )
    bp["title"] = "Accuracy 97.3% on 1234 samples"
    ungrounded = ungrounded_numbers(blueprint_text(bp), ir)
    assert "97.3" in ungrounded and "1234" in ungrounded

    repaired = asyncio.run(repair_blueprint(bp, ungrounded, ir, None))
    assert ungrounded_numbers(blueprint_text(repaired), ir) == []
    assert "97.3" not in blueprint_text(repaired)
    assert "1234" not in blueprint_text(repaired)
    # Grounded numbers remain.
    assert "84.5" in blueprint_text(repaired)
    # Blueprint ids untouched.
    assert [s["id"] for s in repaired["sections"]] == [s["id"] for s in bp["sections"]]


def test_repair_blueprint_uses_llm_rewrite_and_falls_back(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bp["one_sentence"] = "Accuracy jumped to 97.3% in the invented study."
    fixed = json.loads(json.dumps(bp))
    fixed["one_sentence"] = "A feedback loop raises accuracy from 71.2% to 84.5%."
    llm = FakeLLM([fixed])
    repaired = asyncio.run(repair_blueprint(bp, ["97.3"], ir, llm))
    assert llm.calls == 1
    assert "97.3" not in blueprint_text(repaired)
    assert "84.5" in repaired["one_sentence"]
    assert ungrounded_numbers(blueprint_text(repaired), ir) == []

    bp2 = json.loads(json.dumps(bp))
    bp2["title"] = "Invented 97.3% claim"
    llm_bad = FakeLLM([ValueError("model unavailable")])
    repaired2 = asyncio.run(repair_blueprint(bp2, ["97.3"], ir, llm_bad))
    assert ungrounded_numbers(blueprint_text(repaired2), ir) == []
    assert "97.3" not in blueprint_text(repaired2)


def test_sanitize_blueprint_removes_personal_references(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    # source_domain is non-narrative metadata skipped by blueprint_text, while mapping text is narrative.
    assert "Marine Biology" in json.dumps(bp)
    assert "Marine Biology" not in blueprint_text(bp)
    assert "Coral reef" in blueprint_text(bp)
    sanitized = sanitize_blueprint(bp, personal_context)
    dump = json.dumps(sanitized)
    text = blueprint_text(sanitized)
    assert "Marine Biology" not in dump
    assert "marine_biology" not in dump.lower()
    assert "tide-pool" not in dump
    assert "coral reefs" not in text.lower()
    assert sanitized["title"] == bp["title"]
    assert sanitized["analogy_cards"]


def test_compile_explainer_artifact_offline_features_and_xss(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    # Inject XSS payloads into the IR title/block and blueprint.
    ir["metadata"]["title"] = "Safe Title <script>alert('xss')</script> <img src=x onerror=alert(1)>"
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bp["sections"][0]["body_md"] += "\n\n<script>window.__pwned=1</script>"
    bp["title"] = ir["metadata"]["title"]

    out = compile_explainer(
        ir,
        calibration,
        bp,
        analogies,
        paths,
        paper_id="p1",
        explainer_id="ex1",
    )
    html = out["html"]
    assert out["size_bytes"] == len(html.encode("utf-8"))
    assert html.startswith("<!doctype html>")
    assert f'<meta http-equiv="Content-Security-Policy" content="{ARTIFACT_CSP}">' in html

    # Vendored offline stack inlined.
    assert "katex" in html.lower()
    assert "data:font/woff2;base64," in html
    assert "@font-face" in html
    assert "Chart.js" in html and "new window.Chart" in html
    assert "dagre" in html.lower()
    assert "panzoom" in html.lower()
    assert "Illustrative model" in html
    assert ("data:image/webp;base64," in html) or ("data:image/jpeg;base64," in html)

    # Bridge protocol + all outbound/inbound message types.
    for token in (
        "papers.v1",
        "postMessage",
        "READY",
        "INIT_STATE",
        "SET_ZOOM_TIER",
        "HIGHLIGHT_NODE",
        "EXPLAIN_SELECTION",
        "CONFUSION_SIGNAL",
        "QUIZ_ANSWER",
        "SAVE_INSIGHT",
        "MICRO_EXP_RESULT",
        "ANALOGY_FEEDBACK",
        "POE_ANSWER",
    ):
        assert token in html, token
    assert "window.parent !== window" in html

    # Four tiers, POE, quiz, micro-experiments, tables, analogy card, radar.
    for label in ("ELI12", "First Principles", "Practitioner", "Frontier Critic"):
        assert label in html
    assert html.count("data-tier-panel=") == 4
    assert "Predict–Observe–Explain" in html
    assert "data-poe-reveal disabled" in html
    assert "Reveal result" in html
    assert "data-quiz-check disabled" in html
    assert "Somewhat sure" in html
    assert "Apply preset" in html
    assert "micro-slider" in html
    assert "Reading confidence" not in html
    assert "Anchor Role" in html and "Paper Mechanism" in html and "Shared Invariant" in html
    assert "Where This Analogy Breaks" in html
    assert "Formal Escape Hatch" in html
    assert "Explains it!" in html and "Didn't land" in html
    assert "Isomorphism Radar" in html and "Save insight" in html
    assert "Δ vs baseline" in html
    assert "<table" in html and "colspan=" in html and "<sup>**</sup>" in html
    assert "data-term=" in html and "alpha" in html
    assert "Explain selection" in html and "Still confused" in html
    assert 'data-personal="true"' in html
    assert '<meta name="papers-personal" content="included">' in html
    assert "Marine Biology" in html

    # XSS escaped: no raw script payloads or event handlers.
    assert "<script>alert('xss')</script>" not in html
    assert "<img src=x onerror=alert(1)>" not in html
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in html

    # No external URLs except the whitelisted XML namespace constants.
    stripped = html
    for ns in (
        "http://www.w3.org/2000/svg",
        "http://www.w3.org/1998/Math/MathML",
        "http://www.w3.org/1999/xlink",
        "http://www.w3.org/1999/xhtml",
        "http://www.w3.org/XML/1998/namespace",
    ):
        stripped = stripped.replace(ns, "")
    assert "https://" not in stripped
    assert "http://" not in stripped

    qa_report = run_fast_qa(html, ir, blueprint=bp)
    assert qa_report["ok"] is True, qa_report["errors"]
    assert qa_report["checks"]["csp"]["ok"] is True
    assert qa_report["checks"]["numeric_grounding"]["ok"] is True
    assert qa_report["checks"]["image_integrity"]["ok"] is True
    assert qa_report["checks"]["postmessage_bridge"]["ok"] is True

    # Deterministic artifact for identical inputs.
    out2 = compile_explainer(ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1")
    assert out2["html"] == html


def test_compile_explainer_strip_personal_variant(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    out = compile_explainer(
        ir,
        calibration,
        bp,
        analogies,
        paths,
        paper_id="p1",
        explainer_id="ex1",
        strip_personal=True,
        personal_context=personal_context,
    )
    html = out["html"]
    assert 'data-personal="false"' in html
    assert '<meta name="papers-personal" content="stripped">' in html
    lower = html.lower()
    assert "marine biology" not in lower
    assert "marine_biology" not in lower
    assert "tide-pool" not in lower
    assert "coral reefs" not in lower
    # Still a complete artifact.
    assert "Anchor Role" in html and "Formal Escape Hatch" in html
    assert "Predict–Observe–Explain" in html
    assert "data-tier-panel=" in html
    qa_report = run_fast_qa(html, ir, blueprint=sanitize_blueprint(bp, personal_context))
    assert qa_report["ok"] is True, qa_report["errors"]


def test_compile_with_qa_deterministic_and_public_variant(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    result = asyncio.run(
        compile_with_qa(
            ir,
            calibration,
            personal_context,
            analogies,
            None,
            paths,
            paper_id="p1",
            explainer_id="ex1",
        )
    )
    assert result["qa_report"]["ok"] is True, result["qa_report"]
    assert result["qa_report"]["public_ok"] is True
    assert result["html"] and result["public_html"]
    assert "Reading confidence" not in result["html"]
    assert "Reading confidence" not in result["public_html"]
    assert "Marine Biology" in result["html"]
    assert "Marine Biology" not in result["public_html"]
    assert "tide-pool" not in result["public_html"].lower()
    assert 'data-personal="false"' in result["public_html"]
    assert 'data-personal="true"' in result["html"]
    assert ungrounded_numbers(blueprint_text(result["blueprint"]), ir) == []
    assert run_fast_qa(result["html"], ir, blueprint=result["blueprint"])["ok"] is True
    assert run_fast_qa(result["public_html"], ir)["ok"] is True


def test_compile_with_qa_repairs_ungrounded_llm_blueprint(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bad = json.loads(json.dumps(bp))
    bad["one_sentence"] = "Accuracy jumped to 97.3% on 1234 invented samples."
    bad["sections"][0]["body_md"] += " An ungrounded 88.8% claim appears here."
    good = json.loads(json.dumps(bp))
    good["one_sentence"] = "A feedback loop raises accuracy from 71.2% to 84.5%."
    llm = FakeLLM([bad, good])
    result = asyncio.run(
        compile_with_qa(
            ir,
            calibration,
            personal_context,
            analogies,
            llm,
            paths,
            paper_id="p1",
            explainer_id="ex1",
        )
    )
    assert result["qa_report"]["ok"] is True, result["qa_report"]["errors"]
    from app.modules.papers.qa import _visible_text

    visible = _visible_text(result["html"])
    assert "97.3" not in visible
    assert "88.8" not in visible
    assert "Accuracy jumped" not in visible
    assert "97.3" not in blueprint_text(result["blueprint"])
    assert ungrounded_numbers(blueprint_text(result["blueprint"]), ir) == []
    assert llm.calls >= 2


def test_compile_with_qa_repairs_when_llm_returns_junk(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bad = json.loads(json.dumps(bp))
    bad["one_sentence"] = "Accuracy jumped to 97.3% on 1234 invented samples."
    llm = FakeLLM([bad, {"not": "a repair"}])
    result = asyncio.run(
        compile_with_qa(
            ir,
            calibration,
            personal_context,
            analogies,
            llm,
            paths,
            paper_id="p1",
            explainer_id="ex1",
        )
    )
    assert result["qa_report"]["ok"] is True, result["qa_report"]["errors"]
    from app.modules.papers.qa import _visible_text

    visible = _visible_text(result["html"])
    assert "97.3" not in visible
    assert "1234" not in visible
    assert ungrounded_numbers(blueprint_text(result["blueprint"]), ir) == []


def test_compile_explainer_handles_missing_crop_gracefully(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    ir["figures"][0]["crop_relpath"] = "p1/crops/does-not-exist.png"
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    assert any("crop" in w.lower() or "missing" in w.lower() for w in out["warnings"])
    assert "figure-placeholder" in out["html"]
    report = run_fast_qa(out["html"], ir, blueprint=bp)
    assert report["ok"] is True, report["errors"]


def test_embedded_image_decodes_to_webp_or_jpeg(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    import re

    match = re.search(r"data:image/(webp|jpeg);base64,([A-Za-z0-9+/=]+)", out["html"])
    assert match
    data = base64.b64decode(match.group(2))
    if match.group(1) == "webp":
        assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    else:
        assert data[:2] == b"\xff\xd8"
    assert len(data) < 350_000


def test_coerce_sim_fills_empty_points_by_kind(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    llm = CachedFakeLLM(
        {
            "simulations": [
                {
                    "id": "sim_scale",
                    "title": "Softmax saturation vs scaling",
                    "kind": "slider_plot",
                    "params": [{"id": "d_k", "label": "d_k", "min": 1, "max": 512, "step": 1, "default": 64}],
                    "points": [],
                },
                {
                    "id": "sim_mask",
                    "title": "Causal mask before softmax",
                    "kind": "matrix",
                    "expression": "mask(i,j) = 0 if j <= i else -inf",
                    "params": [{"id": "n", "label": "sequence length", "min": 2, "max": 12, "step": 1, "default": 6}],
                    "points": [],
                },
                {
                    "id": "sim_causal_line",
                    "title": "Causal Mask Before Softmax",
                    "kind": "slider_plot",
                    "formula": "softmax(masked_scores)",
                    "params": [{"id": "position", "label": "query position", "min": 1, "max": 8, "step": 1, "default": 4}],
                    "points": [{"x": 0, "y": 0.1}, {"x": 1, "y": 0.9}],
                },
                {"id": "sim_empty_dag", "title": "Empty DAG", "kind": "dag", "points": [], "edges": []},
            ]
        }
    )
    bp = asyncio.run(
        build_blueprint(ir, calibration, personal_context, analogies, llm, cache=object(), paper_id="p1")
    )
    sims = {s["id"]: s for s in bp["simulations"]}
    assert len(sims["sim_scale"]["points"]) >= 2
    assert all(isinstance(p.get("x"), (int, float)) and isinstance(p.get("y"), (int, float)) for p in sims["sim_scale"]["points"])
    assert sims["sim_mask"]["points"]
    assert all(isinstance(p.get("value"), (int, float)) for p in sims["sim_mask"]["points"])
    assert sims["sim_causal_line"]["kind"] == "matrix"
    assert sims["sim_causal_line"]["points"]
    assert sims["sim_causal_line"]["params"][0]["id"] == "n"
    assert sims["sim_causal_line"]["params"][0]["label"] == "sequence length"
    assert sims["sim_causal_line"]["params"][0]["min"] == 2.0
    assert sims["sim_empty_dag"]["points"] and sims["sim_empty_dag"]["edges"]
    # LLM-specific simulations replace the generic per-figure explore stubs.
    assert not any(str(s.get("id", "")).startswith("sim_fig-") for s in bp["simulations"])


def test_llm_poe_gates_replace_base_and_render_all_in_section(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    base = deterministic_blueprint(ir, calibration, personal_context, analogies)
    section_with_fig = next(s["id"] for s in base["sections"] if "fig1" in s["figure_ids"])
    llm = CachedFakeLLM(
        {
            "poe_gates": [
                {
                    "id": "gate_a",
                    "figure_id": "fig1",
                    "section_id": section_with_fig,
                    "prompt": "Why does the gain matter?",
                    "options": ["It scales the correction", "It removes delay"],
                    "correct_index": 0,
                    "reveal": "Gain scales the correction.",
                },
                {
                    "id": "gate_b",
                    "figure_id": "fig1",
                    "section_id": "overview",
                    "prompt": "What breaks under long delay?",
                    "options": ["The stored signal goes stale", "Accuracy rises forever"],
                    "correct_index": 0,
                    "reveal": "Stored signals go stale.",
                },
            ],
            "micro_experiments": [
                {"id": "me_llm", "title": "LLM check", "prompt": "Try it.", "what_to_watch": "Watch the gain.", "preset": {"gain": 0.2}}
            ],
        }
    )
    bp = asyncio.run(
        build_blueprint(ir, calibration, personal_context, analogies, llm, cache=object(), paper_id="p1")
    )
    assert [g["id"] for g in bp["poe_gates"]] == ["gate_a", "gate_b"]
    assert all(g["section_id"] == section_with_fig for g in bp["poe_gates"])
    sec = next(s for s in bp["sections"] if s["id"] == section_with_fig)
    assert sec["poe_id"] == "gate_a"
    # Micro experiments use the LLM-provided title and keep the preset.
    assert bp["micro_experiments"][0]["title"] == "LLM check"
    assert bp["micro_experiments"][0]["preset"] == {"gain": 0.2}

    out = compile_explainer(ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1")
    html = out["html"]
    assert "Why does the gain matter?" in html
    assert "What breaks under long delay?" in html
    assert "Before revealing Figure" not in html
    assert html.count('class="poe-gate"') == 2
    assert '<div class="micro-watch"><strong>What to watch:</strong>' in html
    assert '<p class="micro-watch">' not in html
    assert 'data-table-hint hidden' in html
    assert "Numeric rows gain a computed delta column" not in html


def test_micro_param_spec_matches_experiment_semantics():
    spec = compiler._micro_param_spec(
        {
            "title": "Ablate Head Count h",
            "prompt": "Compare h=1 against h=8 with d_k=d_v=64 and d_model=512.",
            "what_to_watch": "Multi-head allows joint attention.",
            "preset": {"gain": 0.2},
        }
    )
    assert spec["label"] == "Head count (h)"
    assert spec["min"] == 1.0 and spec["max"] == 12.0 and spec["step"] == 1.0
    assert spec["preset_value"] == 1.0

    scaling = compiler._micro_param_spec(
        {
            "title": "Remove the 1/sqrt(d_k) Scaling",
            "prompt": "Implement equation 1 with and without the factor.",
            "preset": {"gain": 0.0},
        }
    )
    assert scaling["label"] == "Scaling strength"
    assert scaling["preset_value"] == 0.0

    mask = compiler._micro_param_spec(
        {
            "title": "Apply Causal Mask Before Softmax",
            "prompt": "Set future-position scores to -infinity before softmax.",
            "preset": {"gain": 0.2},
        }
    )
    assert mask["label"] == "Causal mask strength"

    reading = compiler._micro_param_spec(
        {
            "title": "Read the degradation off Figure 1",
            "prompt": "Look at both panels of Figure 1. Which curve is on top?",
            "preset": {"gain": 0.0},
        }
    )
    assert reading["label"] == "Mechanism strength"
    assert "Reading confidence" not in json.dumps(reading)

    decomposition = compiler._micro_param_spec(
        {
            "title": "Multi-Head Decomposition",
            "prompt": "Implement h heads with d_k=d_model/h and compare total parameter count to a single head.",
            "preset": {"gain": 0.2},
        }
    )
    assert decomposition["label"] == "Head count (h)"
    assert decomposition["preset_value"] == 1.0

    positional = compiler._micro_param_spec(
        {
            "title": "Positional Encoding",
            "prompt": "Add sinusoidal positional encodings of different frequencies to embeddings.",
            "preset": {"gain": 0.2},
        }
    )
    assert positional["label"] == "Encoding strength"


def test_equation_terms_filtered_to_glossary_and_redundant_steps_dropped(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    ir["equations"][0]["terms"].append("BADTOKEN")
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    diss = bp["equation_dissections"][0]
    diss["term_notes"]["BROKEN"] = "A term appearing in the paper's stated expression."
    diss["units"]["BROKEN"] = "mystery"
    diss["steps"].extend(
        [
            "Read the stated expression: $x$",
            "Identify the linked terms: alpha, BADTOKEN.",
            "alpha: feedback gain — parameter",
        ]
    )
    out = compile_explainer(ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1")
    html = out["html"]
    assert 'data-term="alpha"' in html
    assert 'data-term="BROKEN"' not in html
    assert 'data-term="BADTOKEN"' not in html
    assert "Read the stated expression:" not in html
    assert "Identify the linked terms:" not in html
    assert "alpha: feedback gain — parameter" not in html
    assert "No glossary entry was supplied" not in html
    assert "feedback gain — parameter" not in html
    assert (
        "<p>Tunable parameter in the paper's formulation.</p> "
        '<span class="dimension-badge">[dimensionless]</span>'
    ) in html
    assert "payload.depthTier" in html


def test_non_narrative_keys_hex_ids_and_backslash_prose(tmp_path):
    _, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    analogies[0]["source"] = "analogy:0248ccaf1e77"
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    card = bp["analogy_cards"][0]
    assert card["source"] == "deterministic"
    # Backslash prose outside math must not turn numbers into "0"; hex IDs stay untouched.
    txt = r"We used Adam with \beta_{1}=0.9 and ref analogy:0248ccaf1e77 plus 97.3."
    cleaned = compiler._replace_ungrounded_in_string(txt, ir)
    assert "analogy:0248ccaf1e77" in cleaned
    assert r"\beta_{1}=0.9" in cleaned
    assert r"\beta_{1}=a stated value" not in cleaned
    assert "97.3" not in cleaned


def test_compile_explainer_keeps_ungrounded_prose_and_warns(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bp["sections"][0]["body_md"] += r" Optimizer uses \beta_{1}=0.98 and 97.3%."
    out = compile_explainer(ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1")
    assert "a stated value" not in out["html"]
    assert "a stated share" not in out["html"]
    assert r"\beta_{1}=0.98" in out["html"]
    assert any("ungrounded" in w.lower() for w in out["warnings"])


def test_sanitize_text_word_boundaries_and_stopwords():
    pc = {"anchor_domains": ["net", "work"], "interests": ["networked systems", "art", "bio"]}
    patterns = compiler._personal_patterns(pc)
    assert compiler._sanitize_text("A neural network works well with art.", patterns) == "A neural network works well with art."
    assert "general topic" in compiler._sanitize_text("Applied to networked systems.", patterns)


def test_condense_ir_preserves_bbox_hotspots_refs_and_tables(tmp_path):
    _, ir, _, _, _ = _make_fixture(tmp_path)
    ir["figures"][0]["hotspots"].extend(
        [
            {"id": "hs_3", "label": "Region 3", "explanation": "Third", "bbox_norm": [0.1, 0.2, 0.3, 0.4]},
            {"id": "hs_4", "label": "Region 4", "explanation": "Fourth", "bbox_norm": [0.4, 0.2, 0.6, 0.5]},
        ]
    )
    cond = compiler._condense_ir(ir)
    assert len(cond["figures"][0]["hotspots"]) == 4
    assert all("bbox_norm" in h for h in cond["figures"][0]["hotspots"])
    assert cond["tables"][0]["headers"]
    assert cond["tables"][0]["row_count"] >= 3
    assert cond["references"]


def test_vlm_hotspots_readonly_single_owner_sections_and_no_template_filler(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    base = deterministic_blueprint(ir, calibration, personal_context, analogies)
    orig_hs = base["figure_overlays"][0]["hotspots"][0]
    llm = CachedFakeLLM(
        {
            "figure_overlays": [
                {
                    "figure_id": "fig1",
                    "title": "A very long caption paragraph. " * 6,
                    "hotspots": [
                        {
                            "id": orig_hs["id"],
                            "label": "Updated gain axis",
                            "explanation": "LLM explanation.",
                            "x": 0.99,
                            "y": 0.99,
                            "w": 0.01,
                            "h": 0.01,
                        }
                    ],
                }
            ],
            "micro_experiments": [
                {"id": "me_llm_1", "title": "M1", "prompt": "P1", "what_to_watch": "W1"},
            ],
            "quiz": [
                {"id": "q_1", "question": "Q1?", "options": ["A", "B"], "correct_index": 0},
                {"id": "q_2", "question": "Q2?", "options": ["A", "B"], "correct_index": 0},
                {"id": "q_3", "question": "Q3?", "options": ["A", "B"], "correct_index": 0},
            ],
            "simulations": [
                {"id": "sim_custom", "title": "Softmax scaling", "kind": "slider_plot", "params": [{"id": "d_k", "min": 1, "max": 64, "step": 1, "default": 16}]},
            ],
            "sections": [
                {"id": "sec_a", "title": "A", "body_md": "Body A", "figure_ids": ["fig1"], "equation_ids": ["eq1"], "micro_experiment_ids": ["me_llm_1"], "quiz_ids": []},
                {"id": "sec_b", "title": "B", "body_md": "Body B", "figure_ids": ["fig1"], "equation_ids": ["eq1"], "micro_experiment_ids": [], "quiz_ids": ["q_1", "q_2", "q_3"]},
            ],
        }
    )
    bp = asyncio.run(build_blueprint(ir, calibration, personal_context, analogies, llm, cache=object(), paper_id="p1"))
    assert bp["_blueprint_source"] == "llm"
    assert bp["_merged"] is True
    # VLM coords protected as read-only & matched by ID
    hs = next(h for h in bp["figure_overlays"][0]["hotspots"] if h["id"] == orig_hs["id"])
    assert (hs["x"], hs["y"], hs["w"], hs["h"]) == (orig_hs["x"], orig_hs["y"], orig_hs["w"], orig_hs["h"])
    assert hs["label"] == "Updated gain axis"
    assert len(bp["figure_overlays"][0]["title"]) <= 80
    # Single-owner dedupe across sections
    assert bp["sections"][0]["figure_ids"] == ["fig1"]
    assert bp["sections"][1]["figure_ids"] == []
    assert bp["sections"][0]["equation_ids"] == ["eq1"]
    assert bp["sections"][1]["equation_ids"] == []
    # LLM micro-experiment and quiz IDs preserved in intended sections; no quiz_3 template leak!
    assert bp["sections"][0]["micro_experiment_ids"] == ["me_llm_1"]
    assert bp["sections"][1]["quiz_ids"] == ["q_1", "q_2", "q_3"]
    assert [q["id"] for q in bp["quiz"]] == ["q_1", "q_2", "q_3"]
    # No forced sim_dag / sim_matrix filler when LLM supplied simulations.
    assert [s["id"] for s in bp["simulations"]] == ["sim_custom"]


def test_markdown_protects_identifiers_and_stashes_bare_latex():
    md = r"Use d_k, d_v, d_model, head_i, W_1, P_drop, warmup_steps and _real italic_ plus \beta_{1}=0.9 and \epsilon=10^{-9}."
    out = compiler.render_markdown(md)
    assert "<em>k" not in out and "<em>model" not in out and "<em>i" not in out and "<em>drop" not in out
    assert "<em>real italic</em>" in out
    assert 'data-math="\\beta_{1}=0.9"' in out
    assert 'data-math="\\epsilon=10^{-9}"' in out


def test_calibration_diagnostics_and_bridge_ux_contracts(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    calibration["vector"]["skip_concepts"] = ["concept:credit-assignment"]
    calibration["vector"]["ioed_flags"] = ["Delay stability boundary"]
    calibration["vector"]["misconceptions"] = ["Higher gain always improves accuracy"]
    calibration["vector"]["dag_mastery"] = {"concept:feedback-loop": 0.9}
    result = asyncio.run(
        compile_with_qa(ir, calibration, personal_context, analogies, None, paths, paper_id="p1", explainer_id="ex1")
    )
    assert result["blueprint_source"] == "deterministic_fallback"
    assert result["qa_report"]["blueprint_source"] == "deterministic_fallback"
    html = result["html"]
    pub = result["public_html"]
    assert "Delay stability boundary" in html and "Delay stability boundary" not in pub
    assert "Higher gain always improves accuracy" in html and "Higher gain always improves accuracy" not in pub
    assert "Already mastered — optional review" in html and "Already mastered — optional review" not in pub
    for token in (
        "ev.source !== window.parent",
        "INSIGHT_STATUS",
        "SET_THEME",
        "SCROLL_SYNC",
        "is-embedded",
        "data-poe-skip",
        "data-poe-reset",
        "data-quiz-reset",
        "data-popover-ask-ai",
        "softmax_scaling",
        "inverse_split",
        "warmup_schedule",
        "zoomTo",
        "zoomAbs",
        "moveTo",
    ):
        assert token in html, token
    assert "roughjs" not in html.lower()
    assert "document.addEventListener(\"focusin\"" not in html


def test_numeric_grounding_protects_citations_identifiers_math_and_structural_refs(tmp_path):
    _, ir, _, _, _ = _make_fixture(tmp_path)
    ir["references"] = [
        {"id": f"ref{i}", "label": f"[{i}]", "raw": "Example reference."}
        for i in range(1, 15)
    ]
    ir = normalize_ir(ir)

    cite = "See [10] and [11] for details."
    assert ungrounded_numbers(cite, ir) == []
    assert compiler._replace_ungrounded_in_string(cite, ir) == cite

    mixed = "GPT-4 and 3D models with 99.9% in Figure 2 [12], see [3] and [14]."
    assert ungrounded_numbers(mixed, ir) == ["99.9"]
    assert compiler._replace_ungrounded_in_string(
        "GPT-4 and 3D models with 99.9%.", ir
    ) == "GPT-4 and 3D models with a stated share."
    assert compiler._replace_ungrounded_in_string(
        "Figure 2 with 99.9 and [12].", ir
    ) == "Figure 2 with a stated value and [12]."
    assert compiler._replace_ungrounded_in_string(mixed, ir) == (
        "GPT-4 and 3D models with a stated share in Figure 2 [12], see [3] and [14]."
    )

    structural = (
        "Figure 2, Fig. 2, Table 1, Section 2.1, Eq. (2), Equation 4, "
        "Step 3, Layer 2, Appendix A/B, Page 7."
    )
    assert ungrounded_numbers(structural, ir) == []
    ids = "Use analogy:0248ccaf1e77 on ResNet-50 and v1.2 with 4K 3D data."
    assert ungrounded_numbers(ids, ir) == []
    assert compiler._replace_ungrounded_in_string(ids, ir) == ids

    math_text = r"Use $w = 97.3$ and \(z=88.8\) and \[q=77.7\] with \beta_{1}=0.98 plus 99.9."
    assert ungrounded_numbers(math_text, ir) == ["99.9"]
    cleaned_math = compiler._replace_ungrounded_in_string(math_text, ir)
    for token in ("97.3", "88.8", "77.7", "0.98"):
        assert token in cleaned_math
    assert "99.9" not in cleaned_math


def test_compile_and_qa_accept_citations_models_units_and_structural_refs(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    ir["references"] = [
        {"id": f"ref{i}", "label": f"[{i}]", "raw": "Example reference."}
        for i in range(1, 15)
    ]
    ir["blocks"].append(
        {
            "id": "b5",
            "section_id": "sec_method",
            "page": 2,
            "type": "paragraph",
            "text": (
                "GPT-4 and 3D models reach 99.9% in Figure 2 [3], "
                "matching [10], [11], and [12]."
            ),
        }
    )
    for sec in ir["sections"]:
        if sec.get("id") == "sec_method":
            sec["blocks"].append("b5")
    ir = normalize_ir(ir)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    assert ungrounded_numbers(blueprint_text(bp), ir) == []
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html = out["html"]
    assert "GPT-4" in html and "3D" in html and "99.9%" in html
    assert "[10]" in html and "[12]" in html
    report = run_fast_qa(html, ir, blueprint=bp)
    assert report["ok"] is True, report["errors"]
    assert report["checks"]["numeric_grounding"]["ok"] is True


def test_public_artifact_strips_calibration_diagnostics_from_blueprint(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    feynman = "Think of attention as a spotlight sweeping over words in a sentence."
    misconception = "More attention heads always improve accuracy"
    ioed = "Confuses delay stability with learning rate warmup"
    skip_concept = "concept:credit-assignment"
    mastery_key = "concept:gradient-flow"
    calibration["vector"].update(
        {
            "feynman_text": feynman,
            "misconceptions": [misconception],
            "ioed_flags": [ioed],
            "skip_concepts": [skip_concept],
            "dag_mastery": {"concept:feedback-loop": 0.9, mastery_key: 0.8},
        }
    )
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bp["sections"][0]["body_md"] += (
        f" {feynman} {misconception}. {ioed}. "
        f"{skip_concept} {mastery_key} and gradient flow."
    )
    bp["analogy_cards"][0]["disanalogies"].append(misconception)
    bp["analogy_cards"][0]["schema_summary"] += f" {ioed}."
    bp["glossary"][0]["meaning"] += f" {misconception}."

    personal = compile_explainer(
        ir,
        calibration,
        bp,
        analogies,
        paths,
        paper_id="p1",
        explainer_id="ex1",
        strip_personal=False,
        personal_context=personal_context,
    )
    public = compile_explainer(
        ir,
        calibration,
        bp,
        analogies,
        paths,
        paper_id="p1",
        explainer_id="ex1",
        strip_personal=True,
        personal_context=personal_context,
    )
    needles = [feynman, misconception, ioed, skip_concept, mastery_key, "gradient flow"]
    personal_lower = personal["html"].lower()
    public_lower = public["html"].lower()
    for needle in needles:
        assert needle.lower() in personal_lower, needle
        assert needle.lower() not in public_lower, needle
    public_payload = json.dumps(public["blueprint"]).lower()
    for needle in needles:
        assert needle.lower() not in public_payload, needle


def test_bound_micro_experiment_targets_real_sim_and_unbound_read_prompt_has_no_slider(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    sims = {s["id"]: s for s in bp["simulations"]}
    bound = bp["micro_experiments"][0]
    assert bound["sim_id"] in sims
    assert bound["param_id"] in [p["id"] for p in sims[bound["sim_id"]]["params"]]
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html = out["html"]
    target = f'{bound["sim_id"]}:{bound["param_id"]}'
    assert f'data-sim-param="{target}"' in html
    assert f'data-micro-target="{target}"' in html
    start = html.find('data-experiment-id="me_remove_mechanism"')
    assert start != -1
    bound_card = html[start:html.find("</article>", start)]
    assert "micro-slider" in bound_card
    assert "micro-preset" in bound_card
    assert "micro-output" in bound_card
    assert "micro-meter" in bound_card

    bp2 = copy.deepcopy(bp)
    bp2["_merged"] = True
    for exp in bp["micro_experiments"]:
        assert "slider" not in exp["prompt"].lower()
        assert "preset" not in exp["prompt"].lower()
    bp2["micro_experiments"].append(
        {
            "id": "me_read_fig",
            "title": "Read the degradation off Figure 1",
            "prompt": "Look at both panels of Figure 1. Which curve is on top?",
            "what_to_watch": "Compare the top and bottom curves.",
        }
    )
    bp2["micro_experiments"].append(
        {
            "id": "me_read_legacy",
            "title": "Legacy slider wording",
            "prompt": "Move the slider to remove the mechanism. Apply the preset that stresses the delay.",
            "what_to_watch": "Watch the response.",
        }
    )
    bp2["sections"][0]["micro_experiment_ids"].extend(["me_read_fig", "me_read_legacy"])
    out2 = compile_explainer(
        ir, calibration, bp2, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html2 = out2["html"]
    start2 = html2.find('data-experiment-id="me_read_fig"')
    assert start2 != -1
    inspect_card = html2[start2:html2.find("</article>", start2)]
    assert 'data-micro-mode="inspect"' in inspect_card
    assert "Read the degradation off Figure 1" in inspect_card
    assert "Which curve is on top?" in inspect_card
    assert "Compare the top and bottom curves." in inspect_card
    assert "Reading confidence" not in html2
    assert "Move the slider" not in inspect_card
    assert "Apply the preset" not in inspect_card
    for forbidden in (
        "micro-slider",
        "micro-preset",
        "micro-meter",
        "micro-output",
        "micro-status",
    ):
        assert forbidden not in inspect_card

    start3 = html2.find('data-experiment-id="me_read_legacy"')
    assert start3 != -1
    legacy_card = html2[start3:html2.find("</article>", start3)]
    assert 'data-micro-mode="inspect"' in legacy_card
    assert "Move the slider" not in legacy_card
    assert "Apply the preset" not in legacy_card
    assert "slider" not in legacy_card.lower()
    assert "preset" not in legacy_card.lower()
    assert "Consider how to remove the mechanism" in legacy_card
    assert "Consider the condition that stresses the delay" in legacy_card


def test_llm_micro_experiment_binding_is_validated_against_merged_sims(tmp_path):
    _, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    llm = CachedFakeLLM(
        {
            "simulations": [
                {
                    "id": "sim_custom",
                    "title": "Softmax scaling",
                    "kind": "slider_plot",
                    "params": [{"id": "d_k", "min": 1, "max": 128, "step": 1, "default": 16}],
                }
            ],
            "micro_experiments": [
                {
                    "id": "me_bad",
                    "title": "Bad bind",
                    "prompt": "P",
                    "what_to_watch": "W",
                    "sim_id": "no_such_sim",
                    "param_id": "nope",
                },
                {
                    "id": "me_good",
                    "title": "Good bind",
                    "prompt": "P",
                    "what_to_watch": "W",
                    "sim_id": "sim_custom",
                    "param_id": "d_k",
                    "preset": {"d_k": 8},
                },
            ],
        }
    )
    bp = asyncio.run(
        build_blueprint(ir, calibration, personal_context, analogies, llm, cache=object(), paper_id="p1")
    )
    by_id = {m["id"]: m for m in bp["micro_experiments"]}
    assert "sim_id" not in by_id["me_bad"] and "param_id" not in by_id["me_bad"]
    assert by_id["me_good"]["sim_id"] == "sim_custom"
    assert by_id["me_good"]["param_id"] == "d_k"


def test_figure_overlays_and_sim_points_reject_llm_invented_data(tmp_path):
    _, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    base = deterministic_blueprint(ir, calibration, personal_context, analogies)
    base_points = copy.deepcopy(base["figure_overlays"][0]["bespoke"]["points"])
    fake_points = [{"x": 0, "y": 9.0}, {"x": 1, "y": 9.0}]
    llm = CachedFakeLLM(
        {
            "figure_overlays": [
                {
                    "figure_id": "fig1",
                    "bespoke": {"label": "LLM chart", "points": fake_points},
                }
            ]
        }
    )
    merged = asyncio.run(
        build_blueprint(ir, calibration, personal_context, analogies, llm, cache=object(), paper_id="p1")
    )
    overlay = merged["figure_overlays"][0]
    assert overlay["bespoke"]["points"] == base_points
    assert all(p["y"] != 9.0 for p in overlay["bespoke"]["points"])

    ir_schematic = copy.deepcopy(ir)
    ir_schematic["figures"][0]["analysis"]["plot_type"] = "diagram"
    ir_schematic["figures"][0]["analysis"]["series"] = []
    llm2 = CachedFakeLLM(
        {
            "figure_overlays": [
                {
                    "figure_id": "fig1",
                    "title": "Schematic",
                    "bespoke": {"points": fake_points},
                }
            ]
        }
    )
    merged_schematic = asyncio.run(
        build_blueprint(
            ir_schematic,
            calibration,
            personal_context,
            analogies,
            llm2,
            cache=object(),
            paper_id="p1",
        )
    )
    assert not merged_schematic["figure_overlays"][0].get("bespoke")
    assert merged_schematic["figure_overlays"][0]["title"] == "Schematic"

    kernel_raw = {
        "id": "sim_kernel",
        "title": "Softmax saturation vs scaling",
        "kind": "slider_plot",
        "params": [{"id": "d_k", "min": 1, "max": 128, "step": 1, "default": 16}],
        "points": fake_points,
    }
    kernel_sim = compiler._coerce_sim(kernel_raw, {}, 0)
    assert kernel_sim["kernel"] == "softmax_scaling"
    assert kernel_sim["points"] == compiler._kernel_points("softmax_scaling", kernel_sim["params"])
    assert kernel_sim["points"] != fake_points
    other_dk = copy.deepcopy(kernel_raw)
    other_dk["params"][0]["default"] = 64
    assert compiler._coerce_sim(other_dk, {}, 1)["points"] != kernel_sim["points"]

    linear_raw = {
        "id": "sim_linear",
        "title": "Interactive mechanism model",
        "kind": "slider_plot",
        "params": [{"id": "gain", "min": 0, "max": 2, "step": 0.1, "default": 1}],
        "points": fake_points,
    }
    linear_sim = compiler._coerce_sim(linear_raw, {}, 2)
    assert linear_sim["kernel"] == "linear"
    assert linear_sim["points"] == []
    assert linear_sim["label"] == "Illustrative model"
    assert linear_sim["points"] != fake_points
    assert not hasattr(compiler, "_synthetic_points")

    matrix_sim = compiler._coerce_sim(
        {"id": "sim_matrix_bad", "kind": "matrix", "points": [{"row": 0, "col": 0, "value": 9.9}]},
        {},
        3,
    )
    assert matrix_sim["points"] == compiler._matrix_points()


def test_named_kernels_params_and_inverse_split_for_multihead_fixture(tmp_path):
    _, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    soft_a = compiler._kernel_points("softmax_scaling", [{"id": "d_k", "default": 1.0}])
    soft_b = compiler._kernel_points("softmax_scaling", [{"id": "d_k", "default": 64.0}])
    assert soft_a != soft_b
    inv_a = compiler._kernel_points("inverse_split", [{"id": "h", "default": 2.0}, {"id": "d_model", "default": 512.0}])
    inv_b = compiler._kernel_points("inverse_split", [{"id": "h", "default": 8.0}, {"id": "d_model", "default": 512.0}])
    assert inv_a != inv_b
    warm_a = compiler._kernel_points("warmup_schedule", [{"id": "warmup_steps", "default": 1000.0}])
    warm_b = compiler._kernel_points("warmup_schedule", [{"id": "warmup_steps", "default": 8000.0}])
    assert warm_a != warm_b

    multihead = copy.deepcopy(ir)
    multihead["equations"] = [
        {
            "id": "eq_mha",
            "label": "(1)",
            "raw_latex": r"\mathrm{MultiHead}(Q,K,V) = \mathrm{Concat}(\mathrm{head}_1, \dots, \mathrm{head}_h) W^O",
            "context": "Multi-head attention splits the model dimension across h heads.",
            "terms": ["Q", "K", "V", "h", "head", "W^O"],
        },
        {
            "id": "eq_split",
            "label": "(2)",
            "raw_latex": r"d_k = d_{\mathrm{model}} / h",
            "context": "Each head uses dimension d_model / h.",
            "terms": ["d_k", "d_model", "h"],
        },
        {
            "id": "eq_attention",
            "label": "(3)",
            "raw_latex": r"\mathrm{Attention}(Q,K,V) = \mathrm{softmax}(QK^T / \sqrt{d_k}) V",
            "context": "Scaled dot-product attention uses 1/sqrt(d_k).",
            "terms": ["Q", "K", "V", "d_k"],
        },
        {
            "id": "eq_warmup",
            "label": "(4)",
            "raw_latex": r"lrate = d_{\mathrm{model}}^{-0.5} \cdot \min(step^{-0.5}, step \cdot warmup^{-1.5})",
            "context": "Warmup schedule for the learning rate.",
            "terms": ["lrate", "d_model", "step", "warmup"],
        },
    ]
    multihead["symbols"].extend(
        [
            {"symbol": "d_model", "name": "model dimension"},
            {"symbol": "d_k", "name": "key dimension"},
            {"symbol": "h", "name": "head count"},
        ]
    )
    multihead = normalize_ir(multihead)
    bp = deterministic_blueprint(multihead, calibration, personal_context, analogies)
    slider_sims = [s for s in bp["simulations"] if s.get("kind") == "slider_plot"]
    kernels = {s.get("kernel") for s in slider_sims}
    assert "inverse_split" in kernels
    assert "softmax_scaling" in kernels
    assert "warmup_schedule" in kernels
    assert len(slider_sims) <= 4
    assert any(s.get("kernel") == "linear" for s in slider_sims)
    inverse = next(s for s in slider_sims if s.get("kernel") == "inverse_split")
    assert inverse["points"] == compiler._kernel_points("inverse_split", inverse["params"])
    paths = PaperPaths(tmp_path / "multihead-papers")
    paths.ensure()
    out = compile_explainer(
        multihead, calibration, bp, analogies, paths, paper_id="p_mha", explainer_id="ex_mha"
    )
    assert "sim_inverse_split" in out["html"]
    payload_match = re.search(
        r'<script type="application/json" id="papers-model">(.*?)</script>',
        out["html"],
        re.S,
    )
    assert payload_match
    payload = json.loads(
        payload_match.group(1)
        .replace("\\u003c", "<")
        .replace("\\u003e", ">")
        .replace("\\u0026", "&")
    )
    assert any(
        s.get("id") == "sim_inverse_split" and s.get("kernel") == "inverse_split"
        for s in payload["blueprint"]["simulations"]
    )


def test_llm_glossary_entries_must_be_ir_grounded(tmp_path):
    _, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    llm = CachedFakeLLM(
        {
            "glossary": [
                {"symbol": "HALLUCINATED", "name": "Fake", "meaning": "Invented meaning"},
                {"symbol": "alpha", "name": "feedback gain", "meaning": "Real alpha override"},
                {"symbol": "beta_", "name": "delay weight", "meaning": "Grounded alias override"},
            ]
        }
    )
    bp = asyncio.run(
        build_blueprint(ir, calibration, personal_context, analogies, llm, cache=object(), paper_id="p1")
    )
    syms = {g["symbol"]: g for g in bp["glossary"]}
    assert "HALLUCINATED" not in syms
    assert "beta_" not in syms
    assert syms["alpha"]["meaning"] == "Real alpha override"
    assert syms["beta"]["meaning"] == "Grounded alias override"


def _visible_outside_math(rendered: str) -> str:
    stripped = re.sub(
        r'<span class="math[^"]*"[^>]*>.*?</span>', " ", rendered, flags=re.S
    )
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    return html_mod.unescape(stripped)


def test_render_markdown_stashes_nested_bare_latex_and_scripts():
    cases = [
        (
            r"the encoder maps (x_{1},...,x_{n}) to \mathbf{z}=(z_{1},...,z_{n}) and output (y_{1},...,y_{m}).",
            ["(x_{1},...,x_{n})", r"\mathbf{z}=(z_{1},...,z_{n})", "(y_{1},...,y_{m})"],
        ),
        (
            r"output is \mathrm{LayerNorm}(x+\mathrm{Sublayer}(x)) , where \mathrm{Sublayer}(x) is defined.",
            [r"\mathrm{LayerNorm}(x+\mathrm{Sublayer}(x))", r"\mathrm{Sublayer}(x)"],
        ),
        (
            r"Adam with \beta_{1}=0.9 and \epsilon=10^{-9} , divide by \sqrt{d_k} .",
            [r"\beta_{1}=0.9", r"\epsilon=10^{-9}", r"\sqrt{d_k}"],
        ),
        (
            r"we use d_{k}=d_{v}=d_{\text{model}}/h=64 and \text{model}^{-0.5} .",
            [r"d_{k}=d_{v}=d_{\text{model}}/h=64", r"\text{model}^{-0.5}"],
        ),
        (
            r"defined as \mathrm{Attention}(Q,K,V)=\mathrm{softmax}(\frac{QK^{T}}{\sqrt{d_k}})V and \mathrm{softmax} .",
            [r"\mathrm{Attention}(Q,K,V)=\mathrm{softmax}(\frac{QK^{T}}{\sqrt{d_k}})V", r"\mathrm{softmax}"],
        ),
    ]
    forbidden = (r"\mathbf", r"\frac", r"\sqrt", r"\mathrm", "x_{1}", "y_{1}", r"d_{\text{model}}")
    for source, expected in cases:
        rendered = compiler.render_markdown(source)
        spans = re.findall(r'data-math="([^"]*)"', rendered)
        for item in expected:
            assert item in spans, (item, spans)
        visible = _visible_outside_math(rendered)
        for token in forbidden:
            assert token not in visible, (token, visible)


def test_bare_math_scanner_rejects_parenthesized_prose_groups():
    prose = (
        "We suspect that for large values of d_{k}, the dot products grow large "
        "in magnitude, pushing the softmax function into regions where it has "
        "extremely small gradients."
    )
    rendered = compiler.render_markdown(prose)
    spans = re.findall(r'data-math="([^"]*)"', rendered)
    assert spans == ["d_{k}"]
    assert rendered.count('class="math math-inline"') == 1
    assert "We suspect that for large values of " in rendered
    assert ", the dot products grow large in magnitude" in rendered
    assert "d_{k}" not in _visible_outside_math(rendered)

    quoted = f'("{prose}")'
    rendered_quoted = compiler.render_markdown(quoted)
    quoted_spans = re.findall(r'data-math="([^"]*)"', rendered_quoted)
    assert quoted_spans == ["d_{k}"]
    assert rendered_quoted.count('class="math math-inline"') == 1
    assert "We suspect that for large values of " in rendered_quoted
    assert "extremely small gradients." in rendered_quoted
    assert "d_{k}" not in _visible_outside_math(rendered_quoted)

    legit = (
        r"maps (x_{1},...,x_{n}) via (Q,K,V) and "
        r"(x+\mathrm{Sublayer}(x)) with (\frac{QK^{T}}{\sqrt{d_k}}) and (1, -2, 3)."
    )
    rendered_legit = compiler.render_markdown(legit)
    legit_spans = re.findall(r'data-math="([^"]*)"', rendered_legit)
    for expected in (
        "(x_{1},...,x_{n})",
        "(Q,K,V)",
        r"(x+\mathrm{Sublayer}(x))",
        r"(\frac{QK^{T}}{\sqrt{d_k}})",
        "(1, -2, 3)",
    ):
        assert expected in legit_spans, (expected, legit_spans)


def test_escape_hatch_renders_latex_as_math_spans(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    bp["analogy_cards"][0]["formal_escape_hatch"] = (
        r"Formal constraint: the analogy stops at \frac{QK^{T}}{\sqrt{d_k}} and \mathbf{z}."
    )
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    match = re.search(r'<div class="escape-text">(.*?)</div>', out["html"], re.S)
    assert match
    escape_html = match.group(1)
    spans = re.findall(r'data-math="([^"]*)"', escape_html)
    assert r"\frac{QK^{T}}{\sqrt{d_k}}" in spans
    visible = _visible_outside_math(escape_html)
    assert r"\frac" not in visible and "\\mathbf" not in visible


def test_deterministic_blueprint_has_no_fake_synthetic_ramp():
    bare = normalize_ir({"paper_id": "bare", "metadata": {"title": "Bare Paper"}})
    bp = deterministic_blueprint(bare, {}, {}, [])
    ramp = [0.08, 0.2, 0.39, 0.56, 0.72, 0.83, 0.9]
    assert not any(s.get("id") == "sim_model" for s in bp["simulations"])
    for sim in bp["simulations"]:
        ys = [p.get("y") for p in sim.get("points") or [] if isinstance(p, dict)]
        assert ys != ramp
    with_fig = copy.deepcopy(bare)
    with_fig["structural"]["causal_triples"] = [{"cause": "A", "effect": "B"}]
    with_fig = normalize_ir(with_fig)
    bp2 = deterministic_blueprint(with_fig, {}, {}, [])
    assert all(s.get("kernel") != "linear" for s in bp2["simulations"] if s.get("kind") == "slider_plot")


def test_panzoom_clamp_simulation_and_layout_contracts(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html = out["html"]
    assert "function clampTransform" in html
    assert "bounds: false" in html
    assert "boundsPadding: 0.05" not in html
    assert 'state.pz.on("pan", clampPanzoom)' in html
    assert 'state.pz.on("zoom", clampPanzoom)' in html
    assert 'state.pz.on("transform", clampPanzoom)' in html
    assert 'var wLabel = (step / 1000).toFixed(1) + "k";' in html
    assert 'svg.setAttribute("width", String(width))' in html
    assert '.sim-svg svg{display:block;margin:0 auto;max-width:none;height:auto;}' in html


def test_table_header_counting_scope_and_stacking_contract(tmp_path):
    t14 = (
        '<table><tr><td rowspan="2">method</td><td colspan="2">top-5 localization err</td></tr>'
        "<tr><td>val</td><td>test</td></tr>"
        "<tr><td>OverFeat [40]</td><td>30.0</td><td>29.9</td></tr>"
        "<tr><td>GoogLeNet [44]</td><td>-</td><td>26.7</td></tr>"
        "<tr><td>VGG [41]</td><td>26.9</td><td>25.3</td></tr>"
        "<tr><td>ours</td><td><b>8.9</b></td><td><b>9.0</b></td></tr></table>"
    )
    safe_t14 = compiler.sanitize_table_html(t14)
    assert compiler._count_table_data_rows(safe_t14) == 4
    t2 = (
        "<table><tbody><tr><th>Model</th><td colspan='2'>BLEU</td></tr>"
        "<tr><td>EN-DE</td><td>EN-FR</td></tr>"
        "<tr><th>ByteNet [18]</th><td>23.75</td><td></td></tr></tbody></table>"
    )
    safe_t2 = compiler.sanitize_table_html(t2)
    assert '<th scope="row">ByteNet [18]</th>' in safe_t2

    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    ir["tables"].append(
        {
            "id": "tbl_14",
            "label": "Table 14",
            "caption": "Comparisons of localization error.",
            "html": t14,
            "units": "%",
            "section_id": "sec_method",
            "analysis": {},
        }
    )
    ir = normalize_ir(ir)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html = out["html"]
    block_start = html.find('data-table-id="tbl_14"')
    assert block_start != -1
    block = html[block_start : html.find("</div>", html.find("table-scroll", block_start))]
    # 4 data rows => no Filter/Sort controls in the rendered table block.
    assert "table-controls" not in block
    assert ".table-scroll tbody th:first-child" in html
    assert "while (occupied[r][col]) { col++; }" in html
    assert "if (!dataHasSpans && labels.length > 1 && labels.length <= 4)" in html


def test_reference_normalization_merges_continuations_and_unique_labels(tmp_path):
    malformed = [
        {
            "id": "ref_1",
            "label": "[1]",
            "raw": "[1] Y. Bengio, P. Simard, and P. Frasconi. Learning long-term dependen-",
        },
        {
            "id": "ref_2",
            "label": "[2]",
            "raw": (
                "cies with gradient descent is dif\ufb01cult. "
                "IEEE Transactions on Neural Networks, 5(2):157\u2013166, 1994."
            ),
        },
        {
            "id": "ref_3",
            "label": "[2]",
            "raw": "[2] C. M. Bishop. Neural networks for pattern recognition. Oxford university press, 1995.",
        },
        {
            "id": "ref_4",
            "label": "[3]",
            "raw": "[3] W. L. Briggs, S. F. McCormick, et al. A Multigrid Tutorial. Siam,",
        },
    ]
    ir = normalize_ir({"paper_id": "p", "metadata": {"title": "T"}, "references": malformed})
    refs = ir["references"]
    assert [r["label"] for r in refs] == ["[1]", "[2]", "[3]"]
    assert len(refs) == 3
    assert refs[0]["raw"].startswith("Y. Bengio")
    assert "Learning long-term dependencies with gradient descent is difficult" in refs[0]["raw"]
    assert "1994" in refs[0]["raw"]
    assert refs[1]["raw"].startswith("C. M. Bishop")
    assert refs[2]["raw"].startswith("W. L. Briggs")
    assert not any(r["raw"].startswith("[") for r in refs)

    dup = normalize_ir(
        {
            "paper_id": "p2",
            "metadata": {"title": "T"},
            "references": [
                {"label": "[1]", "raw": "[1] A one."},
                {"label": "[2]", "raw": "B two."},
                {"label": "[2]", "raw": "C three."},
                {"label": "[3]", "raw": "[3] D four."},
            ],
        }
    )
    dup_labels = [r["label"] for r in dup["references"]]
    assert len(dup_labels) == len(set(dup_labels))
    assert all(not r["raw"].startswith("[") for r in dup["references"])

    author_year = normalize_ir(
        {
            "paper_id": "p3",
            "metadata": {"title": "T"},
            "references": [
                {
                    "label": "Bengio et al., 1994",
                    "raw": "Y. Bengio, P. Simard, and P. Frasconi. Learning long-term dependencies. 1994.",
                }
            ],
        }
    )
    assert author_year["references"][0]["label"] == "Bengio et al., 1994"
    assert author_year["references"][0]["raw"].startswith("Y. Bengio")

    paths, ir2, calibration, personal_context, analogies = _make_fixture(tmp_path)
    ir2["references"] = copy.deepcopy(malformed)
    ir2 = normalize_ir(ir2)
    bp = deterministic_blueprint(ir2, calibration, personal_context, analogies)
    bp["source_refs"][0]["label"] = "[1]"
    bp["source_refs"][1]["text"] = "[2] C. M. Bishop duplicate prefix text."
    out = compile_explainer(
        ir2, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    refs_html = re.search(r'<ul class="refs-list">(.*?)</ul>', out["html"], re.S)
    assert refs_html
    section = refs_html.group(1)
    for label in ("[1]", "[2]", "[3]"):
        assert section.count(f"<strong>{label}</strong>") == 1
    assert "[1] [1]" not in section and "[2] [2]" not in section and "[3] [3]" not in section
    assert "dependencies with gradient descent is difficult" in section


def test_matrix_contrast_palette_and_column_label_contract(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html = out["html"]
    assert "function matrixCellStyle" in html
    assert "function matrixContrastRatio" in html
    assert "if (!rowLabels[ri]) { rowLabels[ri] = m[1]; }" in html
    assert "if (!colLabels[ci]) { colLabels[ci] = m[2]; }" in html
    assert "alpha > 0.5" not in html

    def lin(v: float) -> float:
        c = max(0.0, min(255.0, v)) / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def lum(rgb):
        return 0.2126 * lin(rgb[0]) + 0.7152 * lin(rgb[1]) + 0.0722 * lin(rgb[2])

    def contrast(a, b):
        la, lb = lum(a), lum(b)
        return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)

    def cell_style(dark: bool, intensity: float, negative: bool = False):
        surface = [28, 31, 36] if dark else [255, 255, 255]
        accent = ([230, 159, 0] if dark else [184, 75, 0]) if negative else ([86, 180, 233] if dark else [11, 94, 143])
        alpha = 0.14 if negative else 0.14 + max(0.0, min(1.0, intensity)) * 0.72
        rgb = [round(surface[i] + (accent[i] - surface[i]) * alpha) for i in range(3)]
        brand_dark = [11, 25, 34]
        white = [255, 255, 255]
        black = [0, 0, 0]
        if contrast(rgb, brand_dark) >= 4.5:
            ink = brand_dark
        elif contrast(rgb, white) >= 4.5:
            ink = white
        else:
            ink = black if contrast(rgb, black) >= contrast(rgb, white) else white
        return rgb, ink

    for dark in (False, True):
        for value in (0.1, 0.2, 0.3, 0.45, 0.6, 0.8, 0.9, 1.0):
            bg, ink = cell_style(dark, min(1.0, value / 1.2))
            assert contrast(bg, ink) >= 4.5, (dark, value, bg, ink)
        bg, ink = cell_style(dark, 0, negative=True)
        assert contrast(bg, ink) >= 4.5, (dark, "negative", bg, ink)


def test_numeric_grounding_protects_arxiv_doi_urls_models_and_technical_ids():
    ir = normalize_ir({"paper_id": "p", "metadata": {"title": "T"}})
    protected = [
        "See arXiv:1706.03762.",
        "See arXiv:1706.03762v7.",
        "See https://arxiv.org/abs/1706.03762",
        "See https://arxiv.org/pdf/1706.03762.pdf",
        "See doi:10.1145/3292500.3330701",
        "See 10.1145/3292500.3330701",
        "See https://example.com/paper/12345",
        "We evaluate GPT-3.5 on standard benchmarks.",
        "We evaluate Llama-3.1-70B on standard benchmarks.",
        "Use GPT-3, ResNet-50, and v1.2.",
        "IDs: concept:42 and analogy:0248ccaf1e77.",
    ]
    for text in protected:
        assert ungrounded_numbers(text, ir) == [], text
        assert compiler._replace_ungrounded_in_string(text, ir) == text

    mixed = (
        "See arXiv:1706.03762 and doi:10.1145/3292500.3330701 on "
        "GPT-3.5 / Llama-3.1-70B: 97.3% at https://arxiv.org/abs/1706.03762."
    )
    assert ungrounded_numbers(mixed, ir) == ["97.3"]
    replaced = compiler._replace_ungrounded_in_string(mixed, ir)
    assert replaced == (
        "See arXiv:1706.03762 and doi:10.1145/3292500.3330701 on "
        "GPT-3.5 / Llama-3.1-70B: a stated share at https://arxiv.org/abs/1706.03762."
    )
    assert ungrounded_numbers(replaced, ir) == []

    # Ordinary prose after a colon is not a technical ID; signed claims stay checked.
    assert ungrounded_numbers("Note: 42 samples.", ir) == ["42"]
    assert ungrounded_numbers("Change is -3 points.", ir) == ["-3"]


def test_numeric_grounding_citation_and_structural_boundaries():
    ir = normalize_ir({"paper_id": "p", "metadata": {"title": "T"}})
    structural = "row 3 col 4 line 12 column 7"
    assert ungrounded_numbers(structural, ir) == []
    assert compiler._replace_ungrounded_in_string(structural, ir) == structural

    text = "Scores [0.5, 0.9] and sample (5) and [10, 11] and [12–14] and Eq. (2)."
    assert ungrounded_numbers(text, ir) == ["0.5", "0.9", "5"]
    replaced = compiler._replace_ungrounded_in_string(text, ir)
    assert "[10, 11]" in replaced and "[12–14]" in replaced and "Eq. (2)" in replaced
    assert "0.5" not in replaced and "0.9" not in replaced and "(5)" not in replaced
    assert ungrounded_numbers(replaced, ir) == []


def test_compile_and_qa_accept_model_identifiers_and_technical_ids(tmp_path):
    paths, ir, calibration, personal_context, analogies = _make_fixture(tmp_path)
    ir["blocks"].append(
        {
            "id": "b6",
            "section_id": "sec_method",
            "page": 2,
            "type": "paragraph",
            "text": (
                "We evaluate GPT-3.5 and Llama-3.1-70B on standard benchmarks, "
                "with 99.9% accuracy in Figure 2 [3] and arXiv:1706.03762v7."
            ),
        }
    )
    for sec in ir["sections"]:
        if sec.get("id") == "sec_method":
            sec["blocks"].append("b6")
    ir = normalize_ir(ir)
    bp = deterministic_blueprint(ir, calibration, personal_context, analogies)
    assert ungrounded_numbers(blueprint_text(bp), ir) == []
    out = compile_explainer(
        ir, calibration, bp, analogies, paths, paper_id="p1", explainer_id="ex1"
    )
    html = out["html"]
    assert "GPT-3.5" in html and "Llama-3.1-70B" in html and "arXiv:1706.03762v7" in html
    report = run_fast_qa(html, ir, blueprint=bp)
    assert report["ok"] is True, report["errors"]
    assert report["checks"]["numeric_grounding"]["ok"] is True


def test_reference_normalization_preserves_lowercase_author_refs():
    refs = [
        {"id": "r1", "label": "[1]", "raw": "[1] Smith, J. A study."},
        {"id": "r2", "label": "[2]", "raw": "van der Maaten, L. Visualizing data."},
        {"id": "r3", "label": "[3]", "raw": "de Freitas, N. Bayesian methods."},
        {"id": "r4", "label": "[4]", "raw": "[4] Brown, P. Language models."},
    ]
    out = normalize_ir(
        {"paper_id": "p", "metadata": {"title": "T"}, "references": refs}
    )
    got = out["references"]
    assert [r["label"] for r in got] == ["[1]", "[2]", "[3]", "[4]"]
    assert [r["raw"] for r in got] == [
        "Smith, J. A study.",
        "van der Maaten, L. Visualizing data.",
        "de Freitas, N. Bayesian methods.",
        "Brown, P. Language models.",
    ]

    comma_refs = [
        {"label": "[1]", "raw": "[1] Smith, J. A study,"},
        {"label": "[2]", "raw": "van der Maaten, L. Visualizing data."},
    ]
    comma_out = normalize_ir(
        {"paper_id": "p2", "metadata": {"title": "T"}, "references": comma_refs}
    )
    assert len(comma_out["references"]) == 2
    assert comma_out["references"][1]["raw"].startswith("van der Maaten")


def test_table_cell_and_symbol_latex_render_without_raw_text_leaks():
    table_html = compiler.sanitize_table_html(
        "<table><tbody><tr><th scope=\"row\">Self-Attention</th>"
        "<td>O(n^{2}\\cdot d)</td><td>d_{\\text{model}}</td>"
        "<td>\\epsilon_{ls}</td></tr></tbody></table>"
    )
    assert 'class="math math-inline"' in table_html
    assert 'data-math="O(n^{2}\\cdot d)"' in table_html
    assert 'data-math="d_{\\text{model}}"' in table_html
    assert 'data-math="\\epsilon_{ls}"' in table_html
    # Raw LaTeX in table cells is wrapped in math spans, so QA ignores it.
    assert "raw LaTeX" not in " ".join(
        run_fast_qa(table_html, {"metadata": {}}).get("warnings", [])
    )

    rendered_code = compiler.render_markdown(
        "Residual map `\\mathbf{y}` and `H(\\mathbf{x})`, plain `d_k`."
    )
    assert '<span class="math math-inline"' in rendered_code
    assert 'data-math="\\mathbf{y}"' in rendered_code
    assert 'data-math="H(\\mathbf{x})"' in rendered_code
    assert "<code>d_k</code>" in rendered_code
    assert "<code>\\mathbf" not in rendered_code
    assert "<code>H(\\mathbf" not in rendered_code
    mixed = compiler.sanitize_table_html(
        "<table><tbody><tr><td>Next iterate x_{k+1} = x_k + &#916;</td>"
        "<td>The schedule decays as step_num^{-0.5}; warmup_steps sets the peak.</td></tr></tbody></table>"
    )
    assert "Next iterate <span class=\"math math-inline\"" in mixed
    assert 'data-math="x_{k+1} = x_k + Δ"' in mixed
    assert 'data-math="step_num^{-0.5}"' in mixed
    assert "The schedule decays as <span class=\"math math-inline\"" in mixed
    sup = compiler.render_markdown(
        "The schedule is d_model^{-0.5} times min(step_num^{-0.5}, step_num * warmup_steps^{-1.5})."
    )
    assert 'data-math="d_model^{-0.5}"' in sup
    assert 'data-math="warmup_steps^{-1.5}"' in sup
    # Table scroll establishes a containing block so KaTeX MathML cannot expand mobile layout.
    assert ".table-scroll{position:relative" in compiler._APP_CSS
