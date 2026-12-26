"""Fast always-on QA gate + optional RAM-gated Playwright smoke gate.

``run_fast_qa(html, ir, *, blueprint=None, max_bytes=...)`` is pure Python +
``node --check`` (when Node is available) and typically finishes in well under
a second with a tiny memory footprint.

``run_playwright_qa(html_path, *, output_dir=None, min_free_mb=512)`` is opt-in
only: it checks ``/proc/meminfo`` ``MemAvailable`` and skips cleanly when RAM
is low or Playwright is not importable.
"""

from __future__ import annotations

import base64
import binascii
import html as _html
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from app.modules.papers.ir import normalize_ws, ungrounded_numbers, utc_now
from app.modules.papers.settings import (
    ARTIFACT_SIZE_MAX_BYTES,
    ARTIFACT_SIZE_WARN_BYTES,
    BRIDGE_PROTOCOL,
)

_ALLOWED_NAMESPACE_URL_RE = re.compile(
    r"^https?://www\.w3\.org/(?:2000/svg|1998/Math/MathML|1999/xlink|1999/xhtml|XML/1998/namespace)(?:[/#].*)?$",
    re.I,
)
_CSP_REQUIRED = {
    "default-src": "'none'",
    "script-src": "'unsafe-inline'",
    "style-src": "'unsafe-inline'",
    "img-src": "data: blob:",
    "font-src": "data:",
    "connect-src": "'none'",
    "frame-src": "'none'",
    "form-action": "'none'",
}
_FORBIDDEN_JS_APIS_RE = re.compile(
    r"\b(?:XMLHttpRequest|WebSocket|EventSource|WebTransport|RTCPeerConnection|importScripts)\b"
    r"|\bnavigator\s*\.\s*sendBeacon\b"
    r"|\bsendBeacon\s*\("
    r"|(?<![.\w$])fetch\s*\((?!\s*\)\s*\{)"
    r"|\b(?:window|self|globalThis|parent|top)\s*\.\s*fetch\s*\("
)
_URL_IN_SCRIPT_RE = re.compile(r"https?://[^\s\"'`<>)\]}]+", re.I)
_PROTOCOL_RELATIVE_URL_RE = re.compile(
    r"(?<![:/\w])//[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/[^\s\"'`<>)]*)?"
)
_ATTR_URL_RE = re.compile(
    r"(?is)\b(src|href|action|formaction|poster|srcset|data|background|xlink:href)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))"
)
_TAG_RE = re.compile(r"(?is)<([a-zA-Z][a-zA-Z0-9:-]*)\b([^>]*)>")
_IMG_DATA_RE = re.compile(
    r"data:image/([a-zA-Z0-9.+-]+);base64,([^\"'\s<>)]+)", re.I
)


def _strip_scripts_styles(html: str) -> str:
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script\s*>", " ", html)
    text = re.sub(r"(?is)<style\b[^>]*>.*?</style\s*>", " ", text)
    text = re.sub(r"(?is)<!--.*?-->", " ", text)
    return text


def _visible_text(html: str) -> str:
    text = _strip_scripts_styles(html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = _html.unescape(text)
    return normalize_ws(text)


def _extract_scripts(html: str) -> list[dict[str, str]]:
    scripts: list[dict[str, str]] = []
    for match in re.finditer(r"(?is)<script\b([^>]*)>(.*?)</script\s*>", html):
        attrs = match.group(1) or ""
        content = match.group(2) or ""
        src_match = re.search(r"""(?is)\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", attrs)
        src = ""
        if src_match:
            src = src_match.group(1) or src_match.group(2) or src_match.group(3) or ""
        type_match = re.search(r"""(?is)\btype\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", attrs)
        stype = ""
        if type_match:
            stype = (type_match.group(1) or type_match.group(2) or type_match.group(3) or "").strip().lower()
        scripts.append({"attrs": attrs, "src": src.strip(), "type": stype, "content": content})
    return scripts


def _check_csp(html: str) -> tuple[bool, str]:
    csp_values: list[str] = []
    for tag in re.finditer(r"(?is)<meta\b[^>]*>", html):
        attrs = tag.group(0)
        equiv = re.search(r"""(?is)\bhttp-equiv\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", attrs)
        if not equiv:
            continue
        equiv_val = (equiv.group(1) or equiv.group(2) or equiv.group(3) or "").strip().lower()
        if equiv_val != "content-security-policy":
            continue
        content = re.search(r"""(?is)\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", attrs)
        if not content:
            return False, "CSP meta tag has no content attribute"
        csp_values.append(_html.unescape(content.group(1) or content.group(2) or content.group(3) or ""))
    if not csp_values:
        return False, "missing Content-Security-Policy meta tag"
    if len(csp_values) > 1:
        return False, "multiple CSP meta tags found"
    csp = csp_values[0]
    directives: dict[str, str] = {}
    for raw_part in csp.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        pieces = part.split(None, 1)
        name = pieces[0].lower()
        value = normalize_ws(pieces[1]).lower() if len(pieces) > 1 else ""
        directives[name] = value
    for name, expected in _CSP_REQUIRED.items():
        if name not in directives:
            return False, f"CSP missing directive {name}"
        actual = directives[name]
        if actual != expected:
            return False, f"CSP directive {name} is {actual!r}, expected {expected!r}"
    for name in directives:
        if name not in _CSP_REQUIRED:
            return False, f"CSP contains unexpected directive {name!r}"
    return True, "strict CSP directives present"


def _check_external_urls(html: str, scripts: list[dict[str, str]]) -> list[str]:
    errors: list[str] = []

    def is_external(value: str) -> bool:
        v = value.strip().lower()
        return v.startswith("http://") or v.startswith("https://") or v.startswith("//")

    # HTML attributes (scan active markup outside script/style blocks/comments)
    markup = re.sub(r"(?is)<script\b[^>]*>.*?</script\s*>", " ", html)
    markup = re.sub(r"(?is)<style\b[^>]*>.*?</style\s*>", " ", markup)
    markup = re.sub(r"(?is)<!--.*?-->", " ", markup)
    for tag_match in _TAG_RE.finditer(markup):
        tag = tag_match.group(1).lower()
        attrs = tag_match.group(2) or ""
        if tag in ("script",) and re.search(r"""(?is)\bsrc\s*=""", attrs):
            errors.append("external_urls: <script> tag has a src attribute (inline scripts only)")
        for attr_match in _ATTR_URL_RE.finditer(attrs):
            attr = attr_match.group(1).lower()
            value = attr_match.group(2)
            if value is None:
                value = attr_match.group(3) if attr_match.group(3) is not None else attr_match.group(4)
            value = _html.unescape(str(value or "")).strip()
            if not value:
                continue
            if is_external(value):
                errors.append(f"external_urls: {attr} attribute references external URL")
                continue
            if tag == "link" and attr == "href":
                errors.append("external_urls: <link> tag references a non-inline stylesheet/resource")
            if tag == "img" and attr == "src" and not value.lower().startswith(("data:image/", "blob:")):
                errors.append("external_urls: <img> src must be an embedded data URI")
            if attr == "srcset":
                errors.append("external_urls: srcset is not allowed in the single-file artifact")

    # CSS url() / @import in <style> blocks and style attributes
    css_chunks: list[str] = []
    for m in re.finditer(r"(?is)<style\b[^>]*>(.*?)</style\s*>", html):
        css_chunks.append(m.group(1))
    for m in re.finditer(r"""(?is)\bstyle\s*=\s*(?:"([^"]*)"|'([^']*)')""", html):
        css_chunks.append(m.group(1) or m.group(2) or "")
    for css in css_chunks:
        if re.search(r"(?i)@import\b", css):
            errors.append("external_urls: CSS @import is not allowed")
        for url_match in re.finditer(r"""(?is)url\(\s*(?:"([^"]*)"|'([^']*)'|([^)]*))\s*\)""", css):
            value = (url_match.group(1) or url_match.group(2) or url_match.group(3) or "").strip()
            low = value.lower()
            if not value:
                continue
            if low.startswith(("data:", "#")):
                continue
            errors.append("external_urls: CSS url() references a non-embedded resource")

    # JS network APIs + literal external URLs (XML namespaces whitelisted)
    for idx, script in enumerate(scripts):
        if script.get("src"):
            continue
        content = script.get("content") or ""
        if script.get("type") in ("application/json", "application/ld+json"):
            continue
        api_match = _FORBIDDEN_JS_APIS_RE.search(content)
        if api_match:
            errors.append(
                f"external_urls: inline script {idx} uses network API {api_match.group(0).strip()!r}"
            )
        for url_match in _URL_IN_SCRIPT_RE.finditer(content):
            url = url_match.group(0)
            if _ALLOWED_NAMESPACE_URL_RE.match(url):
                continue
            errors.append(f"external_urls: inline script {idx} contains external URL literal")
            break
        for rel_match in _PROTOCOL_RELATIVE_URL_RE.finditer(content):
            rel = rel_match.group(0)
            if rel.startswith("//www.w3.org/"):
                continue
            errors.append(f"external_urls: inline script {idx} contains protocol-relative URL")
            break
    # De-duplicate while ordering stable
    return list(dict.fromkeys(errors))


def _check_katex(html: str, visible: str) -> tuple[bool, bool, str, str]:
    has_katex = "katex" in html.lower()
    # Delimiter balance is checked on visible text (scripts/styles/attrs removed).
    escaped_stripped = re.sub(r"\\\$", "", visible)
    # Ignore unambiguous currency tokens (e.g. "$5", "$12.50", "$1,000") when checking
    # unbalanced single-$ math delimiters so prose costs do not false-positive.
    single_dollars = escaped_stripped.count("$")
    if single_dollars % 2 != 0:
        currency_stripped = re.sub(
            r"\$\d+(?:,\d{3})*(?:\.\d+)?(?:[KMBkmb]|%)?(?=[\s.,;:!?)]|$)",
            "",
            escaped_stripped,
        )
        if currency_stripped.count("$") % 2 == 0:
            escaped_stripped = currency_stripped
            single_dollars = escaped_stripped.count("$")
    double_dollars = escaped_stripped.count("$$")
    unmatched = False
    detail_parts = []
    if single_dollars % 2 != 0:
        unmatched = True
        detail_parts.append("unbalanced $ math delimiter")
    if double_dollars % 2 != 0:
        unmatched = True
        detail_parts.append("unbalanced $$ math display delimiter")
    open_paren = len(re.findall(r"\\\(", escaped_stripped))
    close_paren = len(re.findall(r"\\\)", escaped_stripped))
    open_bracket = len(re.findall(r"\\\[", escaped_stripped))
    close_bracket = len(re.findall(r"\\\]", escaped_stripped))
    if open_paren != close_paren:
        unmatched = True
        detail_parts.append("unbalanced \\( \\) math delimiters")
    if open_bracket != close_bracket:
        unmatched = True
        detail_parts.append("unbalanced \\[ \\] math delimiters")
    return has_katex, not unmatched, detail_parts[0] if detail_parts else "math delimiters balanced", ""


_SYNTHETIC_DEFAULT_YS = [0.08, 0.2, 0.39, 0.56, 0.72, 0.83, 0.9]
_RAW_LATEX_OUTSIDE_MATH_RE = re.compile(
    r"\\(?:beta|alpha|gamma|delta|epsilon|varepsilon|theta|lambda|mu|sigma|tau|phi|psi|omega)_\{|\\epsilon\b|\\frac\{|\\mathrm\{|\\sqrt\{"
)
_HEX_ID_CORRUPTION_RE = re.compile(
    r"(?:[A-Za-z0-9_]+:\s*a stated value|a stated value[0-9a-f]{4,})",
    re.I,
)
_ROLE_ECHO_WORDS = frozenset({"variable", "parameter", "hyperparam", "operator", "term", "constant", "function", "index"})


def _visible_outside_math(html: str) -> str:
    text = _strip_scripts_styles(html)
    # Remove elements that intentionally contain raw LaTeX/KaTeX source or rendered math.
    text = re.sub(
        r'(?is)<(span|div)\b[^>]*class="[^"]*(?:\bmath\b|\beq-render\b|\bkatex\b)[^"]*"[^>]*>.*?</\1\s*>',
        " ",
        text,
    )
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return normalize_ws(_html.unescape(text))


def _check_reading_ux(html: str, blueprint: dict[str, Any] | None) -> list[str]:
    """Warning-level reading-UX quality checks (never hard-fail security gates)."""
    ux_warnings: list[str] = []
    visible = _visible_text(html)
    visible_nomath = _visible_outside_math(html)
    bp = blueprint if isinstance(blueprint, dict) else {}

    if bp.get("_blueprint_source") == "deterministic_fallback":
        ux_warnings.append("reading_ux: deterministic_fallback blueprint used (LLM narrative unavailable)")

    low_vis = visible.lower()
    if "a stated value" in low_vis or "a stated share" in low_vis:
        ux_warnings.append("reading_ux: placeholder text ('a stated value'/'a stated share') found in visible output")

    if _HEX_ID_CORRUPTION_RE.search(html) or (bp and _HEX_ID_CORRUPTION_RE.search(json.dumps(bp, default=str))):
        ux_warnings.append("reading_ux: corrupted hex/prefixed identifier detected")

    if "**Paper context.**" in html or (bp and "**Paper context.**" in json.dumps(bp, default=str)):
        ux_warnings.append("reading_ux: raw '**Paper context.**' markdown prefix detected")

    if _RAW_LATEX_OUTSIDE_MATH_RE.search(visible_nomath):
        ux_warnings.append("reading_ux: raw LaTeX command found outside KaTeX math container")

    # Duplicate figure_ids / equation_ids across sections
    sections = bp.get("sections") if isinstance(bp.get("sections"), list) else []
    for field in ("figure_ids", "equation_ids"):
        seen: set[str] = set()
        dups: list[str] = []
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            for item in sec.get(field) or []:
                sid = str(item)
                if sid in seen and sid not in dups:
                    dups.append(sid)
                seen.add(sid)
        if dups:
            ux_warnings.append(f"reading_ux: duplicate {field} across sections: {', '.join(dups[:6])}")

    # POE gate appearing after its associated figure in DOM order
    for match in re.finditer(r'class="poe-gate"[^>]*data-figure-id="([^"]+)"', html):
        fid = _html.unescape(match.group(1))
        poe_pos = match.start()
        fig_match = re.search(rf'class="figure-panel"[^>]*data-figure-id="{re.escape(match.group(1))}"', html)
        if fig_match and fig_match.start() < poe_pos:
            ux_warnings.append(f"reading_ux: POE gate rendered after its associated figure ({fid})")

    # Fake giant hotspot placeholder
    has_fake_hs = "Main data region" in visible
    if not has_fake_hs:
        for ov in bp.get("figure_overlays") or []:
            if isinstance(ov, dict):
                for hs in ov.get("hotspots") or []:
                    if isinstance(hs, dict) and str(hs.get("label") or "").strip().lower() == "main data region":
                        has_fake_hs = True
                        break
    if has_fake_hs:
        ux_warnings.append("reading_ux: synthetic 'Main data region' hotspot detected")

    # Scrambled / sparse matrix cells
    for sim in bp.get("simulations") or []:
        if isinstance(sim, dict) and sim.get("kind") == "matrix":
            pts = [p for p in (sim.get("points") or []) if isinstance(p, dict)]
            if pts and all("row" in p and "col" in p for p in pts):
                try:
                    max_r = max(int(p["row"]) for p in pts)
                    max_c = max(int(p["col"]) for p in pts)
                    if len(pts) < (max_r + 1) * (max_c + 1):
                        ux_warnings.append(f"reading_ux: sparse/incomplete matrix grid in {sim.get('id') or 'matrix'}")
                except (TypeError, ValueError):
                    pass

    # Glossary echoing name verbatim inside meaning
    echoed: list[str] = []
    for entry in bp.get("glossary") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        meaning = str(entry.get("meaning") or "").strip()
        if not name or not meaning:
            continue
        ml, nl = meaning.lower(), name.lower()
        if ml == nl:
            echoed.append(str(entry.get("symbol") or name))
        elif ml.startswith(nl + " — "):
            tail = ml[len(nl) + 3 :].strip()
            if tail in _ROLE_ECHO_WORDS:
                echoed.append(str(entry.get("symbol") or name))
    if echoed:
        ux_warnings.append(f"reading_ux: glossary echoes name in meaning for {', '.join(echoed[:6])}")

    # Identical synthetic [0.08..0.9] curves across >= 2 simulations
    default_curve_count = 0
    for sim in bp.get("simulations") or []:
        if isinstance(sim, dict) and sim.get("kind") == "slider_plot":
            pts = [p for p in (sim.get("points") or []) if isinstance(p, dict) and isinstance(p.get("y"), (int, float))]
            ys = [round(float(p["y"]), 2) for p in pts]
            if ys == _SYNTHETIC_DEFAULT_YS:
                default_curve_count += 1
    if default_curve_count >= 2:
        ux_warnings.append(
            f"reading_ux: identical synthetic [0.08..0.9] curve reused across {default_curve_count} simulations"
        )

    return ux_warnings


def _check_images(html: str) -> tuple[bool, str]:
    errors: list[str] = []
    count = 0
    magic_checks = {
        "png": lambda d: d.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpeg": lambda d: d.startswith(b"\xff\xd8"),
        "jpg": lambda d: d.startswith(b"\xff\xd8"),
        "webp": lambda d: len(d) >= 12 and d[:4] == b"RIFF" and d[8:12] == b"WEBP",
        "gif": lambda d: d.startswith((b"GIF87a", b"GIF89a")),
    }
    for idx, match in enumerate(_IMG_DATA_RE.finditer(html)):
        count += 1
        if count > 256:
            errors.append("image_integrity: too many embedded images")
            break
        mime = match.group(1).lower()
        b64 = re.sub(r"\s+", "", match.group(2) or "")
        try:
            data = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            errors.append(f"image_integrity: image {idx} has invalid base64 data")
            continue
        if not data:
            errors.append(f"image_integrity: image {idx} is empty")
            continue
        check = magic_checks.get(mime)
        if check is None:
            errors.append(f"image_integrity: image {idx} has unsupported mime type image/{mime}")
            continue
        if not check(data):
            errors.append(f"image_integrity: image {idx} bytes do not match declared image/{mime}")
    if errors:
        return False, "; ".join(errors[:5])
    return True, f"{count} embedded image(s) decoded"


def _check_js_syntax(scripts: list[dict[str, str]]) -> tuple[bool, bool, list[str], list[str]]:
    """Return (ok, node_available, errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    node = shutil.which("node")
    if not node:
        warnings.append("node unavailable; skipped JS syntax checks")
        # still validate JSON script blocks
        for idx, script in enumerate(scripts):
            if script.get("type") == "application/json":
                try:
                    json.loads(script.get("content") or "")
                except ValueError:
                    errors.append(f"js_syntax: JSON block {idx} is invalid JSON")
        return len(errors) == 0, False, errors, warnings
    json_blocks = 0
    js_blocks: list[tuple[int, str]] = []
    for idx, script in enumerate(scripts):
        stype = script.get("type") or ""
        if stype == "application/json":
            json_blocks += 1
            try:
                json.loads(script.get("content") or "")
            except ValueError:
                errors.append(f"js_syntax: JSON block {idx} is invalid JSON")
            continue
        if stype and stype not in ("text/javascript", "application/javascript", "module", "text/ecmascript", "application/ecmascript"):
            continue
        if script.get("src"):
            continue
        js_blocks.append((idx, script.get("content") or ""))
    if not js_blocks:
        return len(errors) == 0, True, errors, warnings
    tmp_dir = tempfile.mkdtemp(prefix="papers-qa-")
    try:
        for pos, (idx, content) in enumerate(js_blocks):
            tmp_path = Path(tmp_dir) / f"script-{pos}.js"
            try:
                tmp_path.write_text(content, encoding="utf-8")
                proc = subprocess.run(
                    [node, "--check", str(tmp_path)],
                    capture_output=True,
                    text=True,
                    timeout=8.0,
                )
            except subprocess.TimeoutExpired:
                errors.append(f"js_syntax: node --check timed out on inline script {idx}")
                continue
            except OSError as exc:
                warnings.append(f"node --check could not run: {type(exc).__name__}")
                return len(errors) == 0, False, errors, warnings
            if proc.returncode != 0:
                stderr = (proc.stderr or proc.stdout or "syntax error").strip().splitlines()
                snippet = " | ".join(line.strip() for line in stderr[-3:])[:300]
                errors.append(f"js_syntax: inline script {idx} failed node --check: {snippet}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return len(errors) == 0, True, errors, warnings


def run_fast_qa(
    html: str,
    ir: dict[str, Any],
    *,
    blueprint: dict[str, Any] | None = None,
    max_bytes: int = ARTIFACT_SIZE_MAX_BYTES,
) -> dict[str, Any]:
    """Always-on fast QA gate for a single-file explainer artifact."""
    html_text = html if isinstance(html, str) else str(html or "")
    errors: list[str] = []
    warnings: list[str] = []
    checks: dict[str, dict[str, Any]] = {}

    def record(name: str, ok: bool, detail: str) -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}
        if not ok and detail:
            errors.append(f"{name}: {detail}")

    size_bytes = len(html_text.encode("utf-8"))
    scripts = _extract_scripts(html_text)

    # 1. Doctype
    is_doctype = html_text.lstrip().lower().startswith("<!doctype html>")
    record("doctype", is_doctype, "valid HTML5 doctype" if is_doctype else "missing <!doctype html>")

    # 2. CSP meta
    csp_ok, csp_detail = _check_csp(html_text)
    record("csp", csp_ok, csp_detail)

    # 3. External URLs / network APIs
    external_errors = _check_external_urls(html_text, scripts)
    record(
        "external_urls",
        not external_errors,
        "no external URLs or network APIs found" if not external_errors else "; ".join(external_errors[:5]),
    )

    # 4. JS syntax + JSON blocks
    js_ok, node_available, js_errors, js_warnings = _check_js_syntax(scripts)
    warnings.extend(js_warnings)
    record(
        "js_syntax",
        js_ok,
        ("inline scripts pass node --check" if node_available and js_ok else ("inline JSON blocks valid" if js_ok else "; ".join(js_errors[:3]))),
    )

    # 5. KaTeX presence + delimiter balance
    visible = _visible_text(html_text)
    katex_present, delimiters_ok, delim_detail, _ = _check_katex(html_text, visible)
    record("katex", katex_present, "KaTeX bundled" if katex_present else "KaTeX markers missing")
    record(
        "katex_delimiters",
        delimiters_ok,
        delim_detail if delimiters_ok else f"{delim_detail}; visible text has unmatched math delimiters",
    )

    # 6. Embedded images
    images_ok, images_detail = _check_images(html_text)
    record("image_integrity", images_ok, images_detail)

    # 7. Numeric grounding vs IR (including figure analysis/hotspots + blueprint when supplied)
    grounding_ir = ir if isinstance(ir, dict) else {}
    try:
        from app.modules.papers.compiler import _grounding_ir

        grounding_ir = _grounding_ir(grounding_ir)
    except Exception:  # noqa: BLE001 - QA should not crash on malformed IR
        pass
    visible_numbers = ungrounded_numbers(visible, grounding_ir)
    blueprint_numbers: list[str] = []
    if blueprint is not None:
        try:
            from app.modules.papers.compiler import blueprint_text

            blueprint_numbers = ungrounded_numbers(blueprint_text(blueprint), grounding_ir)
        except Exception:  # noqa: BLE001 - QA should not crash on malformed blueprint
            blueprint_numbers = []
    combined_ungrounded = sorted(set(visible_numbers) | set(blueprint_numbers))
    record(
        "numeric_grounding",
        not combined_ungrounded,
        "all visible numbers grounded in the IR" if not combined_ungrounded else f"ungrounded numbers: {', '.join(combined_ungrounded[:10])}",
    )

    # 8. Size cap
    if size_bytes > int(max_bytes):
        record("size", False, f"artifact size {size_bytes} bytes exceeds cap {int(max_bytes)}")
    else:
        record("size", True, f"artifact size {size_bytes} bytes within cap {int(max_bytes)}")
    if size_bytes > ARTIFACT_SIZE_WARN_BYTES and size_bytes <= int(max_bytes):
        warnings.append(
            f"artifact size {size_bytes} bytes exceeds warning threshold {ARTIFACT_SIZE_WARN_BYTES}"
        )

    # 9. postMessage bridge protocol
    has_protocol = BRIDGE_PROTOCOL in html_text
    has_post = "postMessage" in html_text
    record(
        "postmessage_bridge",
        has_protocol and has_post,
        f"{BRIDGE_PROTOCOL} bridge present" if (has_protocol and has_post) else "papers.v1 postMessage bridge missing",
    )

    # 10. Sandbox hygiene: never emit allow-same-origin in the artifact
    same_origin = "allow-same-origin" in html_text.lower()
    record(
        "sandbox_safety",
        not same_origin,
        "no allow-same-origin token" if not same_origin else "allow-same-origin token present in artifact",
    )

    if len(scripts) == 0:
        warnings.append("artifact contains no inline script blocks")

    # 11. Reading-UX warning checks (never hard-fail security gates)
    ux_warnings = _check_reading_ux(html_text, blueprint)
    warnings.extend(ux_warnings)
    checks["reading_ux"] = {
        "ok": True,
        "detail": "no reading-UX warnings" if not ux_warnings else f"{len(ux_warnings)} reading-UX warning(s)",
    }

    return {
        "ok": len(errors) == 0,
        "checks": checks,
        "errors": errors,
        "warnings": list(dict.fromkeys(warnings)),
        "ux_warnings": ux_warnings,
        "ungrounded_numbers": combined_ungrounded,
        "size_bytes": size_bytes,
        "node_available": node_available,
        "generated_at": utc_now(),
    }


# ────────────────────────────────────────────────────────────────────────────
# Optional RAM-gated Playwright QA
# ────────────────────────────────────────────────────────────────────────────


def _available_memory_mb() -> float | None:
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", text, re.M)
    if not match:
        return None
    try:
        return int(match.group(1)) / 1024.0
    except ValueError:
        return None


def _load_sync_playwright() -> Any | None:
    try:
        from playwright.sync_api import sync_playwright

        return sync_playwright
    except Exception:  # noqa: BLE001 - optional dependency
        return None


def run_playwright_qa(
    html_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    min_free_mb: int = 512,
) -> dict[str, Any]:
    """Opt-in headless Chromium smoke gate; RAM-gated and never hangs."""
    available = _available_memory_mb()
    if available is None:
        return {"ran": False, "skipped_reason": "memory availability unavailable"}
    if available < float(min_free_mb):
        return {
            "ran": False,
            "skipped_reason": f"low available memory ({int(available)} MiB < {int(min_free_mb)} MiB)",
        }
    path = Path(html_path)
    if not path.exists():
        return {"ran": False, "skipped_reason": "html file not found"}
    sync_playwright = _load_sync_playwright()
    if sync_playwright is None:
        return {"ran": False, "skipped_reason": "playwright not importable"}
    console_errors: list[str] = []
    page_errors: list[str] = []
    smoke_errors: list[str] = []
    screenshots: list[str] = []
    katex_errors = 0
    overflow_desktop = False
    overflow_mobile = False
    try:
        with sync_playwright() as p:
            browser = None
            try:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--disable-dev-shm-usage"],
                    timeout=20000,
                )
                context = browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    device_scale_factor=1,
                )
                page = context.new_page()
                page.set_default_timeout(6000)
                page.on(
                    "console",
                    lambda msg: console_errors.append(str(msg.text))
                    if getattr(msg, "type", "") == "error"
                    else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.goto(path.resolve().as_uri(), wait_until="load", timeout=15000)
                page.wait_for_timeout(150)
                try:
                    katex_errors = int(page.locator(".katex-error").count())
                except Exception:  # noqa: BLE001
                    katex_errors = 0
                overflow_desktop = bool(
                    page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth + 1"
                    )
                )
                # Basic click / keyboard smoke test.
                try:
                    tiers = page.locator(".tier-tab")
                    if tiers.count() > 1:
                        tiers.nth(1).click(timeout=2500)
                        page.wait_for_timeout(60)
                    hotspots = page.locator(".hotspot")
                    if hotspots.count() > 0:
                        hotspots.first.click(timeout=2500)
                        page.wait_for_timeout(60)
                    quiz_btn = page.locator("[data-quiz-check]")
                    if quiz_btn.count() > 0:
                        # selectable state may keep it disabled; just verify presence
                        pass
                    page.locator(".tier-tab").first.click(timeout=2500)
                except Exception as exc:  # noqa: BLE001
                    smoke_errors.append(f"smoke interaction failed: {type(exc).__name__}")
                if output_dir is not None:
                    out = Path(output_dir)
                    out.mkdir(parents=True, exist_ok=True)
                    shot = out / "desktop-1280x800.png"
                    page.screenshot(path=str(shot), full_page=False, timeout=10000)
                    screenshots.append(str(shot))
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(120)
                overflow_mobile = bool(
                    page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth + 1"
                    )
                )
                if output_dir is not None:
                    out = Path(output_dir)
                    shot = out / "mobile-390x844.png"
                    page.screenshot(path=str(shot), full_page=False, timeout=10000)
                    screenshots.append(str(shot))
                context.close()
            finally:
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:  # noqa: BLE001
                        pass
    except Exception as exc:  # noqa: BLE001 - infrastructure failures degrade cleanly
        return {
            "ran": False,
            "skipped_reason": f"playwright qa unavailable or failed: {type(exc).__name__}: {str(exc)[:160]}",
        }
    errors: list[str] = []
    if console_errors:
        errors.append(f"console errors: {len(console_errors)}")
    if page_errors:
        errors.append(f"page errors: {len(page_errors)}")
    if katex_errors:
        errors.append(f".katex-error elements: {katex_errors}")
    if overflow_desktop:
        errors.append("horizontal overflow at 1280x800")
    if overflow_mobile:
        errors.append("horizontal overflow at 390x844")
    errors.extend(smoke_errors)
    return {
        "ran": True,
        "skipped_reason": None,
        "ok": len(errors) == 0,
        "errors": errors,
        "console_errors": console_errors[:10],
        "page_errors": page_errors[:10],
        "katex_errors": katex_errors,
        "overflow_desktop": overflow_desktop,
        "overflow_mobile": overflow_mobile,
        "smoke_errors": smoke_errors,
        "screenshots": screenshots,
    }


__all__ = ["run_fast_qa", "run_playwright_qa"]
