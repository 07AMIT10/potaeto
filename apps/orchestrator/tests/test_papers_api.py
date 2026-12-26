"""Paper pipeline API, service orchestration, token security and card tests.

The pipeline is exercised end-to-end through the real ``PaperService``,
``papers.db`` graph, calibration wizard and TaskEngine DAG while the heavy
parsing/multimodal/compiler stages are replaced with deterministic fakes.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agent.loop import AgentLoop
from app.agent.prompts import PAPERS_INSTRUCTION, build_system_prompt
from app.config import Settings
from app.db.repositories.messages import MessageRepo
from app.modules.papers.service import PaperService, ensure_paper_consolidation_job
from app.modules.papers.settings import ARTIFACT_CSP
from app.providers.base import StreamEvent

PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"paper-crop-fake"


class FakeLLM:
    model = "fake-paper-model"
    vision_model = "fake-paper-model"


class FakeProvider:
    name = "opencode_go"

    def list_models(self):
        return [SimpleNamespace(id="some-other-model")]


class FakeRegistry:
    def get(self, name: str):
        if name == "opencode_go":
            return FakeProvider()
        return None


def _fake_pdf_ir(paper_id: str, paths) -> dict:
    crop_path = paths.crop_path(paper_id, "fig_1.png")
    crop_path.parent.mkdir(parents=True, exist_ok=True)
    crop_path.write_bytes(PNG_BYTES)
    return {
        "paper_id": paper_id,
        "metadata": {
            "title": "Scaling Laws",
            "authors": ["Ada Lovelace", "Alan Turing"],
            "abstract": "Scaling improves accuracy.",
            "year": "2024",
            "doi": "10.1000/example",
        },
        "source": {
            "kind": "pdf",
            "parser": "fake_pdf",
            "page_count": 1,
            "scanned_pages": [],
            "quality_tier": "born_digital",
            "warnings": [],
        },
        "pages": [{"page": 1, "width": 612, "height": 792}],
        "sections": [
            {
                "id": "sec_001",
                "title": "Introduction",
                "level": 1,
                "page": 1,
                "blocks": ["blk_0001"],
            }
        ],
        "blocks": [
            {
                "id": "blk_0001",
                "type": "paragraph",
                "text": "Scaling improves accuracy across model sizes.",
                "page": 1,
                "bbox": [10, 10, 100, 30],
                "section_id": "sec_001",
            }
        ],
        "figures": [
            {
                "id": "fig_1",
                "label": "Figure 1",
                "caption": "Scaling improves accuracy.",
                "crop_relpath": "crops/fig_1.png",
                "page": 1,
                "analysis": {
                    "plot_type": "line",
                    "axis": {},
                    "series": [],
                    "trend_summary": "Accuracy rises with scale.",
                    "uncertainty_notes": "error bars shown",
                    "confidence": 0.9,
                },
                "hotspots": [],
            }
        ],
        "tables": [
            {
                "id": "tbl_1",
                "label": "Table 1",
                "caption": "Accuracy by scale.",
                "html": "<table><tr><td>Scale</td><td>Accuracy</td></tr></table>",
                "units": "%",
                "footnotes": ["higher is better"],
                "page": 1,
            }
        ],
        "equations": [
            {
                "id": "eq_1",
                "label": "(1)",
                "raw_latex": "y = x + 1",
                "context": "Scaling improves accuracy.",
                "terms": ["y", "x"],
                "page": 1,
            }
        ],
    }


def _fake_enriched_ir(ir: dict, *, quote: str) -> dict:
    data = json.loads(json.dumps(ir))
    prereqs = [
        {
            "concept_id": "concept:linear-algebra",
            "name": "Linear algebra",
            "description": "Vectors and matrices.",
            "difficulty": 2,
            "importance": 5,
            "probe": {
                "question": "Which operation aligns vectors?",
                "scenario": "Two vectors need comparison.",
                "options": ["Dot product", "Transpose", "Stack", "Sort"],
                "correct_index": 0,
                "explanation": "A dot product measures alignment.",
                "counterfactual": "If dimensions differ, the dot product fails.",
            },
        },
        {
            "concept_id": "concept:attention",
            "name": "Attention",
            "description": "Weighted lookup over tokens.",
            "difficulty": 3,
            "importance": 5,
            "depends_on": ["Linear algebra"],
            "probe": {
                "question": "What does attention weight?",
                "scenario": "A query must pick relevant tokens.",
                "options": ["Token values", "File paths", "Timestamps", "Nothing"],
                "correct_index": 0,
                "explanation": "Attention weights values by similarity.",
                "counterfactual": "With no query, weights are uniform.",
            },
        },
    ]
    data["rhetorical_units"] = [
        {
            "id": "ru_0001",
            "type": "claim",
            "text": quote,
            "quote": quote,
            "scope_conditions": ["tested model sizes"],
        }
    ]
    data["structural"] = {
        "solvent": {
            "background": "Models scale.",
            "purpose": "Measure scaling.",
            "mechanism": "More parameters improve accuracy.",
            "findings": "Accuracy improves with scale.",
        },
        "abstract_ladder": {
            "eli12": "Bigger models do better.",
            "first_principles": "Capacity buys accuracy.",
            "practitioner": "Scale compute and data.",
            "critic": "Diminishing returns remain.",
        },
        "mechanism_summary": "More capacity yields better prediction.",
        "mechanism_tags": ["scaling_law", "feedback_loop"],
        "causal_triples": [
            {"cause": "scale", "effect": "accuracy", "relation": "raises"}
        ],
        "state_variables": ["scale", "accuracy"],
        "causal_dynamics": "Accuracy grows with scale.",
        "failure_modes": ["diminishing returns"],
        "domain_tags": ["machine_learning"],
        "prerequisites": prereqs,
    }
    return data


@pytest.fixture()
def patched_pipeline(monkeypatch, tmp_path):
    from app.modules.papers import analogies, compiler, multimodal, parser_pdf

    async def fake_parse_pdf(pdf_path, paths, paper_id, *, limits=None, render_pages=True):
        return _fake_pdf_ir(paper_id, paths)

    async def fake_enrich(ir, llm, paths, *, paper_id, limits=None):
        blocks = ir.get("blocks") or []
        quote = ""
        if blocks and isinstance(blocks[0], dict):
            quote = str(blocks[0].get("text") or "")
        if not quote:
            quote = str((ir.get("metadata") or {}).get("title") or "Claim")
        return _fake_enriched_ir(ir, quote=quote)

    async def fake_generate_analogies(
        ir, calibration, context, llm, graph, *, user_id, paper_id, cache=None, max_analogies=3
    ):
        return [
            {
                "analogy_id": "analogy:fake",
                "title": "Feedback control",
                "source_domain": "control_theory",
                "target_domain": "machine_learning",
                "structural_mapping": [
                    {
                        "source_role": "controller",
                        "paper_mechanism": "scaling",
                        "shared_invariant": "error-correction loop",
                    }
                ],
                "disanalogies": ["no sensor", "no real-time loop"],
                "formal_escape_hatch": "bounded control loop",
                "schema_label": "feedback_loop",
                "schema_summary": "Adjustment follows error.",
                "transfer_prompt": "Where else does this loop appear?",
                "confidence": 0.8,
                "source": "llm",
                "verifier": {"correspondence_ok": True, "breakdown_ok": True},
            }
        ]

    async def fake_compile_with_qa(
        ir,
        calibration,
        personal_context,
        analogies_list,
        llm,
        paths,
        *,
        paper_id,
        explainer_id,
        cache=None,
        vendor_dir=None,
    ):
        html = (
            "<!doctype html><html><head>"
            f'<meta http-equiv="Content-Security-Policy" content="{ARTIFACT_CSP}">'
            "</head><body data-personal=\"true\">"
            f"<h1>Personal explainer for {paper_id}</h1>"
            f"<p data-explainer=\"{explainer_id}\">personal context</p>"
            "</body></html>"
        )
        public_html = (
            "<!doctype html><html><head>"
            f'<meta http-equiv="Content-Security-Policy" content="{ARTIFACT_CSP}">'
            "</head><body data-personal=\"false\">"
            f"<h1>Public explainer for {paper_id}</h1>"
            "</body></html>"
        )
        return {
            "html": html,
            "public_html": public_html,
            "blueprint": {"title": "Scaling Laws"},
            "qa_report": {
                "ok": True,
                "size_bytes": len(html.encode("utf-8")),
                "warnings": [],
            },
            "warnings": [],
        }

    monkeypatch.setattr(parser_pdf, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(multimodal, "enrich_paper_ir", fake_enrich)
    monkeypatch.setattr(analogies, "generate_analogies", fake_generate_analogies)
    monkeypatch.setattr(compiler, "compile_with_qa", fake_compile_with_qa)
    return SimpleNamespace(tmp_path=tmp_path)


@pytest.fixture()
def papers_env(patched_pipeline):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo
    from app.main import create_app

    settings = Settings(
        db_path=":memory:",
        papers_dir=str(patched_pipeline.tmp_path / "papers"),
        cookie_secure=False,
        paper_ticket_secret="test-secret",
        model="",
        provider="",
        scheduler_enabled=False,
        awareness_enabled=False,
    )
    app = create_app(settings)
    app.state.paper_service.set_llm(FakeLLM())
    with TestClient(app) as client:
        users = UserRepo(app.state.db)
        users.create("u1", user_id="u1")
        users.create("u2", user_id="u2")
        pairing = PairingService(app.state.db)
        token1 = pairing.exchange(pairing.create_code("u1"), "dev-1").token
        token2 = pairing.exchange(pairing.create_code("u2"), "dev-2").token
        yield SimpleNamespace(
            client=client,
            app=app,
            headers={"Authorization": f"Bearer {token1}"},
            other_headers={"Authorization": f"Bearer {token2}"},
        )


def _wait_status(client, headers, paper_id, wanted, timeout=10.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        response = client.get(f"/v1/papers/{paper_id}", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()["paper"]
        if last["status"] in wanted:
            return last, response.json()
        if last["status"] == "failed":
            raise AssertionError(f"paper failed: {last}")
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {wanted}; last={last}")


def test_auth_required_and_foreign_scoping(papers_env):
    client = papers_env.client
    assert client.get("/v1/papers").status_code == 401
    assert client.get("/v1/papers/config").status_code == 401
    assert client.post("/v1/papers", json={"input": "1706.03762"}).status_code == 401

    listed = client.get("/v1/papers", headers=papers_env.headers)
    assert listed.status_code == 200
    assert listed.json() == {"papers": []}
    other = client.get("/v1/papers", headers=papers_env.other_headers)
    assert other.status_code == 200
    assert other.json() == {"papers": []}


def test_upload_ingest_calibrate_compile_media_and_privacy(papers_env):
    client = papers_env.client
    headers = papers_env.headers
    other_headers = papers_env.other_headers
    service = papers_env.app.state.paper_service

    # Config reports the injected model as configured and exposes caps.
    config = client.get("/v1/papers/config", headers=headers)
    assert config.status_code == 200
    cfg = config.json()
    assert cfg["configured"] is True
    assert cfg["caps"]["max_pdf_bytes"] > 0
    assert cfg["caps"]["max_pages"] > 0
    assert cfg["caps"]["max_chunks"] > 0

    # Bad inputs are rejected.
    bad = client.post("/v1/papers", headers=headers, json={"input": "hello world"})
    assert bad.status_code == 400
    empty_id = client.post("/v1/papers", headers=headers, json={})
    assert empty_id.status_code in (400, 422)

    # Upload + full ingest through the real TaskEngine action DAG.
    upload = client.post(
        "/v1/papers/upload",
        headers=headers,
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
        data={"title": ""},
    )
    assert upload.status_code == 201, upload.text
    created = upload.json()
    assert created["source_kind"] == "pdf"
    assert created["status"] in ("queued", "acquiring", "parsing", "analyzing")
    paper_id = created["id"]

    paper, detail = _wait_status(client, headers, paper_id, {"needs_calibration"})
    assert paper["title"] == "Scaling Laws"
    assert paper["authors"] == ["Ada Lovelace", "Alan Turing"]
    assert paper["explainer_ready"] is False
    assert paper["progress"] == 1.0
    assert detail["metadata"]["title"] == "Scaling Laws"
    assert detail["structural"]["mechanism_summary"]
    assert len(detail["prerequisites"]) >= 2
    # Post-enrichment normalization canonicalizes enriched prerequisite DAG ids.
    prereq_by_id = {p["concept_id"]: p for p in detail["prerequisites"]}
    assert prereq_by_id["concept:attention"]["depends_on"] == ["concept:linear-algebra"]
    assert detail["tables"] and detail["equations"]
    assert detail["figures"] and detail["figures"][0]["id"] == "fig_1"
    image_url = detail["figures"][0]["image_url"]
    assert image_url and image_url.startswith("/v1/papers/media/")
    assert "crop_relpath" not in detail["figures"][0]

    # Signed crop media route needs no device auth and carries safe headers.
    crop_response = client.get(image_url)
    assert crop_response.status_code == 200
    assert crop_response.content == PNG_BYTES
    assert crop_response.headers["content-type"].startswith("image/png")
    assert crop_response.headers["x-content-type-options"] == "nosniff"
    assert "private" in crop_response.headers["cache-control"]

    # Foreign users cannot read the paper or its IR.
    assert client.get(f"/v1/papers/{paper_id}", headers=other_headers).status_code == 404
    assert client.get(f"/v1/papers/{paper_id}/ir", headers=other_headers).status_code == 404
    assert client.get("/v1/papers", headers=other_headers).json() == {"papers": []}
    ir_response = client.get(f"/v1/papers/{paper_id}/ir", headers=headers)
    assert ir_response.status_code == 200
    assert ir_response.json()["metadata"]["title"] == "Scaling Laws"

    # Compiling before a calibration vector is a 409.
    no_cal = client.post(f"/v1/papers/{paper_id}/explainers", headers=headers, json={})
    assert no_cal.status_code == 409
    assert no_cal.json()["detail"] == "calibration_required"

    # Calibration: start wizard, answer goal + anchor steps, then quick override.
    cal_state = client.get(f"/v1/papers/{paper_id}/calibration", headers=headers)
    assert cal_state.status_code == 200
    assert cal_state.json()["available"] is False
    assert cal_state.json()["vector"] is None

    start = client.post(
        f"/v1/papers/{paper_id}/calibration/start",
        headers=headers,
        json={"include_journal": False},
    )
    assert start.status_code == 200, start.text
    wizard = start.json()
    calibration_id = wizard["calibration_id"]
    first_step = wizard["first_step"]
    assert first_step["kind"] == "goal"

    answered = client.post(
        f"/v1/papers/{paper_id}/calibration/answer",
        headers=headers,
        json={
            "calibration_id": calibration_id,
            "step_id": first_step["step_id"],
            "answer": {"goal": "overview"},
        },
    )
    assert answered.status_code == 200, answered.text
    assert answered.json()["done"] is False
    anchor_step = answered.json()["next_step"]
    assert anchor_step["kind"] in ("anchor", "anchor_domains")

    anchor = client.post(
        f"/v1/papers/{paper_id}/calibration/answer",
        headers=headers,
        json={
            "calibration_id": calibration_id,
            "step_id": anchor_step["step_id"],
            "answer": {"domains": ["control_theory"]},
        },
    )
    assert anchor.status_code == 200, anchor.text
    assert anchor.json()["done"] is False

    # Foreign user cannot answer this paper's calibration.
    foreign_answer = client.post(
        f"/v1/papers/{paper_id}/calibration/answer",
        headers=other_headers,
        json={
            "calibration_id": calibration_id,
            "step_id": anchor.json()["next_step"]["step_id"],
            "answer": {"option_index": 0},
        },
    )
    assert foreign_answer.status_code == 404

    override = client.post(
        f"/v1/papers/{paper_id}/calibration/override",
        headers=headers,
        json={
            "depth_tier": "first_principles",
            "goal": "first_principles",
            "anchor_domains": ["control_theory"],
        },
    )
    assert override.status_code == 200, override.text
    override_body = override.json()
    assert override_body["done"] is True
    assert override_body["vector"]["depth_tier"] == "first_principles"
    assert override_body["summary"]["status"] == "completed"

    cal_after = client.get(f"/v1/papers/{paper_id}/calibration", headers=headers)
    assert cal_after.json()["available"] is True
    assert cal_after.json()["vector"]["depth_tier"] == "first_principles"

    # Compile via the TaskEngine DAG.
    compiled = client.post(
        f"/v1/papers/{paper_id}/explainers", headers=headers, json={}
    )
    assert compiled.status_code == 202, compiled.text
    compiled_body = compiled.json()
    assert compiled_body["status"] == "compiling"
    assert compiled_body["explainer_id"].startswith("exp_")
    ready_paper, ready_detail = _wait_status(
        client, headers, paper_id, {"ready"}
    )
    explainer_id = ready_paper["explainer_id"]
    assert explainer_id == compiled_body["explainer_id"]
    assert explainer_id and ready_paper["explainer_ready"] is True
    assert ready_detail["metadata"]["title"] == "Scaling Laws"
    assert "warnings" in ready_detail
    assert ready_detail["quality_tier"] == "born_digital"
    assert "source_format" in ready_detail
    assert ready_detail["last_failed_stage"] is None
    assert ready_detail["calibration"]["include_journal"] is False
    explainers = ready_detail["explainers"]
    assert len(explainers) == 1
    exp = explainers[0]
    assert exp["explainer_id"] == explainer_id
    assert exp["qa_ok"] is True
    assert exp["public_available"] is True
    assert "blueprint_source" in exp
    assert "warnings" in exp
    assert exp["size_bytes"] > 0
    assert exp["view_url"] == f"/papers/view?id={paper_id}&explainer={explainer_id}"
    assert exp["view_token_url"].endswith(
        f"/v1/papers/{paper_id}/explainers/{explainer_id}/view-token"
    )
    assert exp["download_url"].endswith("/download")
    assert exp["public_download_url"].endswith("/download?strip_personal=1")
    assert ready_detail["latest_explainer"] == exp

    listed_explainers = client.get(
        f"/v1/papers/{paper_id}/explainers", headers=headers
    )
    assert listed_explainers.status_code == 200
    assert [e["explainer_id"] for e in listed_explainers.json()["explainers"]] == [
        explainer_id
    ]

    # Signed artifact iframe token -> HTML with CSP/no-store/nosniff headers.
    view_token = client.get(
        f"/v1/papers/{paper_id}/explainers/{explainer_id}/view-token",
        headers=headers,
    )
    assert view_token.status_code == 200, view_token.text
    token_body = view_token.json()
    assert token_body["explainer_id"] == explainer_id
    assert token_body["paper_id"] == paper_id
    assert token_body["qa_ok"] is True
    assert token_body["public_available"] is True
    assert isinstance(token_body["expires_at"], int) and token_body["expires_at"] > int(time.time())
    assert token_body["size_bytes"] > 0
    assert token_body["url"] == f"/v1/papers/media/{token_body['token']}"

    html_response = client.get(token_body["url"])
    assert html_response.status_code == 200
    assert "Personal explainer" in html_response.text
    assert html_response.headers["content-security-policy"] == ARTIFACT_CSP
    assert html_response.headers["x-content-type-options"] == "nosniff"
    assert html_response.headers["cache-control"] == "private, no-store"
    assert html_response.headers["referrer-policy"] == "no-referrer"

    # strip_personal=true issues a public_artifact token.
    public_token_resp = client.get(
        f"/v1/papers/{paper_id}/explainers/{explainer_id}/view-token",
        headers=headers,
        params={"strip_personal": "true"},
    )
    assert public_token_resp.status_code == 200
    public_html = client.get(public_token_resp.json()["url"])
    assert public_html.status_code == 200
    assert "Public explainer" in public_html.text
    assert "personal context" not in public_html.text

    # Native download token -> attachment URL usable by an external browser
    # (Android WebView ignores blob downloads); personal/public variants stay
    # signed and scoped.
    for strip, expected_text, forbidden, expected_name in (
        ("false", "Personal explainer", "Public explainer", "scaling-laws-explainer.html"),
        ("true", "Public explainer", "personal context", "scaling-laws-explainer-public.html"),
    ):
        dl_token_resp = client.get(
            f"/v1/papers/{paper_id}/explainers/{explainer_id}/download-token",
            headers=headers,
            params={"strip_personal": strip},
        )
        assert dl_token_resp.status_code == 200, dl_token_resp.text
        dl_token = dl_token_resp.json()
        assert dl_token["url"].startswith("/v1/papers/media/")
        assert dl_token["filename"] == expected_name
        assert dl_token["strip_personal"] is (strip == "true")
        assert dl_token["qa_ok"] is True
        assert dl_token["public_available"] is True
        assert isinstance(dl_token["expires_at"], int) and dl_token["expires_at"] > int(time.time())
        attachment = client.get(dl_token["url"])
        assert attachment.status_code == 200
        assert expected_text in attachment.text
        assert forbidden not in attachment.text
        assert f'attachment; filename="{expected_name}"' in (
            attachment.headers["content-disposition"]
        )
        assert attachment.headers["content-security-policy"] == ARTIFACT_CSP
        assert attachment.headers["x-content-type-options"] == "nosniff"

    # Tampered tokens and signed traversal crops are rejected.
    tampered = token_body["token"][:-1] + ("A" if token_body["token"][-1] != "A" else "B")
    assert client.get(f"/v1/papers/media/{tampered}").status_code == 403
    bad_crop_token = service.tokens.issue(
        "crop", "u1", paper_id, relpath="crops/../ir.json"
    )
    assert client.get(f"/v1/papers/media/{bad_crop_token}").status_code == 403
    bad_prefix_token = service.tokens.issue("crop", "u1", paper_id, relpath="ir.json")
    assert client.get(f"/v1/papers/media/{bad_prefix_token}").status_code == 403

    # Foreign user cannot mint tokens or download.
    assert (
        client.get(
            f"/v1/papers/{paper_id}/explainers/{explainer_id}/view-token",
            headers=other_headers,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/papers/{paper_id}/explainers/{explainer_id}/download",
            headers=other_headers,
        ).status_code
        == 404
    )

    # Authenticated downloads: personal and strip_personal variants.
    download = client.get(
        f"/v1/papers/{paper_id}/explainers/{explainer_id}/download",
        headers=headers,
    )
    assert download.status_code == 200
    assert "Personal explainer" in download.text
    assert (
        download.headers["content-disposition"]
        == 'attachment; filename="scaling-laws-explainer.html"'
    )
    assert download.headers["content-security-policy"] == ARTIFACT_CSP
    assert download.headers["x-content-type-options"] == "nosniff"
    public_download = client.get(
        f"/v1/papers/{paper_id}/explainers/{explainer_id}/download",
        headers=headers,
        params={"strip_personal": "true"},
    )
    assert public_download.status_code == 200
    assert "Public explainer" in public_download.text
    assert "personal context" not in public_download.text

    # Telemetry events: valid, unsupported, and oversized payloads.
    event = client.post(
        f"/v1/papers/{paper_id}/events",
        headers=headers,
        json={
            "explainer_id": explainer_id,
            "event_type": "QUIZ_ANSWER",
            "payload": {"correct": True, "concept_id": "concept:attention"},
        },
    )
    assert event.status_code == 200
    assert event.json() == {"ok": True}
    bad_event = client.post(
        f"/v1/papers/{paper_id}/events",
        headers=headers,
        json={"explainer_id": explainer_id, "event_type": "NOT_REAL", "payload": {}},
    )
    assert bad_event.status_code == 400
    huge_event = client.post(
        f"/v1/papers/{paper_id}/events",
        headers=headers,
        json={
            "explainer_id": explainer_id,
            "event_type": "CONFUSION_SIGNAL",
            "payload": {"blob": "x" * 70_000},
        },
    )
    assert huge_event.status_code == 413

    # Insights stay in papers.db unless save_to_memory is explicitly true.
    insight_node = client.post(
        f"/v1/papers/{paper_id}/insights",
        headers=headers,
        json={
            "explainer_id": explainer_id,
            "analogy_id": "analogy:fake",
            "schema_tag": "feedback_loop",
            "section_id": "sec_001",
            "text": "Scaling behaves like a feedback loop.",
            "save_to_memory": False,
        },
    )
    assert insight_node.status_code == 200, insight_node.text
    assert insight_node.json()["ok"] is True
    assert insight_node.json()["saved_to_memory"] is False
    assert insight_node.json()["schema_tag"] == "feedback_loop"
    assert insight_node.json()["section_id"] == "sec_001"
    assert insight_node.json()["explainer_id"] == explainer_id
    assert insight_node.json()["analogy_id"] == "analogy:fake"
    memories_before = papers_env.app.state.db.execute(
        "SELECT COUNT(*) FROM memories WHERE user_id = ?", ("u1",)
    ).fetchone()[0]
    assert memories_before == 0

    insight_memory = client.post(
        f"/v1/papers/{paper_id}/insights",
        headers=headers,
        json={
            "explainer_id": explainer_id,
            "text": "Save this confirmed insight about scaling.",
            "save_to_memory": True,
        },
    )
    assert insight_memory.status_code == 200, insight_memory.text
    assert insight_memory.json()["saved_to_memory"] is True
    memory_row = papers_env.app.state.db.execute(
        "SELECT source, user_confirmed, content FROM memories WHERE user_id = ?",
        ("u1",),
    ).fetchone()
    assert memory_row is not None
    assert memory_row["source"] == "paper_explainer"
    assert memory_row["user_confirmed"] == 1
    assert "confirmed insight" in memory_row["content"]

    foreign_insight = client.post(
        f"/v1/papers/{paper_id}/insights",
        headers=other_headers,
        json={"text": "foreign write", "save_to_memory": False},
    )
    assert foreign_insight.status_code == 404

    listed_insights = client.get(
        f"/v1/papers/{paper_id}/insights", headers=headers
    )
    assert listed_insights.status_code == 200, listed_insights.text
    insights_rows = listed_insights.json()["insights"]
    assert len(insights_rows) == 2
    assert all(
        {"id", "text", "schema_tag", "section_id", "created_at"} <= set(r)
        for r in insights_rows
    )
    assert (
        client.get(f"/v1/papers/{paper_id}/insights", headers=other_headers).status_code
        == 404
    )

    # Read-only search/mastery/analogies endpoints + explainer card source.
    search = client.get(
        "/v1/papers/search", headers=headers, params={"q": "scaling"}
    )
    assert search.status_code == 200, search.text
    search_body = search.json()
    assert search_body["results"]
    cards = search_body["cards"]
    assert cards and cards[0]["type"] == "paper_explainer"
    assert cards[0]["paperId"] == paper_id
    assert cards[0]["explainerId"] == explainer_id
    assert cards[0]["href"] == f"/papers/view?id={paper_id}&explainer={explainer_id}"
    assert set(cards[0]) == {
        "type",
        "paperId",
        "explainerId",
        "title",
        "subtitle",
        "href",
    }

    mastery = client.get("/v1/papers/mastery", headers=headers)
    assert mastery.status_code == 200
    assert "summary" in mastery.json()
    assert "concepts" in mastery.json()

    analogies = client.get(
        "/v1/papers/analogies", headers=headers, params={"paper_id": paper_id}
    )
    assert analogies.status_code == 200
    assert analogies.json()["paper_id"] == paper_id
    assert "analogies" in analogies.json()

    # An abandoned newer in-progress calibration must not shadow the completed
    # calibration vector or overwrite its fields when reading calibration state.
    abandoned = client.post(
        f"/v1/papers/{paper_id}/calibration/start",
        headers=headers,
        json={"include_journal": True},
    )
    assert abandoned.status_code == 200, abandoned.text
    abandoned_id = abandoned.json()["calibration_id"]
    cal_mixed = client.get(f"/v1/papers/{paper_id}/calibration", headers=headers).json()
    assert cal_mixed["available"] is True
    assert cal_mixed["calibration"]["status"] == "completed"
    assert cal_mixed["calibration"]["calibration_id"] != abandoned_id
    assert cal_mixed["calibration"]["include_journal"] is False
    assert cal_mixed["calibration"]["in_progress"]["calibration_id"] == abandoned_id
    assert cal_mixed["calibration"]["in_progress"]["include_journal"] is True
    recompiled = client.post(
        f"/v1/papers/{paper_id}/explainers", headers=headers, json={}
    )
    assert recompiled.status_code == 202, recompiled.text
    ready_again, detail_again = _wait_status(
        client, headers, paper_id, {"ready"}
    )
    assert ready_again["explainer_id"] != explainer_id
    assert len(detail_again["explainers"]) == 2


def test_arxiv_input_uses_source_first_parse(papers_env, monkeypatch):
    from app.modules.papers import acquire, parser_source

    client = papers_env.client
    headers = papers_env.headers
    app = papers_env.app
    service = app.state.paper_service
    calls = {"arxiv": 0, "acquire": 0}

    async def fake_acquire(raw_input, paths, paper_id, *, settings=None, client=None):
        calls["acquire"] += 1
        paths.source_html_path(paper_id).write_text("<html></html>", encoding="utf-8")
        paths.source_pdf_path(paper_id).write_bytes(PDF_BYTES)
        return {
            "metadata": {
                "title": "Attention Is All You Need",
                "authors": ["A. Author"],
                "abstract": "Transformers improve translation.",
                "year": "2017",
                "doi": "",
                "arxiv_id": "1706.03762",
            },
            "source_kind": "arxiv",
            "source_ref": "1706.03762",
            "source_url": "https://arxiv.org/abs/1706.03762",
            "source_format": "arxiv_html",
            "pdf_relpath": f"{paper_id}/source/source.pdf",
            "html_relpath": f"{paper_id}/source/source.html",
            "xml_relpath": None,
            "pdf_sha256": "a" * 64,
            "warnings": ["html used"],
        }

    def fake_parse_html(html, *, paper_id):
        calls["arxiv"] += 1
        return {
            "paper_id": paper_id,
            "metadata": {
                "title": "Attention Is All You Need",
                "authors": ["A. Author"],
                "abstract": "Transformers improve translation.",
                "year": "2017",
            },
            "source": {"kind": "arxiv_html", "parser": "fake_html"},
            "sections": [
                {
                    "id": "sec_001",
                    "title": "Introduction",
                    "level": 1,
                    "page": 1,
                    "blocks": ["blk_0001"],
                }
            ],
            "blocks": [
                {
                    "id": "blk_0001",
                    "type": "paragraph",
                    "text": "Transformers improve translation.",
                    "page": 1,
                    "bbox": [1, 2, 30, 40],
                }
            ],
            "equations": [
                {
                    "id": "eq_1",
                    "label": "(1)",
                    "raw_latex": "y = x",
                    "context": "Transformers improve translation.",
                    "page": 1,
                }
            ],
        }

    monkeypatch.setattr(acquire, "acquire_paper", fake_acquire)
    monkeypatch.setattr(parser_source, "parse_arxiv_html", fake_parse_html)

    created = client.post(
        "/v1/papers", headers=headers, json={"input": "1706.03762"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["source_kind"] == "arxiv"
    paper_id = body["id"]

    paper, detail = _wait_status(client, headers, paper_id, {"needs_calibration"})
    assert calls["acquire"] == 1
    assert calls["arxiv"] == 1
    assert paper["title"] == "Attention Is All You Need"
    assert detail["metadata"]["arxiv_id"] == "1706.03762"
    # Source-first block/equation plus PDF figure were merged.
    assert detail["equations"]
    assert detail["figures"]
    assert "html used" in json.loads(
        app.state.db.execute(
            "SELECT meta_json FROM papers WHERE id = ?", (paper_id,)
        ).fetchone()["meta_json"]
    )["warnings"]

    # Retry is blocked while active and re-runs from existing sources otherwise.
    retry = client.post(f"/v1/papers/{paper_id}/ingest/retry", headers=headers)
    assert retry.status_code == 200, retry.text
    assert retry.json()["ok"] is True
    _wait_status(client, headers, paper_id, {"needs_calibration"})
    assert calls["acquire"] == 1
    assert service.get_paper(paper_id, "u1")["status"] == "needs_calibration"


def test_ingest_failure_preserves_acquired_metadata(papers_env, monkeypatch):
    from app.modules.papers import acquire, parser_pdf

    client = papers_env.client
    headers = papers_env.headers
    service = papers_env.app.state.paper_service

    async def fake_acquire(raw_input, paths, paper_id, *, settings=None, client=None):
        paths.source_pdf_path(paper_id).write_bytes(PDF_BYTES)
        return {
            "metadata": {
                "title": "Attention Is All You Need",
                "authors": ["A. Author"],
                "abstract": "Transformers improve translation.",
                "year": "2017",
                "doi": "10.1000/mock.doi",
                "arxiv_id": "1706.03762",
                "categories": ["cs.CL"],
            },
            "source_kind": "arxiv",
            "source_ref": "1706.03762",
            "source_url": "https://arxiv.org/abs/1706.03762",
            "source_format": "pdf",
            "pdf_relpath": f"{paper_id}/source/source.pdf",
            "html_relpath": None,
            "xml_relpath": None,
            "pdf_sha256": "b" * 64,
            "warnings": [],
        }

    async def boom(*args, **kwargs):
        raise RuntimeError("parse boom")

    monkeypatch.setattr(acquire, "acquire_paper", fake_acquire)
    monkeypatch.setattr(parser_pdf, "parse_pdf", boom)

    created = client.post(
        "/v1/papers", headers=headers, json={"input": "1706.03762"}
    )
    assert created.status_code == 201, created.text
    paper_id = created.json()["id"]
    deadline = time.time() + 10.0
    detail = None
    while time.time() < deadline:
        response = client.get(f"/v1/papers/{paper_id}", headers=headers)
        assert response.status_code == 200, response.text
        detail = response.json()
        if detail["paper"]["status"] == "failed":
            break
        time.sleep(0.05)
    else:
        raise AssertionError(f"timed out waiting for failed ingest; detail={detail}")
    assert detail["paper"]["last_failed_stage"] == "parsing"
    assert "parse boom" in str(detail["paper"]["error"] or "")
    stored_meta = service.get_paper(paper_id, "u1")["meta"]
    assert stored_meta["metadata"]["year"] == "2017"
    assert stored_meta["metadata"]["abstract"] == "Transformers improve translation."
    assert stored_meta["metadata"]["doi"] == "10.1000/mock.doi"
    assert stored_meta["metadata"]["categories"] == ["cs.CL"]


def test_uploaded_pdf_creation_date_not_authoritative_over_arxiv_year(
    papers_env, monkeypatch
):
    try:
        import pymupdf as fitz
    except Exception:  # pragma: no cover - older fitz shim
        import fitz  # type: ignore
    from app.modules.papers import acquire

    client = papers_env.client
    headers = papers_env.headers
    service = papers_env.app.state.paper_service

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 90), "Attention Is All You Need", fontsize=16, fontname="hebo")
    page.insert_text(
        (72, 122), "arXiv:1706.03762v7 [cs.CL] 12 Jun 2017", fontsize=10, fontname="helv"
    )
    doc.set_metadata(
        {
            "title": "Attention Is All You Need",
            "author": "Alex Example",
            "creationDate": "D:20240101000000Z",
        }
    )
    pdf_bytes = doc.tobytes()
    doc.close()

    async def no_enrichment(metadata, **kwargs):
        return dict(metadata)

    monkeypatch.setattr(acquire, "enrich_uploaded_metadata", no_enrichment)
    upload = client.post(
        "/v1/papers/upload",
        headers=headers,
        files={"file": ("attention.pdf", pdf_bytes, "application/pdf")},
    )
    assert upload.status_code == 201, upload.text
    paper_id = upload.json()["id"]
    _wait_status(client, headers, paper_id, {"needs_calibration"})

    detail = client.get(f"/v1/papers/{paper_id}", headers=headers).json()
    assert detail["metadata"]["arxiv_id"] == "1706.03762"
    assert detail["metadata"]["year"] == "2017"
    ir_body = client.get(f"/v1/papers/{paper_id}/ir", headers=headers).json()
    assert ir_body["metadata"]["year"] == "2017"
    assert ir_body["metadata"]["year_source"] == "arxiv_id"
    assert ir_body["metadata"]["pdf_date_year"] == "2024"
    stored_meta = service.get_paper(paper_id, "u1")["meta"]
    assert stored_meta["metadata"]["year"] == "2017"
    assert stored_meta["metadata"]["pdf_date_year"] == "2024"


def test_insight_metadata_contract_and_consolidation_merge(papers_env):
    from app.modules.papers import consolidate as consolidate_mod

    client = papers_env.client
    headers = papers_env.headers
    service = papers_env.app.state.paper_service

    row = service.create_paper(
        "u1",
        "pdf",
        "manual-insight-paper",
        title="Insight Metadata Paper",
        meta={"metadata": {"title": "Insight Metadata Paper"}},
    )
    paper_id = row["id"]
    service.graph.save_explainer(
        "exp_insight",
        paper_id=paper_id,
        user_id="u1",
        html_relpath=f"{paper_id}/explainers/exp_insight.html",
        qa_report={"ok": True},
    )

    text = "Feedback loops stabilize scaling."
    saved = client.post(
        f"/v1/papers/{paper_id}/insights",
        headers=headers,
        json={
            "explainer_id": "exp_insight",
            "analogy_id": "analogy:cf",
            "schema_tag": "feedback_loop",
            "section_id": "sec_002",
            "text": text,
            "save_to_memory": True,
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["ok"] is True
    assert body["saved_to_memory"] is True
    assert body["schema_tag"] == "feedback_loop"
    assert body["section_id"] == "sec_002"
    assert body["explainer_id"] == "exp_insight"
    assert body["analogy_id"] == "analogy:cf"
    memory_row = papers_env.app.state.db.execute(
        "SELECT source, user_confirmed, content FROM memories WHERE user_id = ?",
        ("u1",),
    ).fetchone()
    assert memory_row is not None
    assert memory_row["source"] == "paper_explainer"
    assert memory_row["user_confirmed"] == 1
    assert memory_row["content"] == text

    rows = client.get(
        f"/v1/papers/{paper_id}/insights", headers=headers
    ).json()["insights"]
    listed = next(item for item in rows if item["text"] == text)
    assert listed["schema_tag"] == "feedback_loop"
    assert listed["section_id"] == "sec_002"
    assert listed["explainer_id"] == "exp_insight"
    assert listed["analogy_id"] == "analogy:cf"
    assert listed["title"] == text[:60]

    # A later duplicate telemetry event for the same text must merge/preserve
    # the metadata captured by the direct save instead of overwriting it.
    event = client.post(
        f"/v1/papers/{paper_id}/events",
        headers=headers,
        json={
            "explainer_id": "exp_insight",
            "event_type": "SAVE_INSIGHT",
            "payload": {"text": text, "title": "Renamed insight"},
        },
    )
    assert event.status_code == 200, event.text
    counts = consolidate_mod.process_pending_telemetry(
        service.graph, service.app_db, user_id="u1"
    )
    assert counts["failed"] == 0
    node = service.graph.get_node(body["node_id"])
    payload = node["json_payload"]
    assert payload["schema_tag"] == "feedback_loop"
    assert payload["section_id"] == "sec_002"
    assert payload["explainer_id"] == "exp_insight"
    assert payload["analogy_id"] == "analogy:cf"
    assert payload["title"] == "Renamed insight"

    # Conversely, a telemetry event can fill in metadata missing from a direct save.
    text2 = "Attention weights values by similarity."
    direct2 = client.post(
        f"/v1/papers/{paper_id}/insights",
        headers=headers,
        json={
            "explainer_id": "exp_insight",
            "text": text2,
            "save_to_memory": False,
        },
    )
    assert direct2.status_code == 200, direct2.text
    node2_id = direct2.json()["node_id"]
    event2 = client.post(
        f"/v1/papers/{paper_id}/events",
        headers=headers,
        json={
            "event_type": "SAVE_INSIGHT",
            "payload": {
                "text": text2,
                "schema_tag": "attention",
                "section_id": "sec_004",
                "analogy_id": "analogy:new",
            },
        },
    )
    assert event2.status_code == 200, event2.text
    counts2 = consolidate_mod.process_pending_telemetry(
        service.graph, service.app_db, user_id="u1"
    )
    assert counts2["failed"] == 0
    payload2 = service.graph.get_node(node2_id)["json_payload"]
    assert payload2["schema_tag"] == "attention"
    assert payload2["section_id"] == "sec_004"
    assert payload2["analogy_id"] == "analogy:new"
    assert payload2["explainer_id"] == "exp_insight"

    # Bounded metadata lengths are validated at the API boundary.
    oversized = client.post(
        f"/v1/papers/{paper_id}/insights",
        headers=headers,
        json={"text": "tag too long", "schema_tag": "x" * 121},
    )
    assert oversized.status_code == 422


def test_upload_rejections_and_config_cap(tmp_path):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo
    from app.main import create_app

    settings = Settings(
        db_path=":memory:",
        papers_dir=str(tmp_path / "papers"),
        cookie_secure=False,
        paper_ticket_secret="cap-secret",
        paper_max_pdf_bytes=64,
        paper_max_pages=3,
        paper_max_chunks=5,
        model="",
        provider="",
        scheduler_enabled=False,
    )
    app = create_app(settings)
    app.state.paper_service.set_llm(FakeLLM())
    with TestClient(app) as client:
        users = UserRepo(app.state.db)
        users.create("u1", user_id="u1")
        pairing = PairingService(app.state.db)
        token = pairing.exchange(pairing.create_code("u1"), "dev").token
        headers = {"Authorization": f"Bearer {token}"}

        config = client.get("/v1/papers/config", headers=headers)
        assert config.status_code == 200
        caps = config.json()["caps"]
        assert caps == {
            "max_pdf_bytes": 64,
            "max_pages": 3,
            "max_chunks": 5,
        }

        not_pdf = client.post(
            "/v1/papers/upload",
            headers=headers,
            files={"file": ("notes.txt", b"hello world", "text/plain")},
        )
        assert not_pdf.status_code == 400
        assert "not a PDF" in not_pdf.json()["detail"]

        empty = client.post(
            "/v1/papers/upload",
            headers=headers,
            files={"file": ("empty.pdf", b"", "application/pdf")},
        )
        assert empty.status_code == 400

        too_big = client.post(
            "/v1/papers/upload",
            headers=headers,
            files={"file": ("big.pdf", b"%PDF-1.4\n" + b"x" * 128, "application/pdf")},
        )
        assert too_big.status_code == 413
        assert client.get("/v1/papers", headers=headers).json() == {"papers": []}


def test_invalid_paper_model_fails_loudly(tmp_path, monkeypatch):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo
    from app.main import create_app

    settings = Settings(
        db_path=":memory:",
        papers_dir=str(tmp_path / "papers"),
        cookie_secure=False,
        paper_ticket_secret="model-secret",
        paper_provider="opencode_go",
        paper_model="deepseek-v4.1-flash",
        paper_vision_model="deepseek-v4.1-flash",
        model="",
        provider="",
        scheduler_enabled=False,
    )
    app = create_app(settings)
    service = app.state.paper_service
    service._registry = FakeRegistry()
    service.set_llm(None)
    with TestClient(app) as client:
        users = UserRepo(app.state.db)
        users.create("u1", user_id="u1")
        pairing = PairingService(app.state.db)
        token = pairing.exchange(pairing.create_code("u1"), "dev").token
        headers = {"Authorization": f"Bearer {token}"}

        config = client.get("/v1/papers/config", headers=headers)
        assert config.status_code == 200
        body = config.json()
        assert body["configured"] is False
        assert "not a valid model ID" in body["error"]
        assert "API key is not expired" in body["error"]

        created = client.post(
            "/v1/papers", headers=headers, json={"input": "1706.03762"}
        )
        assert created.status_code == 502
        detail = created.json()["detail"]
        assert "not a valid model ID" in detail
        assert "API key is not expired" in detail
        # Preflight failure happens before a registry row is created.
        assert client.get("/v1/papers", headers=headers).json() == {"papers": []}


def test_consolidation_job_seeded_idempotently(db):
    created = ensure_paper_consolidation_job(db, "UTC")
    assert len(created) == 1
    again = ensure_paper_consolidation_job(db, "UTC")
    assert again == []
    from app.db.repositories.jobs import JobRepo

    jobs = [j for j in JobRepo(db).list() if j.idempotency_key == "papers.consolidate.v1"]
    assert len(jobs) == 1
    job = jobs[0]
    assert job.schedule == "*/30 * * * *"
    assert job.enabled == 1
    assert job.next_run
    assert job.workflow_json == {
        "steps": [
            {"type": "tool", "tool": "paper_consolidate", "arguments": {}}
        ]
    }


def test_prompt_includes_papers_instruction_only_when_tool_present():
    prompt = build_system_prompt(
        None, [], tools_enabled=True, tool_names={"papers_search"}
    )
    assert PAPERS_INSTRUCTION in prompt
    plain = build_system_prompt(None, [], tools_enabled=True, tool_names={"http_ping"})
    assert PAPERS_INSTRUCTION not in plain


class _CardProvider:
    name = "tool"

    async def stream_chat(self, request):
        if any(message.role == "tool" for message in request.messages):
            yield StreamEvent.token("Here is the paper card.")
            yield StreamEvent.done("stop")
            return
        yield StreamEvent.tool_call_delta(
            0, "call_1", "papers_search", json.dumps({"query": "scaling"})
        )
        yield StreamEvent.done("tool_calls")


async def test_paper_explainer_card_allowlisted_and_deduped(db):
    paper_card = {
        "type": "paper_explainer",
        "paperId": "p_1",
        "explainerId": "exp_1",
        "title": "Scaling Laws",
        "subtitle": "Ada Lovelace",
        "href": "/papers/view?id=p_1&explainer=exp_1",
    }
    cards = [
        # Extra fields must never reach the persisted message.
        {**paper_card, "crop_relpath": "crops/secret.png", "html": "<script>"},
        # Duplicate paper/explainer pair is deduped.
        dict(paper_card),
        # Missing ids, unsafe hrefs, and unknown types are dropped.
        {**paper_card, "paperId": "", "explainerId": "exp_x"},
        {**paper_card, "paperId": "p_2", "explainerId": "exp_2", "href": "javascript:alert(1)"},
        {**paper_card, "paperId": "p_3", "explainerId": "exp_3", "href": "//evil.example/x"},
        {
            "type": "movement_route",
            "activityId": "act_1",
            "title": "Walk",
            "subtitle": "1 km",
            "href": "/movement/session?id=act_1",
            "lat": 12.9,
        },
        {
            "type": "unknown_card",
            "paperId": "p_9",
            "explainerId": "exp_9",
            "href": "/x",
        },
        {
            **paper_card,
            "paperId": "p_4",
            "explainerId": "exp_4",
            "href": "/papers/view?id=p_4&explainer=exp_4",
        },
        {
            **paper_card,
            "paperId": "p_5",
            "explainerId": "exp_5",
            "href": "/papers/view?id=p_5&explainer=exp_5",
        },
    ]

    def papers_search(query: str, user_id: str = "u1", limit: int = 5, paper_id=None):
        assert user_id == "u1"
        return {"ok": True, "cards": cards, "results": []}

    loop = AgentLoop(db, _CardProvider(), tools={"papers_search": papers_search})
    conversation_id = loop.ensure_conversation("u1", "e1")
    events = [event async for event in loop.run(conversation_id, "find scaling", "app")]
    assert events[-1].type == "done"
    message = MessageRepo(db).last(conversation_id)
    assert message is not None and message.role == "assistant"
    meta = message.meta_json
    assert len(meta["cards"]) == 3
    assert meta["cards"][0] == paper_card
    assert meta["cards"][1]["type"] == "movement_route"
    assert set(meta["cards"][1]) == {
        "type",
        "activityId",
        "title",
        "subtitle",
        "href",
    }
    assert meta["cards"][2]["paperId"] == "p_4"
    assert all("crop_relpath" not in card for card in meta["cards"])
    # Additional cards beyond the cap are not persisted.
    assert all(card.get("paperId") != "p_5" for card in meta["cards"])


async def test_paper_service_registry_crud_is_scoped(tmp_path):
    from app.db.connection import connect_db, run_migrations
    from app.modules.papers.storage import resolve_papers_paths

    conn = connect_db(":memory:")
    run_migrations(conn)
    try:
        settings = Settings(
            db_path=":memory:",
            papers_dir=str(tmp_path / "papers"),
            paper_ticket_secret="repo-secret",
        )
        service = PaperService(
            conn, settings, paths=resolve_papers_paths(settings)
        )
        service.set_llm(FakeLLM())
        row = service.create_paper(
            "u1",
            "arxiv",
            "1706.03762",
            "https://arxiv.org/abs/1706.03762",
            title="Attention",
            authors=["A"],
        )
        summary = service.paper_summary(row)
        assert summary["id"] == row["id"]
        assert summary["explainer_ready"] is False
        assert summary["authors"] == ["A"]
        updated = service.update_paper(
            row["id"], status="ready", explainer_id="exp_1", progress=1.0
        )
        ready = service.paper_summary(updated)
        assert ready["explainer_ready"] is True
        assert len(service.list_papers("u1")) == 1
        assert service.list_papers("u2") == []
        with pytest.raises(LookupError):
            service.get_paper(row["id"], "u2")
        # Token signer enforces expiry/kind signature.
        token, expires_at = service.tokens.issue_with_expiry(
            "artifact", "u1", row["id"], explainer_id="exp_1"
        )
        assert isinstance(expires_at, int) and expires_at > int(time.time())
        payload = service.tokens.verify(token)
        assert payload["k"] == "artifact"
        assert payload["e"] == "exp_1"
        assert payload["exp"] == expires_at
        with pytest.raises(ValueError):
            service.tokens.verify(token + "x")
    finally:
        service.close()
        conn.close()


def test_explain_selection_delete_metadata_override_and_tools(papers_env, monkeypatch):
    from app.modules.papers import compiler, parser_source
    from app.modules.papers.tools import PaperTools

    client = papers_env.client
    headers = papers_env.headers
    other_headers = papers_env.other_headers
    service = papers_env.app.state.paper_service

    # Create paper via upload.
    upload = client.post(
        "/v1/papers/upload",
        headers=headers,
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )
    assert upload.status_code == 201
    paper_id = upload.json()["id"]
    _wait_status(client, headers, paper_id, {"needs_calibration"})

    # Add a symbol glossary entry and test explain-selection grounding layers.
    ir = service.load_ir(paper_id, "u1")
    ir["symbols"] = [
        {"symbol": "α_lr", "meaning": "Learning rate controlling update step size."}
    ]
    service.paths.atomic_write_text(service.paths.ir_path(paper_id), json.dumps(ir))

    r_gloss = client.post(
        f"/v1/papers/{paper_id}/explain-selection",
        headers=headers,
        json={"text": "α_lr"},
    )
    assert r_gloss.status_code == 200
    assert r_gloss.json()["source"] == "glossary"
    assert "Learning rate" in r_gloss.json()["explanation"]

    r_ir = client.post(
        f"/v1/papers/{paper_id}/explain-selection",
        headers=headers,
        json={"text": "Attention"},
    )
    assert r_ir.status_code == 200
    assert r_ir.json()["source"] == "ir"

    r_fallback = client.post(
        f"/v1/papers/{paper_id}/explain-selection",
        headers=headers,
        json={"text": "zz_unknown_token"},
    )
    assert r_fallback.status_code == 200
    assert r_fallback.json()["source"] == "fallback"
    assert "— variable" not in r_fallback.json()["explanation"]

    class _ExplainLLM:
        async def complete_text(self, prompt, **kwargs):
            return "It represents the normalized scaling constant in this study."

    service.set_llm(_ExplainLLM())
    r_llm = client.post(
        f"/v1/papers/{paper_id}/explain-selection",
        headers=headers,
        json={"text": "zz_unknown_token"},
    )
    assert r_llm.status_code == 200
    assert r_llm.json()["source"] == "llm"
    assert "normalized scaling constant" in r_llm.json()["explanation"]

    # Authoritative metadata overrides PDF year 2024 -> 2017 and arXiv ID fallback works.
    ir2 = service._apply_fallback_metadata(
        {"metadata": {"year": "2024", "title": "Attention"}},
        {"year": "2017", "arxiv_id": "1706.03762"},
        {"source_ref": "1706.03762"},
    )
    assert ir2["metadata"]["year"] == "2017"
    ir3 = service._apply_fallback_metadata(
        {"metadata": {"year": "", "arxiv_id": "9901.0001"}},
        {},
        {"source_ref": "9901.0001"},
    )
    assert ir3["metadata"]["year"] == "1999"
    # PDF creationDate years are only a last resort; arXiv-ID year wins even
    # when metadata enrichment never ran.
    ir4 = service._apply_fallback_metadata(
        {
            "metadata": {
                "year": "",
                "year_source": "pdf_date",
                "pdf_date_year": "2024",
                "arxiv_id": "1706.03762",
            }
        },
        {
            "year": "2024",
            "year_source": "pdf_date",
            "pdf_date_year": "2024",
            "arxiv_id": "1706.03762",
        },
        {"source_ref": "1706.03762"},
    )
    assert ir4["metadata"]["year"] == "2017"
    assert ir4["metadata"]["year_source"] == "arxiv_id"
    assert ir4["metadata"]["pdf_date_year"] == "2024"
    ir5 = service._apply_fallback_metadata(
        {"metadata": {"year": "2024", "year_source": "pdf_date"}},
        {"year": "2024", "year_source": "arxiv", "arxiv_id": "1706.03762"},
        {"source_ref": "1706.03762"},
    )
    assert ir5["metadata"]["year"] == "2024"
    assert ir5["metadata"]["year_source"] == "arxiv"

    # Compiler warnings, blueprint_source, and qa_ok=False are persisted.
    client.post(
        f"/v1/papers/{paper_id}/calibration/override",
        headers=headers,
        json={"depth_tier": "eli12"},
    )
    async def warn_compile(
        ir, calibration, personal_context, analogies_list, llm, paths,
        *, paper_id, explainer_id, cache=None, vendor_dir=None,
    ):
        return {
            "html": "<html><body>ok</body></html>",
            "public_html": "<html><body>pub</body></html>",
            "blueprint_source": "partial_fallback",
            "warnings": ["blueprint fallback used"],
            "qa_report": {
                "ok": False,
                "warnings": ["qa issue"],
                "errors": ["csp: inline event handler blocked"],
            },
        }
    monkeypatch.setattr(compiler, "compile_with_qa", warn_compile)
    client.post(f"/v1/papers/{paper_id}/explainers", headers=headers, json={})
    _, detail = _wait_status(client, headers, paper_id, {"ready"})
    exp = detail["latest_explainer"]
    assert exp["qa_ok"] is False
    assert exp["blueprint_source"] == "partial_fallback"
    assert "blueprint fallback used" in exp["warnings"]
    assert "qa issue" in exp["warnings"]
    assert "csp: inline event handler blocked" in exp["warnings"]
    assert exp["qa_errors"] == ["csp: inline event handler blocked"]
    stored_meta = service.get_paper(paper_id, "u1")["meta"]
    assert "csp: inline event handler blocked" in stored_meta["warnings"]

    # PaperTools returns persisted analogy cards first and exposes papers_get_insights.
    service.graph.upsert_node(
        "analogy:persisted-1",
        user_id="u1",
        paper_id=paper_id,
        node_type="analogy",
        layer="personal",
        title="Saved analogy",
        content="Saved summary",
        json_payload={"analogy_id": "analogy:persisted-1", "title": "Saved analogy", "source_domain": "control_theory"},
        visibility="private_user",
    )
    tools = PaperTools(service)
    found = tools.papers_find_analogies(paper_id=paper_id, user_id="u1")
    assert found["source"] == "persisted"
    assert found["analogies"][0]["analogy_id"] == "analogy:persisted-1"
    service.save_insight("u1", paper_id, "Key insight text")
    ins = tools.as_tool_map()["papers_get_insights"](paper_id=paper_id, user_id="u1")
    assert ins["ok"] is True and ins["insights"][0]["text"] == "Key insight text"

    # Malformed HTML source falls back to PDF cleanly during ingest retry.
    service.paths.source_html_path(paper_id).write_text("<broken>", encoding="utf-8")
    def bad_html(html, *, paper_id):
        raise ValueError("corrupt html")
    monkeypatch.setattr(parser_source, "parse_arxiv_html", bad_html)
    client.post(f"/v1/papers/{paper_id}/ingest/retry", headers=headers)
    _, detail_retry = _wait_status(client, headers, paper_id, {"needs_calibration"})
    assert any("html_parse_failed" in w for w in detail_retry["warnings"])

    # Foreign delete is 404; owner delete removes DB row, graph nodes, and files.
    assert client.delete(f"/v1/papers/{paper_id}", headers=other_headers).status_code == 404
    paper_dir = service.paths.paper_dir(paper_id)
    assert paper_dir.is_dir()
    del_resp = client.delete(f"/v1/papers/{paper_id}", headers=headers)
    assert del_resp.status_code == 200 and del_resp.json()["deleted"] is True
    assert client.get(f"/v1/papers/{paper_id}", headers=headers).status_code == 404
    assert not paper_dir.exists()
    assert service.graph.get_node(f"paper:{paper_id}") is None


@pytest.mark.asyncio
async def test_paper_llm_retries_truncation_json_repair_and_cache_key(tmp_path):
    from app.modules.papers.llm import PaperLLM, PaperModelError, parse_json_response
    from app.modules.papers.storage import PaperPaths

    # Safe JSON repair: unclosed fence, trailing comma, unescaped newline in string.
    assert parse_json_response('```json\n{"a": "line1\nline2", "b": [1, 2,],}') == {
        "a": "line1\nline2",
        "b": [1, 2],
    }

    # Retry on retryable rate_limited error and bump limit on truncation in json_mode.
    seen_limits: list[int] = []
    class _RetryProvider:
        def __init__(self):
            self.calls = 0

        async def stream_chat(self, request):
            self.calls += 1
            seen_limits.append(request.max_tokens)
            if self.calls == 1:
                yield StreamEvent.error("429", "rate limit hit")
                return
            if self.calls == 2:
                yield StreamEvent.token('{"half":')
                yield StreamEvent.done("length")
                return
            yield StreamEvent.token('{"ok": true}')
            yield StreamEvent.done("stop")

    llm = PaperLLM(
        provider=_RetryProvider(),
        model="m1",
        max_output_tokens=2048,
        max_retries=2,
        retry_base_delay_sec=0.0,
    )
    out = await llm.complete_json("hi", max_tokens=10000)
    assert out == {"ok": True}
    # Explicit max_tokens=10000 is not capped to max_output_tokens=2048.
    assert seen_limits[0] == 10000
    assert seen_limits[2] > seen_limits[1]

    # Hard cap at 16384.
    seen_limits.clear()
    await llm.complete_text("hi", max_tokens=99999)
    assert seen_limits[0] == 16384

    # _cache_key includes temperature, max_tokens, and reasoning_effort.
    k1 = llm._cache_key(prompt="p", system=None, images=None, tag="v2", extra=None, temperature=0.0, max_tokens=512, reasoning_effort="none")
    k2 = llm._cache_key(prompt="p", system=None, images=None, tag="v2", extra=None, temperature=0.7, max_tokens=512, reasoning_effort="none")
    k3 = llm._cache_key(prompt="p", system=None, images=None, tag="v2", extra=None, temperature=0.0, max_tokens=1024, reasoning_effort="none")
    k4 = llm._cache_key(prompt="p", system=None, images=None, tag="v2", extra=None, temperature=0.0, max_tokens=512, reasoning_effort="high")
    assert len({k1, k2, k3, k4}) == 4

    # cached_json refuses to cache empty dict payloads.
    class _EmptyProvider:
        async def stream_chat(self, request):
            yield StreamEvent.token("{}")
            yield StreamEvent.done("stop")

    cache = PaperPaths(tmp_path / "papers")
    empty_llm = PaperLLM(provider=_EmptyProvider(), model="m1", retry_base_delay_sec=0.0)
    assert await empty_llm.cached_json("p", cache=cache, paper_id="p1", cache_tag="v2") == {}
    key = empty_llm._cache_key(prompt="p", system=None, images=None, tag="v2", extra=None, temperature=0.0)
    assert cache.read_cache("p1", key) is None

    # Non-retryable auth error fails immediately without retries.
    auth_calls = 0
    class _AuthProvider:
        async def stream_chat(self, request):
            nonlocal auth_calls
            auth_calls += 1
            yield StreamEvent.error("401", "unauthorized")
    auth_llm = PaperLLM(provider=_AuthProvider(), model="m1", retry_base_delay_sec=0.0)
    with pytest.raises(PaperModelError) as excinfo:
        await auth_llm.complete_json("p")
    assert excinfo.value.code == "provider_auth"
    assert auth_calls == 1
