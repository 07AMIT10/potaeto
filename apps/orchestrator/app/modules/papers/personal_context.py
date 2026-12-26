"""Read-only personal context adapter for calibration anchors and analogies.

Collects user context from four governed sources without ever mutating any
database:

1. global ``memories`` + ``conversation_summaries`` (potaeto.db),
2. previously read papers, ``concept_mastery`` and personal-layer nodes
   (``papers.db``),
3. library ``notes`` (potaeto.db),
4. Self Journal ``summary_json`` only when explicitly opted in — strictly
   tagged ``source="journal"`` and ``visibility="private_user"``.

Every snippet returned is tagged ``private_user``; the adapter never writes
raw paper content or journal summaries into public layers.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from app.db.connection import connect_readonly_db

# Curated domain keyword map (~15-16 broad domains).
DOMAIN_SPECS: list[tuple[str, str, list[str]]] = [
    (
        "control_theory",
        "Control theory",
        [
            "control", "controller", "feedback", "pid", "lyapunov", "kalman",
            "state-space", "transfer function", "stability", "damping",
            "frequency response", "servo", "oscillator", "setpoint",
        ],
    ),
    (
        "distributed_systems",
        "Distributed systems",
        [
            "distributed", "consensus", "raft", "paxos", "sharding", "shard",
            "replication", "eventual consistency", "gossip", "byzantine",
            "network partition", "leader election", "cap theorem", "message passing",
            "microservice",
        ],
    ),
    (
        "machine_learning",
        "Machine learning",
        [
            "machine learning", "neural", "deep learning", "transformer",
            "attention", "gradient", "llm", "language model", "embedding",
            "backprop", "fine-tuning", "reinforcement", "classifier",
            "regression", "diffusion model", "training", "dataset",
        ],
    ),
    (
        "optimization",
        "Optimization",
        [
            "optimization", "optimize", "convex", "gradient descent", "lagrangian",
            "constraint", "linear programming", "primal", "dual", "minimax",
            "saddle", "variational", "stochastic gradient",
        ],
    ),
    (
        "information_theory",
        "Information theory",
        [
            "entropy", "kl divergence", "mutual information", "information theory",
            "cross-entropy", "channel capacity", "rate distortion", "divergence",
            "likelihood", "elbo", "coding theory",
        ],
    ),
    (
        "signal_processing",
        "Signal processing",
        [
            "signal", "fourier", "filter", "frequency", "wavelet", "convolution",
            "snr", "sampling", "spectrum", "smoothing", "transform",
        ],
    ),
    (
        "physics",
        "Physics",
        [
            "quantum", "particle", "relativity", "mechanics", "electromagnetism",
            "momentum", "energy", "force", "wave", "field theory", "cosmology",
            "optics", "photon",
        ],
    ),
    (
        "thermodynamics",
        "Thermodynamics & statistical mechanics",
        [
            "thermodynamic", "thermodynamics", "temperature", "heat", "enthalpy",
            "free energy", "phase transition", "equilibrium", "statistical mechanics",
            "isothermal", "adiabatic", "diffusion",
        ],
    ),
    (
        "biology",
        "Biology",
        [
            "cell", "protein", "gene", "dna", "rna", "evolution", "organism",
            "enzyme", "microbiome", "photosynthesis", "ecology", "molecular",
            "genetic", "metabolism", "cell biology",
        ],
    ),
    (
        "neuroscience",
        "Neuroscience",
        [
            "brain", "neuron", "neural coding", "synaptic", "cortex", "dopamine",
            "cognition", "hippocampal", "spike", "receptive field", "fmri", "eeg",
            "neuroscience",
        ],
    ),
    (
        "economics",
        "Economics & finance",
        [
            "market", "inflation", "gdp", "monetary", "fiscal", "trade", "auction",
            "game theory", "incentive", "utility", "econometric", "supply", "demand",
            "finance", "portfolio",
        ],
    ),
    (
        "chemistry",
        "Chemistry",
        [
            "molecule", "chemical", "bond", "reaction", "catalyst", "synthesis",
            "polymer", "crystal", "acid", "base", "orbital", "spectroscopy",
        ],
    ),
    (
        "mathematics",
        "Mathematics & statistics",
        [
            "theorem", "proof", "topology", "algebra", "geometry", "calculus",
            "combinatorics", "graph theory", "manifold", "matrix", "eigenvalue",
            "probability", "statistics", "stochastic", "differential equation",
        ],
    ),
    (
        "software_engineering",
        "Software engineering",
        [
            "software", "architecture", "api", "compiler", "programming", "testing",
            "refactor", "database", "sql", "devops", "repository", "framework",
            "deployment", "algorithm", "data structure",
        ],
    ),
    (
        "psychology",
        "Psychology",
        [
            "psychology", "behavior", "cognitive bias", "emotion", "motivation",
            "perception", "personality", "therapy", "decision-making", "habit",
        ],
    ),
    (
        "medicine",
        "Medicine",
        [
            "clinical", "patient", "disease", "treatment", "drug", "diagnosis",
            "trial", "symptom", "cancer", "infection", "immune", "vaccine",
            "epidemiology", "mortality",
        ],
    ),
]

_DOMAIN_LABELS = {domain: label for domain, label, _ in DOMAIN_SPECS}

_DOMAIN_ALIASES: dict[str, str] = {
    "math": "mathematics",
    "maths": "mathematics",
    "stat": "mathematics",
    "stats": "mathematics",
    "statistics": "mathematics",
    "probability": "mathematics",
    "mathematics_statistics": "mathematics",
    "mathematics_and_statistics": "mathematics",
    "ml": "machine_learning",
    "ai": "machine_learning",
    "deep_learning": "machine_learning",
    "nlp": "machine_learning",
    "natural_language_processing": "machine_learning",
    "cv": "machine_learning",
    "computer_vision": "machine_learning",
    "distributed": "distributed_systems",
    "control": "control_theory",
    "econ": "economics",
    "finance": "economics",
    "economics_finance": "economics",
    "info_theory": "information_theory",
    "stat_mech": "thermodynamics",
    "statistical_mechanics": "thermodynamics",
    "swe": "software_engineering",
    "bio": "biology",
    "neuro": "neuroscience",
    "chem": "chemistry",
    "psych": "psychology",
    "med": "medicine",
}

_AMBIGUOUS_SINGLE_KEYWORDS = frozenset(
    {
        "acid",
        "algebra",
        "algorithm",
        "api",
        "architecture",
        "attention",
        "base",
        "behavior",
        "bond",
        "cell",
        "classifier",
        "constraint",
        "control",
        "controller",
        "crystal",
        "database",
        "dataset",
        "demand",
        "deployment",
        "disease",
        "divergence",
        "drug",
        "dual",
        "emotion",
        "energy",
        "equilibrium",
        "feedback",
        "filter",
        "finance",
        "force",
        "framework",
        "frequency",
        "gene",
        "geometry",
        "gradient",
        "habit",
        "heat",
        "incentive",
        "infection",
        "likelihood",
        "market",
        "matrix",
        "momentum",
        "motivation",
        "neural",
        "optics",
        "optimize",
        "patient",
        "perception",
        "primal",
        "proof",
        "protein",
        "reaction",
        "regression",
        "reinforcement",
        "saddle",
        "sampling",
        "signal",
        "smoothing",
        "spectrum",
        "spike",
        "stability",
        "supply",
        "symptom",
        "temperature",
        "testing",
        "theorem",
        "trade",
        "training",
        "transform",
        "transformer",
        "treatment",
        "trial",
        "utility",
        "wave",
    }
)


def canonicalize_domain(domain: str) -> str:
    """Normalize a domain slug and fold known aliases (e.g. statistics -> mathematics)."""
    slug = re.sub(r"[^a-z0-9]+", "_", str(domain or "").strip().lower()).strip("_")
    if not slug:
        return ""
    return _DOMAIN_ALIASES.get(slug, slug)


_DOMAIN_PATTERNS: list[tuple[str, str, list[tuple[str, bool, re.Pattern[str]]]]] = [
    (
        domain,
        label,
        [
            (
                keyword.lower(),
                (" " in keyword or keyword.lower() in {"state-space", "cross-entropy", "fine-tuning", "decision-making"}),
                re.compile(
                    r"(?<![a-z0-9])" + re.escape(keyword.lower()) + r"(?![a-z0-9])",
                    re.IGNORECASE,
                ),
            )
            for keyword in keywords
        ],
    )
    for domain, label, keywords in DOMAIN_SPECS
]

_STOPWORDS = frozenset(
    """
    a about above after again against all also am an and any are aren't as at be
    because been before being below between both but by can can't cannot could
    couldn't did didn't do does doesn't doing don't down during each few for from
    further had hadn't has hasn't have haven't having he he'd he'll he's her here
    here's hers herself him himself his how how's i i'd i'll i'm i've if in into
    is isn't it it's its itself let's me more most mustn't my myself no nor not of
    off on once only or other ought our ours ourselves out over own same shan't she
    she'd she'll she's should shouldn't so some such than that that's the their
    theirs them themselves then there there's these they they'd they'll they're
    they've this those through to too under until up very was wasn't we we'd we'll
    we're we've were weren't what what's when when's where where's which while who
    who's whom why why's with won't would wouldn't you you'd you'll you're you've
    your yours yourself yourselves will just like get got make made use used using
    new one two three first second into upon within without via per etc
    """.split()
)

_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")


def _safe_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?",
            (table,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _safe_fetch(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]
) -> list[sqlite3.Row]:
    try:
        return list(conn.execute(sql, params).fetchall())
    except sqlite3.Error:
        return []


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    try:
        if isinstance(row, sqlite3.Row):
            if key in row.keys():
                return row[key]
            return default
        if isinstance(row, dict):
            return row.get(key, default)
        return row[key]
    except (TypeError, KeyError, IndexError):
        return default


def _readonly_handle(app_db: Any) -> tuple[sqlite3.Connection | None, bool]:
    if app_db is None:
        return None, False
    if isinstance(app_db, (str, Path)):
        path = Path(app_db).expanduser()
        if not path.exists():
            return None, False
        try:
            return connect_readonly_db(path), True
        except Exception:  # noqa: BLE001
            return None, False
    if isinstance(app_db, sqlite3.Connection):
        file_path = ""
        try:
            for row in app_db.execute("PRAGMA database_list").fetchall():
                if str(row[1]) == "main":
                    file_path = str(row[2] or "")
                    break
        except Exception:  # noqa: BLE001
            file_path = ""
        if file_path:
            try:
                path = Path(file_path)
                if path.exists():
                    return connect_readonly_db(path), True
            except Exception:  # noqa: BLE001
                pass
        return app_db, False
    return None, False


def _parse_json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(v) for v in parsed if str(v).strip()]
        except (TypeError, ValueError):
            pass
    return []


def _flatten_journal_summary(raw: Any) -> str:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ""
        try:
            raw = json.loads(text)
        except ValueError:
            return text
    if not isinstance(raw, dict):
        return str(raw or "").strip()
    parts: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in parts:
                parts.append(text)
        elif isinstance(value, list):
            for item in value:
                add(item)
        elif isinstance(value, dict):
            for item in value.values():
                add(item)

    preferred = (
        "summary",
        "facts",
        "open_loops",
        "themes",
        "key_points",
        "insights",
        "questions",
        "verbatim_quote",
        "mood_language",
    )
    for key in preferred:
        if key in raw:
            add(raw[key])
    for key, value in raw.items():
        if key in preferred or key == "crisis_flag":
            continue
        add(value)
    return " · ".join(p for p in parts if p)


def _truncate(text: str, limit: int = 320) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _add_snippet(
    snippets: list[dict[str, Any]],
    *,
    text: str,
    source: str,
    visibility: str,
    weight: float = 1.0,
) -> bool:
    cleaned = _truncate(text)
    if not cleaned:
        return False
    snippet = {
        "text": cleaned,
        "source": source,
        "visibility": visibility,
        "weight": weight,
    }
    snippets.append(snippet)
    return True


def collect_personal_context(
    app_db: Any,
    graph: Any,
    user_id: str,
    *,
    include_journal: bool = False,
    settings: Any = None,
    limit: int = 40,
    exclude_paper_id: str | None = None,
) -> dict[str, Any]:
    """Gather user context from the four sources (strictly read-only)."""
    try:
        lim = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        lim = 40
    snippets: list[dict[str, Any]] = []
    sources_used: list[str] = []
    domain_scores: dict[str, dict[str, float]] = {}
    note_tags: list[str] = []

    def mark_source(source: str) -> None:
        if source not in sources_used:
            sources_used.append(source)

    conn, should_close = _readonly_handle(app_db)
    try:
        if conn is not None:
            # (a) memories
            if _safe_table_exists(conn, "memories"):
                rows = _safe_fetch(
                    conn,
                    "SELECT content, kind, created_at, updated_at FROM memories "
                    "WHERE user_id = ? AND deleted = 0 "
                    "ORDER BY COALESCE(updated_at, created_at) DESC LIMIT ?",
                    (user_id, lim),
                )
                for row in rows:
                    content = str(_row_get(row, "content") or "").strip()
                    if _add_snippet(
                        snippets,
                        text=content,
                        source="memories",
                        visibility="private_user",
                        weight=1.0,
                    ):
                        mark_source("memories")
            # (a) conversation summaries (scoped through conversations.user_id)
            if _safe_table_exists(conn, "conversations") and _safe_table_exists(
                conn, "conversation_summaries"
            ):
                cols = []
                try:
                    cols = [
                        str(r[1])
                        for r in conn.execute("PRAGMA table_info(conversations)").fetchall()
                    ]
                except sqlite3.Error:
                    cols = []
                if "user_id" in cols:
                    rows = _safe_fetch(
                        conn,
                        "SELECT s.summary, c.title FROM conversation_summaries s "
                        "JOIN conversations c ON c.id = s.conversation_id "
                        "WHERE c.user_id = ? AND c.deleted = 0 AND LENGTH(TRIM(s.summary)) > 0 "
                        "ORDER BY s.updated_at DESC LIMIT ?",
                        (user_id, lim),
                    )
                    for row in rows:
                        title = str(_row_get(row, "title") or "").strip()
                        summary = str(_row_get(row, "summary") or "").strip()
                        text = f"{title}: {summary}" if title and title not in summary else summary
                        if _add_snippet(
                            snippets,
                            text=text,
                            source="conversation_summaries",
                            visibility="private_user",
                            weight=0.6,
                        ):
                            mark_source("conversation_summaries")
            # (c) library notes
            if _safe_table_exists(conn, "notes"):
                rows = _safe_fetch(
                    conn,
                    "SELECT title, quote, body, tags_json, source, captured_at FROM notes "
                    "WHERE user_id = ? AND deleted_at IS NULL "
                    "ORDER BY captured_at DESC LIMIT ?",
                    (user_id, lim),
                )
                for row in rows:
                    title = str(_row_get(row, "title") or "").strip()
                    quote = str(_row_get(row, "quote") or "").strip()
                    body = str(_row_get(row, "body") or "").strip()
                    tags = _parse_json_list(_row_get(row, "tags_json"))
                    for tag in tags:
                        tag_clean = tag.strip()
                        if tag_clean and tag_clean not in note_tags:
                            note_tags.append(tag_clean)
                    parts = [p for p in (title, quote, body) if p]
                    if tags:
                        parts.append("tags: " + ", ".join(tags))
                    if _add_snippet(
                        snippets,
                        text=" — ".join(parts),
                        source="notes",
                        visibility="private_user",
                        weight=1.2,
                    ):
                        mark_source("notes")
            # (d) Self Journal summaries — strictly opt-in and private_user
            if include_journal and _safe_table_exists(conn, "journal_entries"):
                rows = _safe_fetch(
                    conn,
                    "SELECT summary_json, captured_at FROM journal_entries "
                    "WHERE user_id = ? AND state = 'server_verified' "
                    "AND summary_status = 'done' AND deleted_at IS NULL "
                    "ORDER BY captured_at DESC LIMIT ?",
                    (user_id, lim),
                )
                for row in rows:
                    text = _flatten_journal_summary(_row_get(row, "summary_json"))
                    if _add_snippet(
                        snippets,
                        text=text,
                        source="journal",
                        visibility="private_user",
                        weight=1.0,
                    ):
                        mark_source("journal")
    finally:
        if should_close and conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    # (b) papers.db: prior papers, mastery, personal-layer nodes.
    familiar_concepts: list[str] = []
    papers_rows: list[dict[str, Any]] = []
    personal_rows: list[dict[str, Any]] = []
    mastery_rows: list[dict[str, Any]] = []
    if graph is not None:
        try:
            papers_rows = graph.list_nodes(
                user_id=user_id, node_type="paper", limit=lim, order_by="DESC"
            )
        except TypeError:
            try:
                papers_rows = graph.list_nodes(
                    user_id=user_id, node_type="paper", limit=lim
                )
            except Exception:  # noqa: BLE001
                papers_rows = []
        except Exception:  # noqa: BLE001
            papers_rows = []
        try:
            personal_rows = graph.list_nodes(
                user_id=user_id, layer="personal", limit=lim, order_by="DESC"
            )
        except TypeError:
            try:
                personal_rows = graph.list_nodes(
                    user_id=user_id, layer="personal", limit=lim
                )
            except Exception:  # noqa: BLE001
                personal_rows = []
        except Exception:  # noqa: BLE001
            personal_rows = []
        if exclude_paper_id:
            papers_rows = [
                n for n in papers_rows
                if str(n.get("paper_id") or n.get("node_id") or "") not in (
                    exclude_paper_id,
                    f"paper:{exclude_paper_id}",
                )
            ]
            personal_rows = [
                n for n in personal_rows
                if str(n.get("paper_id") or "") != exclude_paper_id
            ]
        try:
            mastery_rows = graph.list_mastery(user_id) or []
        except Exception:  # noqa: BLE001
            mastery_rows = []
        for node in papers_rows:
            payload = node.get("json_payload") or {}
            structural = payload.get("structural") if isinstance(payload, dict) else {}
            domain_tags = []
            if isinstance(payload, dict):
                domain_tags = payload.get("domain_tags") or []
            title = str(node.get("title") or "").strip()
            content = str(node.get("content") or "")
            text = title
            if content and content != title:
                text = f"{title}: {content}" if title else content
            if domain_tags:
                text = f"{text} [{', '.join(str(t) for t in domain_tags)}]"
            if _add_snippet(
                snippets,
                text=text,
                source="papers",
                visibility="private_user",
                weight=0.8,
            ):
                mark_source("papers")
        for node in personal_rows:
            title = str(node.get("title") or "").strip()
            content = str(node.get("content") or "").strip()
            text = f"{title}: {content}" if title and title not in content else (content or title)
            if _add_snippet(
                snippets,
                text=text,
                source="personal_nodes",
                visibility="private_user",
                weight=0.9,
            ):
                mark_source("personal_nodes")
        stage_rank = {
            "unknown": 0,
            "intuition": 1,
            "working": 2,
            "can_derive": 3,
            "can_apply": 4,
            "critique": 5,
        }
        sorted_mastery = sorted(
            mastery_rows,
            key=lambda r: (
                -stage_rank.get(str(r.get("stage") or "unknown"), 0),
                -float(r.get("fsrs_stability") or 0.0),
                str(r.get("concept_id") or ""),
            ),
        )
        for rec in sorted_mastery:
            cid = str(rec.get("concept_id") or "")
            if not cid:
                continue
            name = cid.split(":", 1)[-1].replace("-", " ").strip()
            node = None
            try:
                node = graph.get_node(cid)
            except Exception:  # noqa: BLE001
                node = None
            if (
                exclude_paper_id
                and node
                and str(node.get("paper_id") or "") == exclude_paper_id
            ):
                # Mastery earned while working on THIS paper is not an anchor
                # domain the user already knows cold in another field.
                continue
            if node and node.get("title"):
                name = str(node["title"])
            if name and name not in familiar_concepts:
                familiar_concepts.append(name)
            if _add_snippet(
                snippets,
                text=f"{name} ({rec.get('stage') or 'unknown'})",
                source="concept_mastery",
                visibility="private_user",
                weight=1.3,
            ):
                mark_source("concept_mastery")

    # Domain scoring over snippets: phrases or strong single keywords qualify
    # immediately; ambiguous single-word keywords require 2+ distinct hits.
    for snippet in snippets:
        text = snippet["text"]
        source = snippet["source"]
        weight = float(snippet.get("weight") or 1.0)
        for domain, _label, patterns in _DOMAIN_PATTERNS:
            canon = canonicalize_domain(domain)
            matched_keywords: list[str] = []
            has_phrase = False
            has_strong_single = False
            for keyword, is_phrase, pattern in patterns:
                if pattern.search(text):
                    matched_keywords.append(keyword)
                    if is_phrase:
                        has_phrase = True
                    elif keyword not in _AMBIGUOUS_SINGLE_KEYWORDS:
                        has_strong_single = True
            hits = len(matched_keywords)
            if hits <= 0:
                continue
            if not (has_phrase or has_strong_single or hits >= 2):
                continue
            bucket = domain_scores.setdefault(canon, {})
            bucket[source] = bucket.get(source, 0.0) + weight * min(hits, 4)

    anchor_domains: list[dict[str, Any]] = []
    if domain_scores:
        max_score = max(sum(v.values()) for v in domain_scores.values())
        for domain, bucket in domain_scores.items():
            total = sum(bucket.values())
            if total <= 0:
                continue
            dominant_source = max(bucket.items(), key=lambda kv: kv[1])[0]
            anchor_domains.append(
                {
                    "domain": domain,
                    "label": _DOMAIN_LABELS.get(domain, domain.replace("_", " ").title()),
                    "weight": round(total / max_score, 3) if max_score else 0.0,
                    "source": dominant_source,
                }
            )
        anchor_domains.sort(key=lambda d: (-d["weight"], d["domain"]))

    # Fallback frequent-token domains when curated hits are sparse.
    token_counts: dict[str, int] = {}
    token_source: dict[str, str] = {}
    for snippet in snippets:
        seen: set[str] = set()
        for token in _TOKEN_RE.findall(snippet["text"].lower()):
            if token in _STOPWORDS or len(token) < 4 or token.isdigit():
                continue
            if token in seen:
                continue
            seen.add(token)
            token_counts[token] = token_counts.get(token, 0) + 1
            token_source.setdefault(token, snippet["source"])
    if not anchor_domains and token_counts:
        existing_domains = {d["domain"] for d in anchor_domains}
        top_tokens = sorted(token_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        max_count = top_tokens[0][1] if top_tokens else 1
        for token, count in top_tokens:
            if len(anchor_domains) >= 5:
                break
            if token in existing_domains:
                continue
            anchor_domains.append(
                {
                    "domain": token,
                    "label": token.replace("_", " ").title(),
                    "weight": round(max(0.05, 0.5 * count / max_count), 3),
                    "source": token_source.get(token, "fallback"),
                }
            )
            existing_domains.add(token)
        anchor_domains.sort(key=lambda d: (-d["weight"], d["domain"]))

    interests: list[str] = list(note_tags)
    for token, _count in sorted(token_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]:
        label = token.replace("_", " ").title()
        if label not in interests and token not in {d["domain"] for d in anchor_domains}:
            interests.append(label)
    interests = interests[:12]

    # Cap lesson snippets while guaranteeing opt-in journal snippets survive.
    journal_snippets = [s for s in snippets if s["source"] == "journal"]
    other_snippets = [s for s in snippets if s["source"] != "journal"]
    if include_journal:
        budget = max(lim, len(journal_snippets))
        kept_other = other_snippets[: max(0, budget - len(journal_snippets))]
        allowed = {id(s) for s in journal_snippets + kept_other}
        selected = [s for s in snippets if id(s) in allowed][
            : max(lim, len(journal_snippets))
        ]
    else:
        selected = other_snippets[:lim]
    lesson_snippets = [
        {"text": s["text"], "source": s["source"], "visibility": s["visibility"]}
        for s in selected
    ]
    # Ensure journal snippets are explicitly tagged and private_user.
    for entry in lesson_snippets:
        entry["visibility"] = "private_user"
        if entry["source"] == "journal":
            entry["visibility"] = "private_user"

    return {
        "anchor_domains": anchor_domains,
        "familiar_concepts": familiar_concepts[:lim],
        "interests": interests,
        "lesson_snippets": lesson_snippets,
        "sources_used": sources_used,
        "journal_included": bool(include_journal),
        "private_user_only": True,
    }


__all__ = ["DOMAIN_SPECS", "canonicalize_domain", "collect_personal_context"]
