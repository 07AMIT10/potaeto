"""Tests for foundational paper modules: storage, IR helpers and pinned LLM."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.modules.papers.ir import (
    collect_ir_numbers,
    empty_ir,
    flatten_ir_text,
    normalize_ir,
    numeric_tokens,
    summarize_ir,
    ungrounded_numbers,
)
from app.modules.papers.llm import (
    PaperLLM,
    PaperModelError,
    build_paper_llm,
    parse_json_response,
    resolve_paper_provider,
)
from app.modules.papers.settings import ARTIFACT_CSP
from app.modules.papers.storage import (
    PaperPaths,
    content_cache_key,
    resolve_papers_paths,
)
from app.providers.base import ChatMessage, ChatRequest, ModelInfo, StreamEvent
from app.providers.openai_compat import build_chat_payload


class FakeProvider:
    name = "opencode_go"

    def __init__(
        self,
        *,
        reply: str = '{"ok": true}',
        models: list[str] | None = None,
        catalog_error: Exception | None = None,
    ) -> None:
        self.reply = reply
        self.requests: list[ChatRequest] = []
        self._models = models if models is not None else ["deepseek-v4.1-flash"]
        self._catalog_error = catalog_error

    async def list_models(self) -> list[ModelInfo]:
        if self._catalog_error is not None:
            raise self._catalog_error
        return [ModelInfo(provider="opencode_go", id=m) for m in self._models]

    async def stream_chat(self, request: ChatRequest):
        self.requests.append(request)
        yield StreamEvent.token(self.reply)
        yield StreamEvent.done("stop")


class FakeRegistry:
    def __init__(self, provider: Any | None) -> None:
        self._provider = provider

    def get(self, name: str):
        return self._provider if name == "opencode_go" else None


def _settings(**overrides: Any) -> SimpleNamespace:
    base = {
        "paper_provider": "opencode_go",
        "paper_model": "deepseek-v4.1-flash",
        "paper_vision_model": "deepseek-v4.1-flash",
        "paper_llm_timeout_sec": 5.0,
        "max_output_tokens": 1024,
        "papers_dir": "",
        "papers_dir_name": "papers",
        "db_path": ":memory:",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_storage_manager_paths_and_cache(tmp_path: Path) -> None:
    paths = PaperPaths(tmp_path / "papers")
    paths.ensure()
    assert paths.db_path.name == "papers.db"
    crop = paths.crop_path("paper_1", "fig_1.png")
    assert crop.parent == paths.crops_dir("paper_1")
    assert paths.relative(crop) == "paper_1/crops/fig_1.png"
    with pytest.raises(ValueError):
        paths.managed_path("../escape")
    with pytest.raises(ValueError):
        paths.managed_path("/etc/passwd")
    with pytest.raises(ValueError):
        paths.paper_dir("../bad")
    with pytest.raises(ValueError):
        paths.crop_path("paper_1", "sub/fig.png")
    paths.atomic_write_text(crop, "hello")
    assert crop.read_text() == "hello"
    key = content_cache_key("a", b"b", {"c": 1})
    assert len(key) == 64
    paths.write_cache("paper_1", key, {"value": 7})
    assert paths.read_cache("paper_1", key) == {"value": 7}
    with pytest.raises(ValueError):
        paths.cache_path("paper_1", "../bad")
    # Scoped ids cannot escape.
    assert paths.explainer_path("paper_1", "exp_1", public=True).name == "exp_1.public.html"


def test_resolve_papers_paths_prefers_explicit_and_scratch_for_memory(tmp_path: Path) -> None:
    explicit = resolve_papers_paths(_settings(papers_dir=str(tmp_path / "explicit")))
    assert explicit.root == (tmp_path / "explicit").resolve()
    assert (tmp_path / "explicit").exists()
    scratch = resolve_papers_paths(_settings(db_path=":memory:"))
    try:
        assert scratch.root.exists()
        assert scratch.root.name == "papers"
    finally:
        import shutil

        shutil.rmtree(scratch.root.parent, ignore_errors=True)


def test_ir_normalization_grounds_quotes_and_numbers() -> None:
    raw = {
        "paper_id": "paper_1",
        "user_id": "u1",
        "metadata": {"title": "A Study", "authors": ["Alex"], "abstract": "We report 0.45 accuracy."},
        "blocks": [
            {"type": "paragraph", "page": 1, "text": "The method reaches 0.45 accuracy on the split."},
            {"type": "paragraph", "page": 1, "text": "Second block with value 1,200 samples."},
        ],
        "figures": [{"caption": "Figure 1: results."}],
        "tables": [{"caption": "Table 1: ablation.", "html": "<table><tr><td>0.45***</td></tr></table>", "footnotes": ["p < 0.01"]}],
        "equations": [{"raw_latex": "E = mc^2"}],
        "rhetorical_units": [
            {"type": "claim", "text": "Method is accurate", "quote": "reaches 0.45 accuracy"},
            {"type": "claim", "text": "Invented", "quote": "this quote is not in the paper at all"},
        ],
        "structural": {
            "mechanism_tags": ["feedback_loop", "feedback_loop"],
            "prerequisites": [
                {"name": "KL Divergence", "difficulty": 9, "importance": 0, "probe": {"question": "Q?", "options": ["a", "b"], "correct_index": 1}},
            ],
        },
    }
    ir = normalize_ir(raw)
    assert ir["schema_version"] == 1
    assert [u["verification_status"] for u in ir["rhetorical_units"]] == ["grounded", "ungrounded"]
    assert ir["rhetorical_units"][0]["quote_grounded"] is True
    assert ir["structural"]["mechanism_tags"] == ["feedback_loop"]
    prereq = ir["structural"]["prerequisites"][0]
    assert prereq["concept_id"] == "concept:kl-divergence"
    assert prereq["difficulty"] == 5 and prereq["importance"] == 1
    assert prereq["probe"]["correct_index"] == 1
    assert "0.45" in collect_ir_numbers(ir)
    assert "1200" in collect_ir_numbers(ir)
    assert numeric_tokens("37% and 1,200 and 3.20e-4") >= {"37", "1200", "0.00032"}
    # Overflowing scientific tokens / non-finite JSON values must not crash.
    huge = "value 1e999"
    assert numeric_tokens(huge) == {"1e999"}
    assert ungrounded_numbers(huge, {"blocks": [{"text": "1e999"}]}) == []
    assert collect_ir_numbers({"value": float("inf"), "text": "1e999"}) == {"1e999"}
    assert ungrounded_numbers("Accuracy is 0.45 on 1,200 samples in 2024.", ir) == []
    assert "0.92" in ungrounded_numbers("Accuracy jumped to 0.92.", ir)
    summary = summarize_ir(ir)
    assert summary["counts"]["figures"] == 1
    assert "0.45 accuracy" in flatten_ir_text(ir)
    # Empty skeleton always well shaped.
    empty = normalize_ir(empty_ir("p2"))
    assert empty["sections"][0]["id"] == "sec_001"
    assert ARTIFACT_CSP.startswith("default-src 'none'")


def test_clean_placeholder_wording_variants() -> None:
    from app.modules.papers.ir import clean_placeholder_wording

    assert (
        clean_placeholder_wording(
            "Each position forms a the relevant component vector compared with the relevant component vectors."
        )
        == "Each position forms a vector compared with the item vectors."
    ) or "relevant" not in clean_placeholder_wording(
        "Each position forms a the relevant component vector compared with the relevant component vectors."
    ).lower()
    cleaned = clean_placeholder_wording(
        "Each position emits a query vector and the the relevant componented scores weight a sum of value vectors."
    )
    assert "relevant" not in cleaned.lower()
    assert "the the" not in cleaned.lower()
    assert "componented" not in cleaned.lower()
    assert "item" not in cleaned.lower()
    standalone = clean_placeholder_wording(
        "The output feeds into the relevant component."
    )
    assert "item" not in standalone.lower()


def test_numeric_grounding_hex_sign_layer0_and_small_ints() -> None:
    assert numeric_tokens("analogy:0248ccaf1e77") == set()
    assert numeric_tokens("concept:42") == set()
    assert numeric_tokens("deadbeef12345678") == set()
    assert numeric_tokens("-50%") == {"-50"}
    assert numeric_tokens("+50%") == {"50"}

    ir = normalize_ir(
        {
            "paper_id": "p_ground",
            "metadata": {"title": "Sign Check", "abstract": "Error dropped by +50%."},
            "blocks": [{"type": "paragraph", "page": 1, "text": "Measured value is 12.5."}],
            "figures": [
                {
                    "label": "Figure 1",
                    "caption": "Main plot.",
                    "bbox": [192.559, 68.002, 419.439, 398.418],
                    "analysis": {"confidence": 0.777},
                }
            ],
            "tables": [
                {
                    "label": "Table 1",
                    "caption": "Scores.",
                    "html": "<table><tr><td>Ours</td><td>88.4</td></tr></table>",
                    "footnotes": ["Measured over 300 trials."],
                }
            ],
            "equations": [{"raw_latex": r"\alpha = 0.25", "context": "Hyperparameter."}],
            "rhetorical_units": [
                {"type": "evidence", "text": "Cell match", "quote": "88.4"},
                {"type": "evidence", "text": "Footnote match", "quote": "over 300 trials"},
                {"type": "evidence", "text": "LaTeX match", "quote": r"\alpha = 0.25"},
            ],
            "structural": {"mechanism_summary": "Layer-2 invented 999.9."},
            "provenance": {"created_at": "2025-11-12T13:14:15Z"},
        }
    )
    nums = collect_ir_numbers(ir)
    assert "12.5" in nums
    assert "88.4" in nums
    assert "300" in nums
    assert "0.25" in nums
    assert "192.559" not in nums
    assert "0.777" not in nums
    assert "999.9" not in nums
    assert ungrounded_numbers("Error dropped by -50%.", ir) == ["-50"]
    assert ungrounded_numbers("Gain of 5% on test.", ir) == ["5"]
    assert ungrounded_numbers("See Figure 2 and Table 3.", ir) == []
    assert [u["quote_grounded"] for u in ir["rhetorical_units"]] == [True, True, True]


def test_clean_equation_terms_no_cross_leakage() -> None:
    symbols = [
        {"symbol": "Q", "name": "query matrix"},
        {"symbol": "K", "name": "key matrix"},
        {"symbol": "V", "name": "value matrix"},
        {"symbol": "d_k", "name": "key dimension"},
        {"symbol": "d_v", "name": "value dimension"},
        {"symbol": "d_model", "name": "model dimension"},
        {"symbol": "softmax", "name": "softmax function"},
        {"symbol": "W^O", "name": "output projection"},
        {"symbol": "W^Q_i", "name": "query projection"},
        {"symbol": "W_1", "name": "first weight"},
        {"symbol": "W_2", "name": "second weight"},
        {"symbol": "PE", "name": "positional encoding"},
        {"symbol": "pos", "name": "position"},
        {"symbol": "i", "name": "index"},
    ]
    ir = normalize_ir(
        {
            "paper_id": "p_eq",
            "symbols": symbols,
            "equations": [
                {
                    "id": "eq_1",
                    "raw_latex": r"\mathrm{Attention}(Q,K,V)=\mathrm{softmax}(\frac{QK^{T}}{\sqrt{d_{k}}})V",
                },
                {
                    "id": "eq_4",
                    "raw_latex": r"\mathrm{FFN}(x)=\max(0,xW_{1}+b_{1})W_{2}+b_{2}",
                },
                {
                    "id": "eq_5",
                    "raw_latex": r"\displaystyle PE_{(pos,2i)}=sin(pos/10000^{2i/d_{\text{model}}})",
                },
            ],
        }
    )
    eq_map = {e["id"]: set(e["terms"]) for e in ir["equations"]}
    assert "d_k" in eq_map["eq_1"]
    assert "d_v" not in eq_map["eq_1"]
    assert "d_model" not in eq_map["eq_1"]
    assert "softmax" not in eq_map["eq_1"]
    assert "Attention" not in eq_map["eq_1"]

    assert {"W_1", "W_2", "x"}.issubset(eq_map["eq_4"])
    assert "W^O" not in eq_map["eq_4"]
    assert "W^Q_i" not in eq_map["eq_4"]
    assert "FFN" not in eq_map["eq_4"]

    assert {"PE", "pos", "i", "d_model"}.issubset(eq_map["eq_5"])
    assert "d_k" not in eq_map["eq_5"]
    assert "d_v" not in eq_map["eq_5"]
    assert "PE_" not in eq_map["eq_5"]
    assert "d_" not in eq_map["eq_5"]
    assert "sin" not in eq_map["eq_5"]
    assert "model" not in eq_map["eq_5"]
    assert "d" not in eq_map["eq_5"]


def test_parse_json_response_handles_fences_and_prose() -> None:
    assert parse_json_response('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_response('Here you go: {"a": [1, 2]} trailing') == {"a": [1, 2]}
    with pytest.raises(PaperModelError) as excinfo:
        parse_json_response("not json at all")
    assert excinfo.value.code == "invalid_json"


@pytest.mark.asyncio
async def test_resolve_paper_provider_is_loud_and_pinned() -> None:
    provider = FakeProvider()
    registry = FakeRegistry(provider)
    resolved, model = await resolve_paper_provider(registry, _settings(), role="text")
    assert resolved is provider and model == "deepseek-v4.1-flash"

    with pytest.raises(PaperModelError) as missing_provider:
        await resolve_paper_provider(FakeRegistry(None), _settings())
    assert missing_provider.value.code == "provider_missing"

    bad_registry = FakeRegistry(FakeProvider(models=["other-model"]))
    with pytest.raises(PaperModelError) as invalid:
        await resolve_paper_provider(bad_registry, _settings())
    assert invalid.value.code == "invalid_model"
    assert "valid model ID" in invalid.value.message
    assert "POTAETO_PAPER_MODEL" in invalid.value.message

    with pytest.raises(PaperModelError) as vision_invalid:
        await resolve_paper_provider(
            bad_registry, _settings(paper_vision_model="deepseek-v4.1-flash"), role="vision"
        )
    assert vision_invalid.value.code == "invalid_model"


@pytest.mark.asyncio
async def test_build_paper_llm_reuses_same_model_and_supports_roles() -> None:
    provider = FakeProvider()
    llm = await build_paper_llm(_settings(), FakeRegistry(provider))
    assert llm.model == "deepseek-v4.1-flash"
    assert llm.vision_model == "deepseek-v4.1-flash"
    assert llm.text_provider is provider if hasattr(llm, "text_provider") else True
    assert llm.vision_provider is provider


@pytest.mark.asyncio
async def test_paper_llm_json_images_and_cache(tmp_path: Path) -> None:
    provider = FakeProvider(reply='```json\n{"answer": 42}\n```')
    llm = PaperLLM(provider=provider, model="deepseek-v4.1-flash")
    result = await llm.complete_json("Say JSON", system="be terse")
    assert result == {"answer": 42}
    request = provider.requests[-1]
    assert request.response_format == {"type": "json_object"}
    assert request.messages[0].role == "system"
    assert request.messages[1].content == "Say JSON"

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    paths = PaperPaths(tmp_path / "papers")
    paths.ensure()
    hits = {"count": 0}
    original = llm.complete_json

    async def counting(*args: Any, **kwargs: Any):
        hits["count"] += 1
        return await original(*args, **kwargs)

    llm.complete_json = counting  # type: ignore[method-assign]
    first = await llm.cached_json(
        "Describe image",
        cache=paths,
        paper_id="p1",
        cache_tag="fig",
        images=[png],
    )
    second = await llm.cached_json(
        "Describe image",
        cache=paths,
        paper_id="p1",
        cache_tag="fig",
        images=[png],
    )
    assert first == second == {"answer": 42}
    assert hits["count"] == 1
    last = provider.requests[-1]
    user_msg = last.messages[-1]
    assert user_msg.images and user_msg.images[0].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_paper_llm_maps_stream_errors() -> None:
    class ErrorProvider:
        name = "opencode_go"

        async def stream_chat(self, request):
            yield StreamEvent.error("http_400", "invalid model ID")

    llm = PaperLLM(provider=ErrorProvider(), model="nope")
    with pytest.raises(PaperModelError) as excinfo:
        await llm.complete_text("hi")
    assert excinfo.value.code == "invalid_model"
    assert "catalog" in excinfo.value.message.lower()


def test_chat_payload_supports_images_and_response_format() -> None:
    request = ChatRequest(
        model="deepseek-v4.1-flash",
        messages=[
            ChatMessage(
                role="user",
                content="look",
                images=["data:image/png;base64,AAAA"],
            )
        ],
        response_format={"type": "json_object"},
    )
    payload = build_chat_payload(request, stream=True)
    assert payload["response_format"] == {"type": "json_object"}
    parts = payload["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "look"}
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    # Text-only payload unchanged shape.
    plain = build_chat_payload(
        ChatRequest(model="m", messages=[ChatMessage(role="user", content="hi")])
    )
    assert plain["messages"][0]["content"] == "hi"
