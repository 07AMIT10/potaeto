from __future__ import annotations

import hashlib
import io
from pathlib import Path

import httpx
import pytest

try:
    import pymupdf as fitz
except Exception:  # pragma: no cover
    import fitz  # type: ignore

from PIL import Image, ImageDraw

from app.config import Settings
from app.modules.papers import acquire as acquire_mod
from app.modules.papers.acquire import (
    PaperAcquireError,
    acquire_paper,
    extract_identifiers,
    store_uploaded_pdf,
)
from app.modules.papers.equations import (
    check_latex_balance,
    verify_dimensional_homogeneity,
    verify_ir_equations,
)
from app.modules.papers.ir import normalize_ir
from app.modules.papers.llm import PaperModelError
from app.modules.papers.multimodal import enrich_paper_ir
from app.modules.papers.parser_pdf import PaperParseError, parse_pdf
from app.modules.papers.parser_source import (
    merge_source_and_pdf,
    parse_arxiv_html,
    parse_jats_xml,
)
from app.modules.papers.settings import PaperLimits
from app.modules.papers.storage import PaperPaths


# ── fixture builders ─────────────────────────────────────────────────


def build_test_pdf_bytes(tmp_path: Path) -> bytes:
    """Build a small multi-page PDF with text, figures, table, equation+scan."""
    doc = fitz.open()

    # Page 1: title, heading, prose with 0.45, figure, equation, table.
    p = doc.new_page(width=612, height=792)
    p.insert_text((40, 24), "Journal of Testing", fontsize=8, fontname="helv")
    p.insert_text((540, 780), "Page 1", fontsize=8, fontname="helv")
    p.insert_text((72, 90), "Grounded Paper Title", fontsize=20, fontname="hebo")
    p.insert_text((72, 118), "Alex Example", fontsize=10, fontname="helv")
    p.insert_text((72, 155), "1 Introduction", fontsize=14, fontname="hebo")
    p.insert_text(
        (72, 185),
        "This paper studies a test mechanism for robust parsing.",
        fontsize=10,
        fontname="helv",
    )
    p.insert_text(
        (72, 203),
        "We observe a gain of 0.45 over the baseline model.",
        fontsize=10,
        fontname="helv",
    )
    p.insert_text(
        (72, 221),
        "The method uses a feedback loop to improve accuracy.",
        fontsize=10,
        fontname="helv",
    )
    p.draw_rect(fitz.Rect(72, 250, 320, 360), color=(0, 0, 0), width=1)
    p.draw_line(fitz.Point(90, 340), fitz.Point(300, 340), color=(0, 0, 0), width=1)
    p.insert_text(
        (72, 380),
        "Figure 1: Performance improves by 0.45 with the method.",
        fontsize=9,
        fontname="helv",
    )
    p.insert_text((180, 425), "E = mc^2  (1)", fontsize=11, fontname="helv")
    p.insert_text(
        (72, 470),
        "Table 1: Results summary (units: accuracy)",
        fontsize=9,
        fontname="helv",
    )
    xs = [72, 180, 280, 380]
    ys = [490, 518, 546, 574]
    for x in xs:
        p.draw_line(fitz.Point(x, ys[0]), fitz.Point(x, ys[-1]), color=(0, 0, 0), width=0.8)
    for y in ys:
        p.draw_line(fitz.Point(xs[0], y), fitz.Point(xs[-1], y), color=(0, 0, 0), width=0.8)
    p.insert_text((80, 508), "Model", fontsize=8, fontname="helv")
    p.insert_text((190, 508), "Score", fontsize=8, fontname="helv")
    p.insert_text((290, 508), "Notes", fontsize=8, fontname="helv")
    p.insert_text((80, 536), "Baseline", fontsize=8, fontname="helv")
    p.insert_text((190, 536), "0.45***", fontsize=8, fontname="helv")
    p.insert_text((290, 536), "lower", fontsize=8, fontname="helv")
    p.insert_text((80, 564), "Ours", fontsize=8, fontname="helv")
    p.insert_text((190, 564), "0.90", fontsize=8, fontname="helv")
    p.insert_text((290, 564), "higher", fontsize=8, fontname="helv")

    # Page 2: second section, repeating header/footer.
    p = doc.new_page(width=612, height=792)
    p.insert_text((40, 24), "Journal of Testing", fontsize=8, fontname="helv")
    p.insert_text((540, 780), "Page 2", fontsize=8, fontname="helv")
    p.insert_text((72, 90), "2 Method", fontsize=14, fontname="hebo")
    p.insert_text(
        (72, 130),
        "Formally we define x and y in the model with weight 0.12.",
        fontsize=10,
        fontname="helv",
    )

    # Page 3: conclusion + two-panel figure.
    p = doc.new_page(width=612, height=792)
    p.insert_text((40, 24), "Journal of Testing", fontsize=8, fontname="helv")
    p.insert_text((540, 780), "Page 3", fontsize=8, fontname="helv")
    p.insert_text((72, 90), "3 Conclusion", fontsize=14, fontname="hebo")
    p.insert_text(
        (72, 125),
        "We conclude that the feedback loop yields 0.45 gain.",
        fontsize=10,
        fontname="helv",
    )
    p.draw_rect(fitz.Rect(72, 160, 200, 260), color=(0, 0, 0), width=1)
    p.draw_rect(fitz.Rect(230, 160, 358, 260), color=(0, 0, 0), width=1)
    p.insert_text((85, 250), "(a)", fontsize=9, fontname="helv")
    p.insert_text((243, 250), "(b)", fontsize=9, fontname="helv")
    p.insert_text(
        (72, 285),
        "Figure 2: Two panels comparing (a) before and (b) after.",
        fontsize=9,
        fontname="helv",
    )

    # Page 4: scanned-like full-page image, no text.
    img_path = tmp_path / "scan_source.png"
    image = Image.new("RGB", (816, 1056), (250, 250, 250))
    draw = ImageDraw.Draw(image)
    draw.rectangle([80, 120, 740, 900], outline=(0, 0, 0), width=3)
    draw.text((120, 160), "SCANNED PAGE TEXT", fill=(0, 0, 0))
    image.save(img_path)
    p = doc.new_page(width=612, height=792)
    p.insert_image(p.rect, filename=str(img_path))

    doc.set_metadata(
        {
            "title": "Grounded Paper Title",
            "author": "Alex Example",
            "creationDate": "D:20240101000000Z",
        }
    )
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture()
def fixture_pdf(tmp_path) -> Path:
    pdf_path = tmp_path / "fixture.pdf"
    pdf_path.write_bytes(build_test_pdf_bytes(tmp_path))
    return pdf_path


@pytest.fixture()
def paper_paths(tmp_path) -> PaperPaths:
    paths = PaperPaths(tmp_path / "papers")
    paths.ensure()
    return paths


# ── uploads + identifiers ────────────────────────────────────────────


def test_extract_identifiers_variants():
    arxiv_cases = [
        "1706.03762",
        "arXiv:1706.03762v7",
        "https://arxiv.org/abs/1706.03762",
        "https://arxiv.org/pdf/1706.03762.pdf",
        "arxiv.org/html/1706.03762",
        "cs/0601001",
    ]
    for raw in arxiv_cases:
        ident = extract_identifiers(raw)
        assert ident["kind"] == "arxiv", raw
        assert ident["value"] in ("1706.03762", "cs/0601001")
        assert ident["url"].startswith("https://arxiv.org/abs/")

    doi = extract_identifiers("https://doi.org/10.1000/xyz.123")
    assert doi == {
        "kind": "doi",
        "value": "10.1000/xyz.123",
        "url": "https://doi.org/10.1000/xyz.123",
    }
    doi_bare = extract_identifiers("see 10.1145/3292500.3330701.")
    assert doi_bare["kind"] == "doi"
    assert doi_bare["value"] == "10.1145/3292500.3330701"

    pmc = extract_identifiers("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1234567/")
    assert pmc["kind"] == "pmc"
    assert pmc["value"] == "PMC1234567"

    assert extract_identifiers("some random prose")["kind"] == "unknown"


def test_store_uploaded_pdf_validation_and_cap(tmp_path, paper_paths):
    data = build_test_pdf_bytes(tmp_path)
    result = store_uploaded_pdf(
        data, paper_paths, "paper_up", max_bytes=25 * 1024 * 1024
    )
    assert result["pdf_relpath"] == "source/source.pdf"
    assert result["pdf_sha256"] == hashlib.sha256(data).hexdigest()
    assert result["size_bytes"] == len(data)
    assert result["metadata"]["title"] == "Grounded Paper Title"
    assert "Alex Example" in result["metadata"]["authors"]
    assert result["metadata"]["year"] == "2024"
    assert result["metadata"]["year_source"] == "pdf_date"
    assert result["metadata"]["pdf_date_year"] == "2024"
    assert paper_paths.source_pdf_path("paper_up").read_bytes() == data

    with pytest.raises(PaperAcquireError):
        store_uploaded_pdf(b"not a pdf at all", paper_paths, "bad", max_bytes=1000)
    with pytest.raises(PaperAcquireError):
        store_uploaded_pdf(b"", paper_paths, "empty", max_bytes=1000)
    with pytest.raises(PaperAcquireError):
        store_uploaded_pdf(data, paper_paths, "big", max_bytes=10)


@pytest.mark.asyncio
async def test_enrich_uploaded_metadata_prefers_fetched_arxiv_year(monkeypatch):
    async def fake_arxiv(client, arxiv_id, warnings):
        assert arxiv_id == "1706.03762"
        return {
            "title": "Attention Is All You Need",
            "authors": ["Alex Example"],
            "abstract": "Transformers improve translation.",
            "year": "2017",
            "venue": "",
            "doi": "",
            "categories": ["cs.CL"],
        }

    monkeypatch.setattr(acquire_mod, "_arxiv_metadata", fake_arxiv)
    out = await acquire_mod.enrich_uploaded_metadata(
        {
            "title": "",
            "authors": [],
            "year": "2024",
            "year_source": "pdf_date",
            "pdf_date_year": "2024",
            "arxiv_id": "1706.03762",
        }
    )
    assert out["year"] == "2017"
    assert out["year_source"] == "arxiv"
    assert out["pdf_date_year"] == "2024"
    assert out["title"] == "Attention Is All You Need"
    assert out["categories"] == ["cs.CL"]


# ── acquisition with MockTransport (no real network) ─────────────────


ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/1706.03762v7</id>
    <title>Mock arXiv Paper Title</title>
    <summary>We show a gain of 0.45 on a synthetic benchmark.</summary>
    <published>2024-01-02T00:00:00Z</published>
    <author><name>Alex Example</name></author>
    <author><name>Jordan Sample</name></author>
    <arxiv:doi>10.1000/mock.doi</arxiv:doi>
    <category term="cs.LG"/>
  </entry>
</feed>
"""

HTML_SOURCE = """<html><head><meta name="citation_title" content="Mock arXiv Paper Title"></head>
<body><h1 class="ltx_title ltx_title_document">Mock arXiv Paper Title</h1>
<section class="ltx_section"><h2 class="ltx_title ltx_title_section">1 Introduction</h2>
<p class="ltx_p">Source-first paragraph text.</p></section></body></html>"""


@pytest.mark.asyncio
async def test_acquire_paper_arxiv_source_first_with_mock_transport(
    tmp_path, paper_paths
):
    pdf_bytes = build_test_pdf_bytes(tmp_path)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        seen.append(f"{host}{request.url.path}")
        assert host in acquire_mod.ALLOWED_HOSTS
        if host == "export.arxiv.org" and request.url.path == "/api/query":
            return httpx.Response(
                200,
                text=ATOM_XML,
                headers={"content-type": "application/atom+xml"},
            )
        if host == "arxiv.org" and request.url.path.startswith("/html/"):
            return httpx.Response(
                200,
                content=HTML_SOURCE.encode("utf-8"),
                headers={"content-type": "text/html"},
            )
        if host == "arxiv.org" and request.url.path.startswith("/pdf/"):
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={"content-type": "application/pdf"},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await acquire_paper(
            "arXiv:1706.03762v7",
            paper_paths,
            "paper_arx",
            settings=Settings(db_path=":memory:"),
            client=client,
        )

    assert any("export.arxiv.org/api/query" in item for item in seen)
    assert any("arxiv.org/html/1706.03762" in item for item in seen)
    assert any("arxiv.org/pdf/1706.03762" in item for item in seen)
    assert result["source_kind"] == "arxiv"
    assert result["source_ref"] == "1706.03762"
    assert result["source_format"] == "arxiv_html"
    assert result["pdf_relpath"] == "source/source.pdf"
    assert result["html_relpath"] == "source/source.html"
    assert result["xml_relpath"] is None
    assert result["pdf_sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert result["metadata"]["title"] == "Mock arXiv Paper Title"
    assert result["metadata"]["authors"] == ["Alex Example", "Jordan Sample"]
    assert result["metadata"]["year"] == "2024"
    assert result["metadata"]["doi"] == "10.1000/mock.doi"
    assert result["metadata"]["categories"] == ["cs.LG"]
    assert "0.45" in result["metadata"]["abstract"]
    assert (paper_paths.paper_dir("paper_arx") / "source/source.pdf").exists()
    assert (paper_paths.paper_dir("paper_arx") / "source/source.html").exists()


@pytest.mark.asyncio
async def test_acquire_paper_metadata_fallback_and_pdf_failure(
    tmp_path, paper_paths
):
    pdf_bytes = build_test_pdf_bytes(tmp_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.url.host}{request.url.path}")
        if request.url.path.startswith("/pdf/"):
            return httpx.Response(
                200, content=pdf_bytes, headers={"content-type": "application/pdf"}
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await acquire_paper(
            "1706.03762", paper_paths, "paper_fallback", client=client
        )
    assert result["source_format"] == "pdf"
    assert result["html_relpath"] is None
    assert result["metadata"]["title"] == ""
    assert result["warnings"]
    assert result["pdf_relpath"] == "source/source.pdf"

    def failing_pdf(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/pdf/"):
            return httpx.Response(500)
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=ATOM_XML)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_pdf)) as client:
        with pytest.raises(PaperAcquireError):
            await acquire_paper("1706.03762", paper_paths, "paper_fail", client=client)


@pytest.mark.asyncio
async def test_acquire_rejects_non_allowlisted_hosts(paper_paths):
    with pytest.raises(PaperAcquireError):
        acquire_mod._validate_url("https://evil.example/paper.pdf")
    with pytest.raises(PaperAcquireError):
        acquire_mod._validate_url("http://arxiv.org/pdf/1706.03762")

    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.host)
        assert request.url.host in acquire_mod.ALLOWED_HOSTS
        if request.url.host == "api.crossref.org":
            import json

            return httpx.Response(
                200,
                json={
                    "message": {
                        "title": ["DOI Paper"],
                        "DOI": "10.1234/mock",
                        "link": [
                            {
                                "URL": "https://evil.example/paper.pdf",
                                "content-type": "application/pdf",
                            }
                        ],
                    }
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PaperAcquireError):
            await acquire_paper("10.1234/mock", paper_paths, "paper_doi", client=client)
    assert "evil.example" not in fetched


# ── bounded PDF worker / parser ──────────────────────────────────────


@pytest.mark.asyncio
async def test_parse_pdf_extracts_structure_crops_and_scan(fixture_pdf, paper_paths):
    parsed = await parse_pdf(fixture_pdf, paper_paths, "paper_pdf")
    paper_dir = paper_paths.paper_dir("paper_pdf")

    assert parsed["paper_id"] == "paper_pdf"
    assert parsed["metadata"]["title"] == "Grounded Paper Title"
    assert parsed["metadata"]["pdf_sha256"] == hashlib.sha256(
        fixture_pdf.read_bytes()
    ).hexdigest()
    assert parsed["source"]["parser"] == "pdf_worker"
    assert parsed["source"]["page_count"] == 4
    assert parsed["source"]["scanned_pages"] == [4]
    assert parsed["source"]["quality_tier"] == "hybrid"

    pages = {p["page"]: p for p in parsed["pages"]}
    assert pages[4]["scanned"] is True
    assert pages[4]["page_relpath"] == "pages/page-004.png"
    assert (paper_dir / pages[4]["page_relpath"]).exists()
    assert (paper_dir / pages[4]["page_relpath"]).read_bytes().startswith(b"\x89PNG")
    assert pages[1]["removed_header_footer"] >= 2

    all_text = "\n".join(b["text"] for b in parsed["blocks"])
    assert "0.45" in all_text
    assert "Journal of Testing" not in all_text
    assert "Page 1" not in all_text
    assert "Page 2" not in all_text
    block_types = {b["type"] for b in parsed["blocks"]}
    assert "heading" in block_types
    assert "paragraph" in block_types
    # Heading detection produced ordered sections.
    section_titles = [s["title"] for s in parsed["sections"]]
    assert any("Introduction" in title for title in section_titles)
    assert any("Method" in title for title in section_titles)

    figures = {f["label"]: f for f in parsed["figures"]}
    assert "Figure 1" in figures
    fig1 = figures["Figure 1"]
    assert "0.45" in fig1["caption"]
    assert fig1["bbox"] and len(fig1["bbox"]) == 4
    assert fig1["crop_relpath"] == "crops/fig_1.png"
    assert (paper_dir / fig1["crop_relpath"]).read_bytes().startswith(b"\x89PNG")
    assert "Figure 2" in figures
    fig2 = figures["Figure 2"]
    assert len(fig2["panels"]) == 2
    for panel in fig2["panels"]:
        assert panel["label"] in ("(a)", "(b)")
        assert panel["crop_relpath"]
        assert (paper_dir / panel["crop_relpath"]).exists()

    assert parsed["tables"]
    table = parsed["tables"][0]
    assert table["label"] == "Table 1"
    assert "0.45***" in table["html"]
    assert "Ours" in table["html"]
    assert table["caption"]
    assert table["units"] == "accuracy"
    assert table["crop_relpath"] == "crops/tbl_1.png"
    assert (paper_dir / table["crop_relpath"]).read_bytes().startswith(b"\x89PNG")

    assert parsed["equations"]
    eq = parsed["equations"][0]
    assert eq["label"] == "(1)"
    assert eq["raw_latex"] == "E = mc^2"
    assert eq["bbox"] and len(eq["bbox"]) == 4
    assert eq["crop_relpath"] == "crops/eq_1.png"
    assert (paper_dir / eq["crop_relpath"]).exists()
    assert eq["context"]

    normalized = normalize_ir(parsed)
    assert normalized["paper_id"] == "paper_pdf"
    assert len(normalized["blocks"]) == len(parsed["blocks"])
    assert normalized["source"]["quality_tier"] == "hybrid"


@pytest.mark.asyncio
async def test_parse_pdf_validation_errors(tmp_path, paper_paths):
    not_pdf = tmp_path / "not.pdf"
    not_pdf.write_bytes(b"hello world")
    with pytest.raises(PaperParseError):
        await parse_pdf(not_pdf, paper_paths, "bad")
    with pytest.raises(PaperParseError):
        await parse_pdf(
            not_pdf, paper_paths, "bad", limits=PaperLimits(max_pdf_bytes=10)
        )
    with pytest.raises(PaperParseError):
        await parse_pdf(tmp_path / "missing.pdf", paper_paths, "missing")


# ── source parsers and merging ───────────────────────────────────────


ARXIV_HTML = """<html><head>
<meta name="citation_title" content="HTML Paper Title">
<meta name="citation_author" content="Alex Example">
<meta name="citation_date" content="2024/03/01">
</head><body>
<h1 class="ltx_title ltx_title_document">HTML Paper Title</h1>
<div class="ltx_abstract"><h6 class="ltx_title">Abstract</h6>
<p class="ltx_p">We show a gain of 0.45 in a feedback loop.</p></div>
<section class="ltx_section">
<h2 class="ltx_title ltx_title_section">1 Introduction</h2>
<p class="ltx_p">Intro text with value 0.45.</p>
<table class="ltx_equation ltx_eqn_table"><tr>
<td><math alttext="E = mc^{2}"><mi>E</mi></math></td>
<td><span class="ltx_tag">(1)</span></td></tr></table>
<figure class="ltx_figure"><figcaption class="ltx_caption">
<span class="ltx_tag ltx_tag_figure">Figure 1: </span>Captioned figure.
</figcaption></figure>
<figure class="ltx_table"><figcaption class="ltx_caption">
<span class="ltx_tag ltx_tag_table">Table 1: </span>Results table.
</figcaption>
<table class="ltx_tabular"><tr><th>Model</th><th>Score</th></tr>
<tr><td><span class="ltx_font_bold">Ours</span></td>
<td>0.45<sup>***</sup></td></tr></table></figure>
</section>
<div class="ltx_bibliography"><ul>
<li class="ltx_bibitem"><span class="ltx_tag">[1]</span> A. Author, Paper.</li>
</ul></div>
</body></html>"""


def test_parse_arxiv_html_source_first():
    parsed = parse_arxiv_html(ARXIV_HTML, paper_id="html_p1")
    assert parsed["paper_id"] == "html_p1"
    assert parsed["metadata"]["title"] == "HTML Paper Title"
    assert parsed["metadata"]["authors"] == ["Alex Example"]
    assert parsed["metadata"]["year"] == "2024"
    assert parsed["metadata"]["abstract"].startswith("We show a gain of 0.45")
    assert parsed["source"]["kind"] == "arxiv_html"
    block_text = " ".join(b["text"] for b in parsed["blocks"])
    assert "Intro text with value 0.45." in block_text
    assert any("Introduction" in s["title"] for s in parsed["sections"])
    assert parsed["equations"] and parsed["equations"][0]["label"] == "(1)"
    assert parsed["equations"][0]["raw_latex"] == "E = mc^{2}"
    assert parsed["figures"][0]["label"] == "Figure 1"
    assert parsed["figures"][0]["caption"] == "Captioned figure."
    assert parsed["tables"][0]["label"] == "Table 1"
    assert parsed["tables"][0]["caption"] == "Results table."
    table_html = parsed["tables"][0]["html"]
    assert "<table" in table_html
    assert "<b>Ours</b>" in table_html
    assert "<sup>***</sup>" in table_html
    assert parsed["references"][0]["label"] == "[1]"


JATS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front>
    <journal-meta><journal-title-group><journal-title>Journal of Samples</journal-title></journal-title-group></journal-meta>
    <article-meta>
      <title-group><article-title>JATS Paper Title</article-title></title-group>
      <contrib-group><contrib contrib-type="author"><name><surname>Example</surname><given-names>Alex</given-names></name></contrib></contrib-group>
      <pub-date><year>2023</year></pub-date>
      <article-id pub-id-type="doi">10.1234/jats.mock</article-id>
      <abstract><p>Abstract text with 0.45 gain.</p></abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>1 Introduction</title>
      <p>Body text with value 0.45.</p>
      <disp-formula><label>(1)</label><tex-math>E = mc^2</tex-math></disp-formula>
      <fig id="f1"><label>Figure 1</label><caption><p>JATS figure caption.</p></caption></fig>
      <table-wrap id="t1">
        <label>Table 1</label>
        <caption><p>JATS table caption.</p></caption>
        <table><tr><td><bold>Ours</bold></td><td>0.45<sup>***</sup></td></tr></table>
        <table-wrap-foot><fn>*** p &lt; 0.001</fn></table-wrap-foot>
      </table-wrap>
    </sec>
  </body>
  <back>
    <ref-list><ref id="r1"><label>[1]</label><mixed-citation>Ref text.</mixed-citation></ref></ref-list>
  </back>
</article>"""


def test_parse_jats_xml_source_first():
    parsed = parse_jats_xml(JATS_XML.encode("utf-8"), paper_id="jats_p1")
    assert parsed["metadata"]["title"] == "JATS Paper Title"
    assert parsed["metadata"]["authors"] == ["Alex Example"]
    assert parsed["metadata"]["year"] == "2023"
    assert parsed["metadata"]["venue"] == "Journal of Samples"
    assert parsed["metadata"]["doi"] == "10.1234/jats.mock"
    assert "0.45" in parsed["metadata"]["abstract"]
    body = " ".join(b["text"] for b in parsed["blocks"])
    assert "Body text with value 0.45." in body
    assert any("Introduction" in s["title"] for s in parsed["sections"])
    eq = parsed["equations"][0]
    assert eq["label"] == "(1)"
    assert eq["raw_latex"] == "E = mc^2"
    fig = parsed["figures"][0]
    assert fig["label"] == "Figure 1"
    assert fig["caption"] == "JATS figure caption."
    tbl = parsed["tables"][0]
    assert tbl["label"] == "Table 1"
    assert tbl["caption"] == "JATS table caption."
    assert "<b>Ours</b>" in tbl["html"]
    assert "0.45<sup>***</sup>" in tbl["html"]
    assert any("p < 0.001" in note for note in tbl["footnotes"])
    assert parsed["references"][0]["label"] == "[1]"
    with pytest.raises(ValueError):
        parse_jats_xml(b"<not xml", paper_id="x")
    with pytest.raises(ValueError):
        parse_jats_xml(b"<!DOCTYPE x [<!ENTITY a 'b'>]><article/>", paper_id="x")


@pytest.mark.asyncio
async def test_merge_source_and_pdf(fixture_pdf, paper_paths):
    pdf_ir = await parse_pdf(fixture_pdf, paper_paths, "paper_merge")
    source_ir = parse_arxiv_html(ARXIV_HTML, paper_id="paper_merge")
    merged = merge_source_and_pdf(source_ir, pdf_ir, paper_id="paper_merge")

    assert merged["metadata"]["title"] == "HTML Paper Title"
    assert merged["metadata"]["pdf_sha256"] == pdf_ir["metadata"]["pdf_sha256"]
    block_text = " ".join(b["text"] for b in merged["blocks"])
    assert "Intro text with value 0.45." in block_text
    assert "This paper studies a test mechanism" not in block_text
    assert merged["source"]["page_count"] == 4
    assert merged["source"]["scanned_pages"] == [4]

    fig = merged["figures"][0]
    assert fig["label"] == "Figure 1"
    assert fig["caption"] == "Captioned figure."
    assert fig["crop_relpath"] == "crops/fig_1.png"
    # PDF-only figures are preserved too.
    assert any(f["label"] == "Figure 2" for f in merged["figures"])

    tbl = merged["tables"][0]
    assert tbl["label"] == "Table 1"
    assert tbl["crop_relpath"] == "crops/tbl_1.png"
    assert "<b>Ours</b>" in tbl["html"]
    assert tbl["caption"] == "Results table."

    eq = merged["equations"][0]
    assert eq["raw_latex"] == "E = mc^{2}"
    assert eq["crop_relpath"] == "crops/eq_1.png"
    assert eq["source_route"] == "source+pdf"
    assert eq["bbox"]

    normalized = normalize_ir(merged)
    assert normalized["paper_id"] == "paper_merge"
    assert normalized["sections"]
    assert normalized["figures"][0]["crop_relpath"] == "crops/fig_1.png"


# ── equations verification ───────────────────────────────────────────


def test_verify_ir_equations_and_dimensional_check():
    ir = {
        "equations": [
            {"id": "eq_1", "raw_latex": "E = mc^2"},
            {"id": "eq_2", "raw_latex": r"\frac{a}{b} = c"},
            {"id": "eq_3", "raw_latex": r"\frac{a}{b"},
            {"id": "eq_4", "raw_latex": r"\left( x + y"},
        ]
    }
    report = verify_ir_equations(ir)
    eqmap = {eq["id"]: eq["verification"] for eq in ir["equations"]}
    assert eqmap["eq_1"]["balanced"] is True
    assert eqmap["eq_1"]["sympy_parsed"] is True
    assert eqmap["eq_1"]["ok"] is True
    assert eqmap["eq_2"]["balanced"] is True
    assert eqmap["eq_3"]["balanced"] is False
    assert eqmap["eq_3"]["ok"] is False
    assert any("unclosed" in issue for issue in eqmap["eq_3"]["issues"])
    assert eqmap["eq_4"]["balanced"] is False
    assert any("\\left" in issue for issue in eqmap["eq_4"]["issues"])
    assert report["ok"] is False
    assert report["counts"]["total"] == 4
    assert report["counts"]["balanced"] == 2

    assert verify_ir_equations({})["ok"] is True
    balanced, issues = check_latex_balance(r"\begin{matrix} a \end{matrix}")
    assert balanced is True and issues == []

    ok_dim = verify_dimensional_homogeneity(
        "v = d / t", {"v": "meter / second", "d": "meter", "t": "second"}
    )
    assert ok_dim["checked"] is True
    assert ok_dim["homogeneous"] is True
    bad_dim = verify_dimensional_homogeneity(
        "v = d * t", {"v": "meter / second", "d": "meter", "t": "second"}
    )
    assert bad_dim["checked"] is True
    assert bad_dim["homogeneous"] is False
    skipped = verify_dimensional_homogeneity("E = mc^2")
    assert skipped["checked"] is False and skipped["homogeneous"] is None


# ── multimodal enrichment with a deterministic fake LLM ──────────────


class FakePaperLLM:
    model = "deepseek-v4.1-flash"
    vision_model = "deepseek-v4.1-flash"

    def __init__(self, *, fail_contains: str | None = None, fail_code: str = "timeout"):
        self.calls: list[dict] = []
        self.fail_contains = fail_contains
        self.fail_code = fail_code

    async def cached_json(self, prompt: str, **kwargs):
        tag = kwargs.get("cache_tag", "")
        self.calls.append(
            {
                "prompt": prompt,
                "cache_tag": tag,
                "cache": kwargs.get("cache"),
                "paper_id": kwargs.get("paper_id"),
                "images": kwargs.get("images"),
            }
        )
        if self.fail_contains and self.fail_contains in prompt:
            if self.fail_code == "timeout":
                raise PaperModelError("timeout", "fake timeout", retryable=True)
            raise PaperModelError(self.fail_code, "fake auth failure")
        if "Transcribe the visible content of scanned page" in prompt:
            return {
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Scanned page text mentions a 0.45 improvement.",
                    },
                    {"type": "heading", "text": "Scanned Heading"},
                ],
                "tables": [],
                "equations": [],
                "figures": [],
                "warnings": [],
            }
        if "Refine the LaTeX transcription of display equation" in prompt:
            return {
                "latex": "E = mc^{2}",
                "confidence": 0.93,
                "notes": "clarified exponent",
            }
        if "Build a whole-paper equation symbol glossary" in prompt:
            return {
                "symbols": [
                    {
                        "symbol": "E",
                        "name": "energy",
                        "role": "variable",
                        "dimension": "M L^2 T^-2",
                        "unit": "J",
                        "scope_section": "1 Introduction",
                        "first_defined_eq_id": "eq_1",
                        "overloaded_with": [
                            {"scope_section": "Appendix", "meaning": "error term"}
                        ],
                    }
                ],
                "equation_edges": [
                    {"src": "eq_1", "dst": "eq_missing", "relation": "derivation"}
                ],
                "equation_contexts": [],
            }
        if "Step 1 visual audit" in prompt:
            if "Figure 2" in prompt:
                return {
                    "kind": "chem_structure",
                    "chem_structure": True,
                    "panels": [{"label": "(a)", "description": "ring"}],
                    "axis": {},
                    "legend": [],
                    "traps": ["stereochemistry"],
                    "confidence": 0.62,
                }
            return {
                "kind": "plot",
                "axis": {
                    "x_label": "setting",
                    "y_label": "accuracy",
                    "x_scale": "linear",
                    "y_scale": "linear",
                },
                "legend": ["Ours"],
                "traps": ["no error bars"],
                "chem_structure": False,
                "confidence": 0.82,
            }
        if "Step 2 structured extraction" in prompt:
            if '"kind": "chem_structure"' in prompt:
                return {
                    "plot_type": "diagram",
                    "trend_summary": "Two-panel schematic of before and after behavior.",
                    "uncertainty_notes": "Low confidence chemical-style structure.",
                    "panels": [
                        {"label": "(a)", "description": "Before panel behavior."},
                        {"label": "(b)", "description": "After panel behavior."},
                    ],
                    "hotspots": [
                        {
                            "label": "panel a",
                            "explanation": "Left panel shows before state.",
                            "bbox_norm": [0.05, 0.05, 0.45, 0.9],
                        }
                    ],
                    "confidence": 0.55,
                }
            return {
                "plot_type": "bar",
                "series": [
                    {
                        "name": "Ours",
                        "x": ["A"],
                        "y": [0.45],
                        "units": "accuracy",
                        "error_bars": [],
                    }
                ],
                "trend_summary": "Ours improves by 0.45 over baseline as reported in the figure caption.",
                "uncertainty_notes": "No error bars are visible.",
                "hotspots": [
                    {
                        "label": "gain bar",
                        "explanation": "The bar shows the 0.45 improvement.",
                        "bbox_norm": [0.1, 0.1, 0.6, 0.8],
                    }
                ],
                "panels": [{"label": "(a)", "description": "before"}],
                "confidence": 0.8,
            }
        if "Extract the table" in prompt:
            return {
                "html": (
                    "<table><tr><td>Model</td><td>Score</td></tr>"
                    "<tr><td>Baseline</td><td>0.45***</td></tr>"
                    "<tr><td><b>Ours</b></td><td><u>0.90</u></td></tr></table>"
                ),
                "caption": "Results summary (units: accuracy)",
                "units": "accuracy",
                "footnotes": ["*** p < 0.001"],
                "significance_notes": "*** denotes p < 0.001",
                "analysis": {"stars_preserved": True},
            }
        if "Produce a Layer-2 structural abstraction" in prompt:
            return {
                "solvent": {
                    "background": "Prior models trade accuracy against cost.",
                    "purpose": "Improve accuracy with a feedback loop.",
                    "mechanism": "Repeated feedback corrects errors.",
                    "findings": "Accuracy improves by 0.45.",
                },
                "abstract_ladder": {
                    "eli12": "A loop helps the model fix its mistakes.",
                    "first_principles": "Feedback iteratively reduces error.",
                },
                "mechanism_summary": "A recurrent correction signal reduces error over iterations by reinforcing useful updates and damping repeated mistakes.",
                "mechanism_tags": ["feedback_loop", "rate_distortion_tradeoff"],
                "causal_triples": [
                    {
                        "cause": "feedback loop",
                        "effect": "improved accuracy",
                        "relation": "increases",
                        "evidence": "The method uses a feedback loop to improve accuracy.",
                    }
                ],
                "state_variables": ["feedback strength", "accuracy"],
                "causal_dynamics": "Stronger feedback reduces error until diminishing returns.",
                "domain_tags": ["machine learning"],
                "prerequisites": [
                    {
                        "name": "Feedback loop",
                        "description": "A process where outputs are fed back as inputs to correct errors.",
                        "difficulty": 2,
                        "importance": 4,
                        "depends_on": [],
                        "probe": {
                            "question": "What does feeding errors back accomplish?",
                            "scenario": "A model iteratively corrects its own errors.",
                            "options": [
                                "It corrects errors",
                                "It removes data",
                                "It doubles cost",
                                "It stops learning",
                                "It hides mistakes",
                            ],
                            "correct_index": 1,
                            "explanation": "Because the paper states feedback improves accuracy.",
                            "counterfactual": "If feedback were removed, errors would persist.",
                        },
                    },
                    {
                        "name": "Baseline comparison",
                        "description": "Comparing a method to a baseline quantifies its gain.",
                        "difficulty": 3,
                        "importance": 3,
                        "depends_on": ["Feedback loop"],
                        # Missing probe -> deterministic fallback must fill a valid card.
                    },
                ],
            }
        if "Extract Layer-1 rhetorical/discourse units" in prompt:
            return {
                "rhetorical_units": [
                    {
                        "type": "evidence",
                        "text": "The method achieves a 0.45 gain over the baseline.",
                        "quote": "We observe a gain of 0.45 over the baseline model.",
                        "scope_conditions": ["Synthetic benchmark in this paper"],
                    },
                    {
                        "type": "claim",
                        "text": "An invented sentence not in the paper.",
                        "quote": "This sentence was never written in the paper.",
                        "scope_conditions": ["Nowhere"],
                    },
                ],
                "cited_claims": [
                    {
                        "text": "The gain is 0.45",
                        "quote": "We observe a gain of 0.45 over the baseline model.",
                        "value": "0.45",
                        "numbers": ["0.45"],
                        "source": "Results",
                    },
                    {
                        "text": "An ungrounded value 99.9",
                        "value": "99.9",
                        "numbers": ["99.9"],
                        "source": "Fake",
                    },
                ],
            }
        return {}


@pytest.mark.asyncio
async def test_enrich_paper_ir_end_to_end_with_fake_llm(
    fixture_pdf, paper_paths
):
    parsed = await parse_pdf(fixture_pdf, paper_paths, "paper_mm")
    base = normalize_ir(parsed)
    fake = FakePaperLLM()
    enriched = await enrich_paper_ir(
        base, fake, paper_paths, paper_id="paper_mm", limits=PaperLimits()
    )
    assert isinstance(enriched, dict)

    # Every model call used the disk cache contract and the right prompts.
    from app.modules.papers.settings import PROMPT_VERSIONS

    allowed_tags = set(PROMPT_VERSIONS.values())
    assert fake.calls
    for call in fake.calls:
        assert call["cache"] is paper_paths
        assert call["paper_id"] == "paper_mm"
        assert call["cache_tag"] in allowed_tags
    joined_prompts = "\n".join(call["prompt"] for call in fake.calls)
    for required_prompt in (
        "Transcribe the visible content of scanned page",
        "Step 1 visual audit",
        "Step 2 structured extraction",
        "Extract the table",
        "Refine the LaTeX transcription of display equation",
        "Build a whole-paper equation symbol glossary",
        "Produce a Layer-2 structural abstraction",
        "Extract Layer-1 rhetorical/discourse units",
    ):
        assert required_prompt in joined_prompts

    final = normalize_ir(enriched)
    assert final["provenance"]["model"] == "deepseek-v4.1-flash"
    assert final["provenance"]["vision_model"] == "deepseek-v4.1-flash"
    assert final["provenance"]["prompt_hashes"]["structural"] == PROMPT_VERSIONS["structural"]
    assert "equation_report" in final["provenance"]

    # Scanned-page OCR blocks appended with page provenance.
    ocr_blocks = [b for b in final["blocks"] if b.get("page") == 4]
    assert any("Scanned page text mentions a 0.45 improvement." in b["text"] for b in ocr_blocks)
    assert all(b.get("page") == 4 for b in ocr_blocks)

    # Figures: analysis, hotspots, low_confidence chem structure, panels.
    figs = {f["label"]: f for f in final["figures"]}
    fig1 = figs["Figure 1"]
    assert fig1["analysis"]["plot_type"] == "bar"
    assert "0.45" in fig1["analysis"]["trend_summary"]
    assert fig1["analysis"]["confidence"] == 0.8
    assert fig1["hotspots"] and fig1["hotspots"][0]["bbox_norm"] == [0.1, 0.1, 0.6, 0.8]
    fig2 = figs["Figure 2"]
    assert fig2.get("low_confidence") == "chem_structure"
    assert fig2["analysis"].get("chem_structure") is True
    assert len(fig2["panels"]) == 2
    assert all(p.get("crop_relpath") for p in fig2["panels"])
    assert any("Before panel" in str(p.get("description")) for p in fig2["panels"])

    # Tables preserve semantic HTML/formatting and footnotes.
    table = final["tables"][0]
    assert "0.45***" in table["html"]
    assert "<b>Ours</b>" in table["html"]
    assert "<u>0.90</u>" in table["html"]
    assert "*** p < 0.001" in table["footnotes"]
    assert table["units"] == "accuracy"
    assert table["analysis"]["significance_notes"].startswith("***")

    # Equations: refined LaTeX, symbols, no invalid edges, verification report.
    eq = final["equations"][0]
    assert eq["raw_latex"] == "E = mc^{2}"
    assert eq["verification"]["balanced"] is True
    assert eq["verification"]["ok"] is True
    assert final["provenance"]["equation_report"]["ok"] is True
    assert any(s["symbol"] == "E" and s["name"] == "energy" for s in final["symbols"])
    assert all(edge["src"] in {e["id"] for e in final["equations"]} for edge in final["equation_edges"])

    # Structural layer with guaranteed >=3 prerequisites + valid probes.
    structural = final["structural"]
    assert all(structural["solvent"].get(k) for k in ("background", "purpose", "mechanism", "findings"))
    assert all(structural["abstract_ladder"].get(k) for k in ("eli12", "first_principles", "practitioner", "critic"))
    assert structural["mechanism_summary"]
    assert "feedback_loop" in structural["mechanism_tags"]
    assert structural["causal_triples"]
    assert structural["state_variables"]
    assert structural["causal_dynamics"]
    assert structural["failure_modes"]
    assert structural["domain_tags"]
    prereqs = structural["prerequisites"]
    assert len(prereqs) >= 3
    for prereq in prereqs:
        assert prereq["name"] and prereq["description"]
        probe = prereq["probe"]
        assert probe["question"]
        assert probe["scenario"]
        assert len(probe["options"]) == 4
        assert len(set(probe["options"])) == 4
        assert isinstance(probe["correct_index"], int)
        assert 0 <= probe["correct_index"] < 4
        assert probe["explanation"]
        assert probe["counterfactual"]
        assert 0 <= probe["correct_index"] <= 3

    # Layer 1 rhetorical units: grounded vs ungrounded quote detection.
    units = final["rhetorical_units"]
    assert units
    grounded = [
        u for u in units if u.get("quote") == "We observe a gain of 0.45 over the baseline model."
    ]
    ungrounded = [
        u for u in units if u.get("quote") == "This sentence was never written in the paper."
    ]
    assert grounded and grounded[0]["quote_grounded"] is True
    assert grounded[0]["verification_status"] == "grounded"
    assert ungrounded and ungrounded[0]["quote_grounded"] is False
    assert ungrounded[0]["verification_status"] == "ungrounded"

    # Cited claim numeric grounding.
    claims = final["cited_claims"]
    grounded_claim = next(c for c in claims if "0.45" in str(c.get("value")))
    assert grounded_claim["numbers_grounded"] is True
    bad_claim = next(c for c in claims if "99.9" in str(c.get("value")))
    assert bad_claim["numbers_grounded"] is False
    assert "99.9" in bad_claim["ungrounded_numbers"]


@pytest.mark.asyncio
async def test_enrich_paper_ir_propagates_auth_errors_and_degrades_items(
    fixture_pdf, paper_paths
):
    parsed = await parse_pdf(fixture_pdf, paper_paths, "paper_err")
    base = normalize_ir(parsed)

    fatal = FakePaperLLM(
        fail_contains="Produce a Layer-2 structural abstraction",
        fail_code="provider_auth",
    )
    with pytest.raises(PaperModelError) as excinfo:
        await enrich_paper_ir(base, fatal, paper_paths, paper_id="paper_err")
    assert excinfo.value.code == "provider_auth"

    # Non-fatal per-figure timeout degrades into warnings and still returns IR.
    nonfatal = FakePaperLLM(
        fail_contains="Step 1 visual audit", fail_code="timeout"
    )
    enriched = await enrich_paper_ir(
        base, nonfatal, paper_paths, paper_id="paper_err"
    )
    warnings = enriched["source"]["warnings"]
    assert any("degraded" in warning and "figure" in warning for warning in warnings)
    final = normalize_ir(enriched)
    assert final["structural"]["prerequisites"]
    assert len(final["structural"]["prerequisites"]) >= 3


# ── regression tests for overhaul fixes ──────────────────────────────


def test_parse_arxiv_html_inline_math_footnotes_eq_collision_and_cite():
    html = """<html><head><meta name="citation_title" content="Regression Paper"></head>
    <body><div class="ltx_document">
    <section class="ltx_section"><h2 class="ltx_title">1 Setup</h2>
    <p class="ltx_p">Adam uses <math alttext="\\beta_{1}=0.9 , \\beta_{2}=0.98"><mi>b</mi></math> and stabilizes training.</p>
    <span class="ltx_cite">[12]</span>
    <table class="ltx_equation ltx_eqn_table"><tr>
    <td><math alttext="\\displaystyle\\text{where}~\\mathrm{head_{i}} \\displaystyle= x"></math></td>
    <td><span class="ltx_tag">(5)</span></td></tr></table>
    <table class="ltx_equation ltx_eqn_table"><tr>
    <td><math alttext="\\displaystyle y = z + 1"></math></td>
    <td><span class="ltx_tag">(5)</span></td></tr></table>
    <figure class="ltx_table"><figcaption class="ltx_caption">Table S1: Ablation results.</figcaption>
    <table class="ltx_tabular"><tr><th>Run</th><th>Acc</th></tr><tr><td>A</td><td>91.2</td></tr></table>
    <div class="ltx_footnote">Trained for 10 epochs.</div></figure>
    <figure class="ltx_figure"><figcaption class="ltx_caption">Figure IV: Overview.</figcaption></figure>
    </section></div></body></html>"""
    parsed = parse_arxiv_html(html, paper_id="reg_html")
    body = " ".join(b["text"] for b in parsed["blocks"])
    assert "$\\beta_{1}=0.9 , \\beta_{2}=0.98$" in body
    assert "[12]" in body
    assert parsed["source"]["has_ltx_structure"] is True

    eq1, eq2 = parsed["equations"][0], parsed["equations"][1]
    assert "\\displaystyle" not in eq1["raw_latex"]
    assert not eq1["raw_latex"].startswith("\\text{where}")
    assert eq1["label"] == "(5)"
    assert eq2["label"] == "(5b)"
    assert eq2["raw_label"] == "(5)"

    assert parsed["tables"][0]["label"] == "Table S1"
    assert "Trained for 10 epochs." in parsed["tables"][0]["footnotes"]
    assert parsed["figures"][0]["label"] == "Figure IV"

    # Bad non-LaTeXML HTML must not clobber a rich PDF IR.
    bad_html_ir = parse_arxiv_html(
        "<html><body><p>Conversion failed.</p></body></html>", paper_id="reg_html"
    )
    pdf_ir = {
        "paper_id": "reg_html",
        "metadata": {"title": "Real PDF"},
        "source": {"kind": "pdf", "parser": "pdf_worker", "page_count": 5},
        "blocks": [{"id": f"blk_{i}", "type": "paragraph", "text": f"Para {i}", "page": 1} for i in range(12)],
        "sections": [{"id": "sec_1", "title": "Intro", "level": 1, "page": 1, "blocks": [f"blk_{i}" for i in range(12)]}],
    }
    merged = merge_source_and_pdf(bad_html_ir, pdf_ir, paper_id="reg_html")
    assert len(merged["blocks"]) == 12
    assert any("lacked valid article structure" in w for w in merged["source"]["warnings"])


@pytest.mark.asyncio
async def test_acquire_rejects_latexml_error_and_fetches_doi_arxiv_html_and_version(
    tmp_path, paper_paths
):
    pdf_bytes = build_test_pdf_bytes(tmp_path)

    # HTTP 200 LaTeXML conversion error page rejected.
    def error_html_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=ATOM_XML)
        if request.url.path.startswith("/html/"):
            return httpx.Response(
                200,
                text="<html><body><p>No HTML for this paper. Conversion failed.</p></body></html>",
                headers={"content-type": "text/html"},
            )
        if request.url.path.startswith("/pdf/1706.03762v7"):
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(error_html_handler)) as client:
        res = await acquire_paper("1706.03762", paper_paths, "p_err_html", client=client)
    assert res["html_relpath"] is None
    assert res["source_format"] == "pdf"
    assert res["metadata"]["arxiv_version"] == "1706.03762v7"
    assert any("conversion error" in w for w in res["warnings"])

    # DOI resolving an arXiv ID opportunistically fetches /html/{id}.
    def doi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.crossref.org":
            return httpx.Response(200, json={"message": {"title": ["DOI Arxiv"], "DOI": "10.1234/a"}})
        if request.url.host == "api.openalex.org":
            return httpx.Response(
                200,
                json={
                    "title": "DOI Arxiv",
                    "ids": {"arxiv": "https://arxiv.org/abs/1706.03762"},
                    "locations": [],
                },
            )
        if request.url.host == "arxiv.org" and request.url.path == "/html/1706.03762":
            return httpx.Response(200, text=HTML_SOURCE, headers={"content-type": "text/html"})
        if request.url.host == "arxiv.org" and request.url.path == "/pdf/1706.03762":
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(doi_handler)) as client:
        res_doi = await acquire_paper("10.1234/a", paper_paths, "p_doi_arx", client=client)
    assert res_doi["source_format"] == "arxiv_html"
    assert res_doi["html_relpath"] == "source/source.html"
    assert res_doi["metadata"]["arxiv_id"] == "1706.03762"


@pytest.mark.asyncio
async def test_pdf_worker_moddate_stamp_caption_clamp_padding_and_equations(
    tmp_path, paper_paths
):
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    # Rotated vertical arXiv margin stamp must not become a section heading.
    page.insert_text(
        (18, 520),
        "arXiv:1512.03385v1 [cs.CV] 10 Dec 2015",
        fontsize=14,
        fontname="helv",
        rotate=90,
    )
    page.insert_text((72, 80), "Multi-Line Research", fontsize=20, fontname="hebo")
    page.insert_text((72, 104), "Paper Title", fontsize=20, fontname="hebo")
    page.insert_text((72, 140), "1. Introduction", fontsize=13, fontname="hebo")
    page.insert_text((72, 165), "We define residual learning as follows.", fontsize=10, fontname="helv")
    page.insert_text((110, 195), "y = F(x, {Wi}) + x.", fontsize=10, fontname="helv")
    page.insert_text((520, 195), "(1)", fontsize=10, fontname="helv")
    # Diagram header right above graphic + graphic close to caption.
    page.insert_text((120, 232), "Scaled Dot-Product Attention", fontsize=9, fontname="hebo")
    page.draw_rect(fitz.Rect(100, 240, 300, 340), color=(0, 0, 0), width=1)
    page.insert_text((100, 351), "Figure 4: Attention diagram.", fontsize=9, fontname="helv")
    doc.set_metadata({"modDate": "D:20240101000000Z"})
    pdf_path = tmp_path / "reg.pdf"
    pdf_path.write_bytes(doc.tobytes())
    doc.close()

    parsed = await parse_pdf(pdf_path, paper_paths, "paper_reg")
    assert parsed["metadata"]["year"] == ""
    assert parsed["metadata"]["year_source"] == "pdf_date"
    assert parsed["metadata"]["pdf_date_year"] == "2024"
    assert parsed["metadata"]["arxiv_id"] == "1512.03385"
    assert parsed["metadata"]["title"] == "Multi-Line Research Paper Title"
    assert all("arXiv:1512.03385" not in s["title"] for s in parsed["sections"])
    assert parsed["equations"], "expected ResNet-style equation (1) to be detected"
    assert parsed["equations"][0]["label"] == "(1)"

    fig4 = next(f for f in parsed["figures"] if f["label"] == "Figure 4")
    # Caption sits at y~342..354; figure bbox must stop strictly above caption and include header.
    cap_block = next(b for b in parsed["blocks"] if b.get("caption_label") == "Figure 4")
    assert fig4["bbox"][3] <= cap_block["bbox"][1] - 1.5
    assert fig4["bbox"][1] <= 232.0
    # Padding applied once (not double 8pt): bottom of graphic is 340, clamped below caption.
    assert fig4["bbox"][0] >= 95.0 and fig4["bbox"][0] <= 98.0


def test_equations_safe_ast_subscripts_and_symbol_units():
    from app.modules.papers.equations import _latex_to_plain

    assert "x_ij" in _latex_to_plain(r"x_{ij} = 1")
    bad_syntax = verify_dimensional_homogeneity(
        "v = __import__('os').system('echo hi')",
        {"v": "meter / second"},
    )
    assert bad_syntax["checked"] is False

    ir = {
        "equations": [{"id": "eq_1", "raw_latex": "v = d / t"}],
        "symbols": [
            {"symbol": "v", "unit": "meter / second"},
            {"symbol": "d", "unit": "meter"},
            {"symbol": "t", "unit": "second"},
        ],
    }
    report = verify_ir_equations(ir)
    assert report["counts"]["dimensional_checked"] == 1
    assert report["counts"]["dimensional_mismatches"] == 0
    assert ir["equations"][0]["verification"]["dimensional"]["homogeneous"] is True


@pytest.mark.asyncio
async def test_multimodal_corpus_stratified_protection_taboo_glossary_and_progress(
    paper_paths
):
    from app.modules.papers.multimodal import _merge_symbols, _paper_corpus

    # Stratified corpus keeps Conclusion + FIGURES/TABLES/EQUATIONS even when truncated.
    big_sections = [
        {"id": "s1", "title": "1 Introduction", "level": 1, "page": 1, "blocks": ["b1"]},
        {"id": "s2", "title": "2 Method", "level": 1, "page": 2, "blocks": ["b2"]},
        {"id": "s3", "title": "5 Conclusion", "level": 1, "page": 10, "blocks": ["b3"]},
    ]
    big_ir = {
        "metadata": {"title": "Big Paper", "abstract": "Short abstract."},
        "sections": big_sections,
        "blocks": [
            {"id": "b1", "section_id": "s1", "page": 1, "text": "INTRO_WORD " * 2500},
            {"id": "b2", "section_id": "s2", "page": 2, "text": "METHOD_WORD " * 2500},
            {"id": "b3", "section_id": "s3", "page": 10, "text": "CONCLUSION_SENTINEL " * 100},
        ],
        "figures": [{"id": "fig_1", "label": "Figure 1", "page": 3, "caption": "FIG_INDEX_SENTINEL"}],
        "tables": [{"id": "tbl_1", "label": "Table 1", "page": 4, "caption": "TBL_INDEX_SENTINEL"}],
        "equations": [{"id": "eq_1", "label": "(1)", "raw_latex": "E=mc^2", "context": "EQ_INDEX_SENTINEL"}],
    }
    corpus = _paper_corpus(big_ir, 6000)
    assert "CONCLUSION_SENTINEL" in corpus
    assert "FIG_INDEX_SENTINEL" in corpus
    assert "TBL_INDEX_SENTINEL" in corpus
    assert "EQ_INDEX_SENTINEL" in corpus

    # Glossary keeps short name separate from meaning.
    syms = _merge_symbols(
        [],
        [{"symbol": "Q", "name": "query matrix", "meaning": "Linearly projected token queries"}],
    )
    assert syms[0]["name"] == "query matrix"
    assert syms[0]["meaning"] == "Linearly projected token queries"

    # Protect native HTML table + balanced source+pdf equation, leave taboo prose intact, emit progress.
    crop_path = paper_paths.crop_path("p_protect", "eq_1.png")
    crop_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    tbl_crop = paper_paths.crop_path("p_protect", "tbl_1.png")
    tbl_crop.write_bytes(b"\x89PNG\r\n\x1a\n")
    ir = {
        "paper_id": "p_protect",
        "metadata": {"title": "Protect Test", "abstract": "We achieve 0.50 gain."},
        "sections": [{"id": "s1", "title": "1 Intro", "level": 1, "page": 1, "blocks": ["b1"]}],
        "blocks": [{"id": "b1", "section_id": "s1", "type": "paragraph", "page": 1, "text": "We achieve 0.50 gain."}],
        "tables": [
            {
                "id": "tbl_1",
                "label": "Table 1",
                "caption": "Native HTML",
                "source": "source+pdf",
                "crop_relpath": "crops/tbl_1.png",
                "html": "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>",
            }
        ],
        "equations": [
            {
                "id": "eq_1",
                "label": "(1)",
                "source_route": "source+pdf",
                "crop_relpath": "crops/eq_1.png",
                "raw_latex": "y = x^{2}",
                "latex": "y = x^{2}",
            }
        ],
    }

    class ProtectFakeLLM:
        model = "deepseek-v4.1-flash"
        vision_model = "deepseek-v4.1-flash"

        async def cached_json(self, prompt: str, **kwargs):
            if "Extract the table" in prompt:
                return {"html": "<table><tr><td>OVERWRITTEN</td></tr></table>", "significance_notes": "note"}
            if "Refine the LaTeX" in prompt:
                raise AssertionError("balanced source+pdf equation must not be sent for VLM overwrite")
            if "Produce a Layer-2 structural abstraction" in prompt:
                return {
                    "mechanism_summary": "Attention aggregates token scores across positions.",
                    "taboo_terms_avoided": ["attention"],
                }
            return {}

    progress_events: list[tuple[float, str]] = []
    out = await enrich_paper_ir(
        ir,
        ProtectFakeLLM(),
        paper_paths,
        paper_id="p_protect",
        progress_cb=lambda p, m: progress_events.append((p, m)),
    )
    assert "OVERWRITTEN" not in out["tables"][0]["html"]
    assert out["tables"][0]["analysis"]["native_html_preserved"] is True
    assert out["equations"][0]["raw_latex"] == "y = x^{2}"
    assert "Attention aggregates" in out["structural"]["mechanism_summary"]
    assert "relevant component" not in out["structural"]["mechanism_summary"]
    assert "item" not in out["structural"]["mechanism_summary"]
    assert any("taboo term" in w for w in out["provenance"]["warnings"])
    assert out["structural"]["solvent_source"] == "fallback"
    assert all(p["probe"]["source"] == "fallback" for p in out["structural"]["prerequisites"])
    assert progress_events and progress_events[0][0] == 0.45 and progress_events[-1][0] == 0.84
