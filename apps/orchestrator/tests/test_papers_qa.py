"""Tests for the fast QA gate and optional Playwright QA skip paths."""

from __future__ import annotations

from pathlib import Path

from app.modules.papers import qa
from app.modules.papers.ir import normalize_ir
from app.modules.papers.qa import run_fast_qa, run_playwright_qa
from app.modules.papers.settings import ARTIFACT_CSP


def _valid_html(body: str = "<p>Accuracy rises to 71.2% in the reported study.</p>", scripts: str | None = None) -> str:
    if scripts is None:
        scripts = (
            '<script type="application/json" id="papers-model">{"ok":true}</script>'
            '<script>/* katex marker */ window.katex = window.katex || {}; '
            'window.parent && window.parent.postMessage({protocol:"papers.v1",type:"READY",payload:{}}, "*");</script>'
        )
    return (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f'<meta http-equiv="Content-Security-Policy" content="{ARTIFACT_CSP}">'
        "<style>body{color:#111}.m{color:#0072B2}</style></head>"
        f"<body data-personal=\"true\">{body}{scripts}</body></html>"
    )


def _ir():
    return normalize_ir(
        {
            "paper_id": "p1",
            "metadata": {
                "title": "Feedback Loop Study",
                "abstract": "Accuracy rises to 71.2% under a feedback loop.",
            },
            "blocks": [
                {"id": "b1", "text": "Accuracy rises to 71.2% in the reported study."}
            ],
        }
    )


def test_run_fast_qa_valid_artifact_passes():
    ir = _ir()
    report = run_fast_qa(_valid_html(), ir)
    assert report["ok"] is True, report["errors"]
    assert report["errors"] == []
    assert report["ungrounded_numbers"] == []
    assert report["size_bytes"] == len(_valid_html().encode("utf-8"))
    for check in (
        "doctype",
        "csp",
        "external_urls",
        "js_syntax",
        "katex",
        "katex_delimiters",
        "image_integrity",
        "numeric_grounding",
        "size",
        "postmessage_bridge",
        "sandbox_safety",
    ):
        assert check in report["checks"]
        assert report["checks"][check]["ok"] is True, check
    assert report["checks"]["csp"]["ok"] is True
    assert report["generated_at"].endswith("Z")


def test_run_fast_qa_detects_bad_csp():
    html = _valid_html().replace(ARTIFACT_CSP, "default-src *; script-src 'unsafe-inline'")
    report = run_fast_qa(html, _ir())
    assert report["ok"] is False
    assert report["checks"]["csp"]["ok"] is False
    assert any("csp" in err for err in report["errors"])

    missing = _valid_html().replace('http-equiv="Content-Security-Policy"', 'http-equiv="X-Other"')
    report2 = run_fast_qa(missing, _ir())
    assert report2["ok"] is False
    assert report2["checks"]["csp"]["ok"] is False


def test_run_fast_qa_detects_external_urls_and_network_apis():
    ir = _ir()
    # External image attribute
    r1 = run_fast_qa(_valid_html(body='<img src="https://cdn.example/x.png">'), ir)
    assert r1["ok"] is False and r1["checks"]["external_urls"]["ok"] is False
    # External script tag
    r2 = run_fast_qa(_valid_html(scripts='<script src="https://cdn.example/lib.js"></script>'), ir)
    assert r2["ok"] is False
    # CSS url() external
    r3 = run_fast_qa(
        _valid_html().replace("</style>", "body{background:url(https://cdn.example/bg.png)}</style>"),
        ir,
    )
    assert r3["ok"] is False and r3["checks"]["external_urls"]["ok"] is False
    # fetch() in inline JS
    r4 = run_fast_qa(
        _valid_html(
            scripts='<script>/* katex */ window.katex={}; fetch("https://api.example/data"); '
            'window.parent && window.parent.postMessage({protocol:"papers.v1"},"*");</script>'
        ),
        ir,
    )
    assert r4["ok"] is False and r4["checks"]["external_urls"]["ok"] is False
    # XML namespace constants stay whitelisted
    r5 = run_fast_qa(
        _valid_html(
            scripts='<script>/* katex */ window.katex={}; var ns="http://www.w3.org/2000/svg"; '
            'var m="http://www.w3.org/1998/Math/MathML"; '
            'window.parent && window.parent.postMessage({protocol:"papers.v1"},"*");</script>'
        ),
        ir,
    )
    assert r5["ok"] is True, r5["errors"]
    # Protocol-relative URL
    r6 = run_fast_qa(_valid_html(body='<a href="//evil.example/a">x</a>'), ir)
    assert r6["ok"] is False
    # Link stylesheet
    r7 = run_fast_qa(_valid_html().replace("</head>", '<link rel="stylesheet" href="theme.css"></head>'), ir)
    assert r7["ok"] is False


def test_run_fast_qa_detects_js_syntax_errors():
    html = _valid_html(
        scripts='<script>/* katex */ function broken( { return ; </script>'
    )
    report = run_fast_qa(html, _ir())
    if report["node_available"]:
        assert report["ok"] is False
        assert report["checks"]["js_syntax"]["ok"] is False
        assert any("js_syntax" in err for err in report["errors"])
    else:
        assert any("node unavailable" in w for w in report["warnings"])


def test_run_fast_qa_detects_invalid_json_block():
    html = _valid_html().replace('{"ok":true}', "{not json")
    report = run_fast_qa(html, _ir())
    assert report["ok"] is False
    assert report["checks"]["js_syntax"]["ok"] is False


def test_run_fast_qa_detects_ungrounded_numbers_visible_and_blueprint():
    ir = _ir()
    html = _valid_html(body="<p>Accuracy jumps to 99.9% in an invented result.</p>")
    report = run_fast_qa(html, ir)
    assert report["ok"] is False
    assert "99.9" in report["ungrounded_numbers"]
    assert report["checks"]["numeric_grounding"]["ok"] is False
    assert any("umeric" in e or "ground" in e.lower() for e in report["errors"])

    # Ungrounded number in blueprint even when visible HTML is clean.
    report2 = run_fast_qa(
        _valid_html(),
        ir,
        blueprint={"title": "Invented result", "one_sentence": "Effect size was 42.4 points."},
    )
    assert report2["ok"] is False
    assert "42.4" in report2["ungrounded_numbers"]

    # Grounded blueprint passes.
    report3 = run_fast_qa(
        _valid_html(),
        ir,
        blueprint={"title": "Grounded", "one_sentence": "Accuracy rises to 71.2%."},
    )
    assert report3["ok"] is True, report3["errors"]


def test_run_fast_qa_allows_citations_models_units_and_structural_refs():
    ir = _ir()
    body = (
        "<p>See [10], [11], and [12–14]. GPT-4 and ResNet-50 on 3D/4K tasks reach 71.2% "
        r"in Figure 2, Eq. (2), Section 2.1. Use $x=97.3$ and \beta_{1}=0.98.</p>"
    )
    report = run_fast_qa(_valid_html(body=body), ir)
    assert report["ok"] is True, report["errors"]
    assert report["ungrounded_numbers"] == []

    bp = {
        "title": "Grounded",
        "source_refs": [
            {"id": "ref10", "label": "[10]", "text": "Example reference 71.2%."},
            {"id": "ref12", "label": "[12]", "text": "Example reference."},
        ],
        "sections": [
            {
                "id": "s1",
                "title": "S",
                "body_md": "See [10] and Figure 2 [12] with 71.2% accuracy.",
            }
        ],
    }
    report2 = run_fast_qa(_valid_html(), ir, blueprint=bp)
    assert report2["ok"] is True, report2["errors"]

    report3 = run_fast_qa(_valid_html(body="<p>Jump to 99.9% in Figure 2 [12].</p>"), ir)
    assert report3["ok"] is False
    assert "99.9" in report3["ungrounded_numbers"]


def test_run_fast_qa_flags_decimal_bracket_lists_and_parentheticals():
    ir = _ir()
    ok_body = "<p>See [10], [12–14], arXiv:1706.03762, and GPT-3.5.</p>"
    report = run_fast_qa(_valid_html(body=ok_body), ir)
    assert report["ok"] is True, report["errors"]
    assert report["ungrounded_numbers"] == []

    bad_body = "<p>Scores [0.5, 0.9] and sample (5).</p>"
    report2 = run_fast_qa(_valid_html(body=bad_body), ir)
    assert report2["ok"] is False
    assert "0.5" in report2["ungrounded_numbers"]
    assert "0.9" in report2["ungrounded_numbers"]
    assert "5" in report2["ungrounded_numbers"]


def test_run_fast_qa_detects_corrupt_and_invalid_images():
    ir = _ir()
    # Decodable base64 but wrong magic bytes for PNG.
    r1 = run_fast_qa(_valid_html(body='<img src="data:image/png;base64,AAAA">'), ir)
    assert r1["ok"] is False
    assert r1["checks"]["image_integrity"]["ok"] is False
    # Invalid base64 alphabet.
    r2 = run_fast_qa(_valid_html(body='<img src="data:image/png;base64,@@@not-base64@@@">'), ir)
    assert r2["ok"] is False
    assert r2["checks"]["image_integrity"]["ok"] is False
    # Valid tiny PNG magic bytes decode.
    import base64

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
    r3 = run_fast_qa(_valid_html(body=f'<img src="data:image/png;base64,{png}">'), ir)
    assert r3["ok"] is True, r3["errors"]
    # Non-image data URI on img is rejected.
    r4 = run_fast_qa(_valid_html(body='<img src="foo.png">'), ir)
    assert r4["ok"] is False


def test_run_fast_qa_detects_sandbox_and_bridge_and_katex_issues():
    ir = _ir()
    r1 = run_fast_qa(_valid_html(body='<p data-x="allow-same-origin">hello 71.2%</p>'), ir)
    assert r1["ok"] is False and r1["checks"]["sandbox_safety"]["ok"] is False
    r2 = run_fast_qa(_valid_html(scripts="<script>/* katex */ var x=1;</script>"), ir)
    assert r2["ok"] is False and r2["checks"]["postmessage_bridge"]["ok"] is False
    # Missing KaTeX marker.
    r3 = run_fast_qa(
        _valid_html(
            scripts='<script>var x=1; window.parent.postMessage({protocol:"papers.v1"},"*");</script>'
        ),
        ir,
    )
    assert r3["ok"] is False and r3["checks"]["katex"]["ok"] is False
    # Unbalanced math dollar delimiter in visible text fails; currency amount does not false-positive.
    r4 = run_fast_qa(_valid_html(body="<p>Compute $x + y and more 71.2%.</p>"), ir)
    assert r4["ok"] is False and r4["checks"]["katex_delimiters"]["ok"] is False
    r5 = run_fast_qa(_valid_html(body="<p>Cost is $5 and more 71.2%.</p>"), ir)
    assert r5["checks"]["katex_delimiters"]["ok"] is True


def test_run_fast_qa_reading_ux_warnings():
    ir = _ir()
    bp = {
        "_blueprint_source": "deterministic_fallback",
        "sections": [
            {"id": "s1", "figure_ids": ["f1"], "equation_ids": ["e1"]},
            {"id": "s2", "figure_ids": ["f1"], "equation_ids": ["e1"]},
        ],
        "figure_overlays": [
            {"figure_id": "f1", "hotspots": [{"id": "h1", "label": "Main data region"}]}
        ],
        "simulations": [
            {"id": "m1", "kind": "matrix", "points": [{"row": 0, "col": 0, "value": 0.5}, {"row": 1, "col": 1, "value": 0.9}]},
            {"id": "c1", "kind": "slider_plot", "points": [{"x": i / 6, "y": y} for i, y in enumerate([0.08, 0.2, 0.39, 0.56, 0.72, 0.83, 0.9])]},
            {"id": "c2", "kind": "slider_plot", "points": [{"x": i / 6, "y": y} for i, y in enumerate([0.08, 0.2, 0.39, 0.56, 0.72, 0.83, 0.9])]},
        ],
        "glossary": [{"symbol": "x", "name": "positional encoding", "meaning": "positional encoding — variable"}],
        "analogy_cards": [{"source": "analogy:a stated valueccaf1e77"}],
    }
    html = _valid_html(
        body=(
            '<p>Result was a stated value **Paper context.** with \\beta_{1}=0.9 and 71.2%.</p>'
            '<figure class="figure-panel" data-figure-id="f1"></figure>'
            '<div class="poe-gate" data-figure-id="f1"></div>'
        )
    )
    report = run_fast_qa(html, ir, blueprint=bp)
    ux = " | ".join(report["ux_warnings"])
    for needle in (
        "deterministic_fallback",
        "a stated value",
        "hex/prefixed identifier",
        "**Paper context.**",
        "raw LaTeX",
        "duplicate figure_ids",
        "duplicate equation_ids",
        "POE gate rendered after",
        "Main data region",
        "sparse/incomplete matrix",
        "glossary echoes name",
        "identical synthetic [0.08..0.9] curve",
    ):
        assert needle in ux, f"missing {needle!r} in {ux!r}"
    assert report["checks"]["reading_ux"]["ok"] is True


def test_run_fast_qa_size_limits_and_warning():
    ir = _ir()
    html = _valid_html()
    r1 = run_fast_qa(html, ir, max_bytes=10)
    assert r1["ok"] is False and r1["checks"]["size"]["ok"] is False
    r2 = run_fast_qa(html, ir, max_bytes=len(html.encode("utf-8")) + 10)
    assert r2["ok"] is True
    # Warning threshold exceeded while under cap.
    old_warn = qa.ARTIFACT_SIZE_WARN_BYTES
    try:
        qa.ARTIFACT_SIZE_WARN_BYTES = 10
        r3 = run_fast_qa(html, ir)
        assert r3["ok"] is True
        assert any("warning threshold" in w for w in r3["warnings"])
    finally:
        qa.ARTIFACT_SIZE_WARN_BYTES = old_warn


def test_run_playwright_qa_skips_on_low_memory(monkeypatch):
    monkeypatch.setattr(qa, "_available_memory_mb", lambda: 128.0)
    result = run_playwright_qa("/tmp/does-not-matter.html", min_free_mb=512)
    assert result["ran"] is False
    assert "low available memory" in result["skipped_reason"]


def test_run_playwright_qa_skips_when_playwright_missing(monkeypatch, tmp_path):
    html_path = tmp_path / "artifact.html"
    html_path.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(qa, "_available_memory_mb", lambda: 4096.0)
    monkeypatch.setattr(qa, "_load_sync_playwright", lambda: None)
    result = run_playwright_qa(html_path)
    assert result["ran"] is False
    assert "playwright not importable" in result["skipped_reason"]


def test_run_playwright_qa_skips_missing_file_and_unknown_memory(monkeypatch, tmp_path):
    monkeypatch.setattr(qa, "_available_memory_mb", lambda: 4096.0)
    result = run_playwright_qa(tmp_path / "missing.html")
    assert result["ran"] is False
    assert "not found" in result["skipped_reason"]
    monkeypatch.setattr(qa, "_available_memory_mb", lambda: None)
    result2 = run_playwright_qa(tmp_path / "missing.html")
    assert result2["ran"] is False
    assert "memory" in result2["skipped_reason"]


def test_run_playwright_qa_catches_launch_infrastructure_errors(monkeypatch, tmp_path):
    html_path = tmp_path / "artifact.html"
    html_path.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(qa, "_available_memory_mb", lambda: 4096.0)

    class BrokenPlaywright:
        def __enter__(self):
            raise RuntimeError("browser binary missing")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(qa, "_load_sync_playwright", lambda: BrokenPlaywright)
    result = run_playwright_qa(html_path)
    assert result["ran"] is False
    assert "playwright qa unavailable or failed" in result["skipped_reason"]
