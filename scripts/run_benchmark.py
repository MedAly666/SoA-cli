#!/usr/bin/env python3
"""Evaluate a SurGen run against the surveyed systems.

The live pipeline produces exactly two things this script needs:

* ``output/survey.md`` — the single final deliverable (canonical ``[@P001]``
  citations, Markdown, no LaTeX).
* ``logs/run_summary.json`` — timings, errors, LLM statistics and the run id.

Paper metadata, the per-theme citation map, verifier results, rubric scores and
LLM call totals are read from PostgreSQL (``SURGEN_DB_DSN``). When the database
is unavailable the deterministic text metrics still run, but citation
precision/recall, ROUGE-L reference text and hallucination rate are reported as
unavailable instead of being guessed.

Usage:
    python scripts/run_benchmark.py                 # run the pipeline, then score
    python scripts/run_benchmark.py --skip-run      # score the existing output
    python scripts/run_benchmark.py --run-id UUID   # score a specific run
    python scripts/run_benchmark.py --llm-metrics   # also run the LLM judge panels

Reports are written to ``logs/benchmark/``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from rouge_score import rouge_scorer  # type: ignore[import-not-found]
except Exception:
    rouge_scorer = None


OUTPUT_DIR = ROOT / "output"
SURVEY_PATH = OUTPUT_DIR / "survey.md"
SUMMARY_PATH = ROOT / "logs" / "run_summary.json"
BENCHMARK_DIR = ROOT / "logs" / "benchmark"
PROMPT_DIR = BENCHMARK_DIR / "prompts"


BASELINES: dict[str, dict[str, Any]] = {
    "ARISE": {
        "tri_judge_score": 92.48,
        "coherence": None,
        "citation_f1": None,
        "time_seconds": 12600,
        "cost_usd": 15.0,
        "sam_normalized": None,
        "rouge_l": None,
        "hsr": None,
        "hallucination_rate": None,
        "agents": 22,
        "paper": "arXiv:2511.17689",
    },
    "SciSage": {
        "tri_judge_score": None,
        "coherence": 80.37,
        "citation_f1": None,
        "time_seconds": None,
        "cost_usd": None,
        "sam_normalized": None,
        "rouge_l": None,
        "hsr": None,
        "hallucination_rate": None,
        "agents": 6,
        "paper": "arXiv:2506.12689",
    },
    "LiRA": {
        "tri_judge_score": None,
        "coherence": None,
        "citation_f1": 0.76,
        "time_seconds": None,
        "cost_usd": None,
        "sam_normalized": None,
        "rouge_l": None,
        "hsr": None,
        "hallucination_rate": None,
        "agents": 4,
        "paper": "arXiv:2510.05138",
    },
    "SurveyG": {
        "tri_judge_score": None,
        "coherence": 80.37,
        "citation_f1": None,
        "time_seconds": 1980,
        "cost_usd": 1.6,
        "sam_normalized": None,
        "rouge_l": None,
        "hsr": None,
        "hallucination_rate": None,
        "agents": 2,
        "paper": "arXiv:2507.07733",
    },
    "AutoSurvey": {
        "tri_judge_score": 82.46,
        "coherence": None,
        "citation_f1": 0.63,
        "time_seconds": 41,
        "cost_usd": 0.075,
        "sam_normalized": None,
        "rouge_l": None,
        "hsr": None,
        "hallucination_rate": None,
        "agents": 1,
        "paper": "arXiv:2406.10252",
    },
    "SurveyForge": {
        "tri_judge_score": None,
        "coherence": None,
        "citation_f1": None,
        "time_seconds": None,
        "cost_usd": 0.50,
        "sam_normalized": None,
        "rouge_l": None,
        "hsr": None,
        "hallucination_rate": None,
        "agents": 1,
        "paper": "arXiv:2503.04629",
    },
    "SurGen": {},
}

JUDGE_PERSONAS = [
    "You are a strict academic reviewer with expertise in systematic literature review methodology.",
    "You are an expert in AI and computer science research evaluation, focused on technical depth and accuracy.",
    "You are a writing quality specialist focused on academic clarity, argument structure, and citation rigor.",
]

TRI_DIMS = [
    "Scope",
    "Literature",
    "Analysis",
    "Originality",
    "Organization",
    "Presentation",
    "References",
]

DEFAULT_THRESHOLDS: dict[str, float] = {
    "citation_f1": 0.70,
    "hsr": 0.90,
    "hallucination_rate": 0.15,
    "publication_readiness": 3.5,
    "evidence_citation_integrity": 3.5,
    "min_checked_claims": 5.0,
}

_HSR_EMBED_MODEL: Any | None = None
USE_EMBEDDINGS = False
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how",
    "in", "into", "is", "it", "of", "on", "or", "that", "the", "their",
    "this", "to", "via", "what", "when", "where", "which", "who", "why", "with",
}


def warn(msg: str) -> None:
    print(f"[benchmark][warn] {msg}", file=sys.stderr)


def load_json(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        warn(f"Failed to parse JSON: {path} ({exc})")
        return None


def safe_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def safe_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except Exception:
        return None


def read_text(path: Optional[Path]) -> str:
    if path is None or not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception as exc:
        warn(f"Failed reading text {path}: {exc}")
        return ""


# ---------------------------------------------------------------------------
# Database snapshot
# ---------------------------------------------------------------------------


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except Exception:
        pass


def _connect_db():
    """Return a live psycopg connection, or ``None`` when unavailable."""
    _load_dotenv()
    dsn = os.getenv("SURGEN_DB_DSN", "").strip()
    if not dsn:
        warn("SURGEN_DB_DSN is not set; DB-backed metrics will be unavailable")
        return None
    try:
        import psycopg
    except Exception:
        warn("psycopg is not installed; DB-backed metrics will be unavailable")
        return None
    try:
        return psycopg.connect(dsn)
    except Exception as exc:
        warn(f"PostgreSQL connection failed: {exc}")
        return None


def _resolve_run_id(cur, requested: str) -> str:
    if requested:
        if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", requested):
            cur.execute("SELECT run_id::text FROM runs WHERE run_id = %s::uuid", (requested,))
            row = cur.fetchone()
            if row:
                return str(row[0])
        warn(f"run_id {requested!r} not found; falling back to the latest completed run")

    cur.execute(
        """
        SELECT run_id::text
        FROM runs
        WHERE status = 'completed'
        ORDER BY COALESCE(finished_at, started_at) DESC
        LIMIT 1
        """
    )
    row = cur.fetchone()
    if row:
        return str(row[0])

    cur.execute("SELECT run_id::text FROM runs ORDER BY started_at DESC LIMIT 1")
    row = cur.fetchone()
    return str(row[0]) if row else ""


def _authors_to_text(value: Any) -> str:
    if isinstance(value, list):
        names: list[str] = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name") or item.get("full_name") or ""
                if name:
                    names.append(str(name))
            elif str(item).strip():
                names.append(str(item).strip())
        return " and ".join(names)
    if isinstance(value, str):
        return value.strip()
    return ""


def load_db_snapshot(run_id: str = "") -> dict[str, Any]:
    """Load run metadata, papers, verifier result and LLM totals from PostgreSQL."""
    snapshot: dict[str, Any] = {
        "db_available": False,
        "run_id": "",
        "theme_slug": "",
        "theme_title": "",
        "theme_description": "",
        "contract": {},
        "papers": {},
        "verification": {},
        "rubric": {},
        "llm": {},
        "thresholds": {},
        "run": {},
    }

    conn = _connect_db()
    if conn is None:
        return snapshot

    try:
        with conn:
            with conn.cursor() as cur:
                snapshot["run_id"] = _resolve_run_id(cur, run_id)
                if not snapshot["run_id"]:
                    warn("No run rows found; DB-backed metrics will be unavailable")
                    return snapshot

                cur.execute(
                    """
                    SELECT t.slug, t.title, t.description, t.thematic_contract,
                           r.status, r.started_at, r.finished_at, r.wall_clock_seconds,
                           r.config
                    FROM runs r
                    JOIN themes t ON t.theme_id = r.theme_id
                    WHERE r.run_id = %s::uuid
                    """,
                    (snapshot["run_id"],),
                )
                row = cur.fetchone()
                if not row:
                    return snapshot

                snapshot["theme_slug"] = row[0] or ""
                snapshot["theme_title"] = row[1] or ""
                snapshot["theme_description"] = row[2] or ""
                snapshot["contract"] = row[3] if isinstance(row[3], dict) else {}
                snapshot["run"] = {
                    "status": row[4],
                    "started_at": row[5].isoformat() if row[5] else None,
                    "finished_at": row[6].isoformat() if row[6] else None,
                    "wall_clock_seconds": row[7],
                    "config": row[8] if isinstance(row[8], dict) else {},
                }

                cur.execute(
                    """
                    SELECT tp.canonical_paper_id, p.title, p.year, p.venue, p.authors,
                           cache.output_json
                    FROM theme_papers tp
                    JOIN papers p ON p.paper_pk = tp.paper_pk
                    LEFT JOIN LATERAL (
                        SELECT c.output_json
                        FROM paper_processing_cache c
                        WHERE c.paper_pk = p.paper_pk AND c.stage = 'extractor'
                        ORDER BY c.updated_at DESC
                        LIMIT 1
                    ) cache ON TRUE
                    WHERE tp.theme_id = (SELECT theme_id FROM runs WHERE run_id = %s::uuid)
                      AND tp.is_active
                    ORDER BY tp.canonical_paper_id
                    """,
                    (snapshot["run_id"],),
                )
                for label, title, year, venue, authors, extracted in cur.fetchall():
                    snapshot["papers"][str(label)] = {
                        "title": title or str(label),
                        "year": year,
                        "venue": venue or "",
                        "authors": _authors_to_text(authors),
                        "extracted": extracted if isinstance(extracted, dict) else {},
                    }

                cur.execute(
                    """
                    SELECT attempt, status, total_claims_checked, total_violations,
                           hallucination_rate, repair_triggered
                    FROM verification_runs
                    WHERE run_id = %s::uuid
                    ORDER BY attempt DESC
                    LIMIT 1
                    """,
                    (snapshot["run_id"],),
                )
                row = cur.fetchone()
                if row:
                    snapshot["verification"] = {
                        "attempt": row[0],
                        "status": row[1],
                        "total_claims_checked": row[2],
                        "total_violations": row[3],
                        "hallucination_rate": row[4],
                        "repair_triggered": row[5],
                    }

                cur.execute(
                    """
                    SELECT criterion, score, max_score
                    FROM rubric_scores
                    WHERE run_id = %s::uuid
                    ORDER BY criterion
                    """,
                    (snapshot["run_id"],),
                )
                snapshot["rubric"] = {
                    str(name): {"score": score, "max_score": max_score}
                    for name, score, max_score in cur.fetchall()
                }

                cur.execute(
                    """
                    SELECT COUNT(*),
                           COALESCE(SUM(prompt_chars), 0),
                           COALESCE(SUM(response_chars), 0),
                           COALESCE(SUM(CASE WHEN outcome <> 'success' THEN 1 ELSE 0 END), 0),
                           COALESCE(SUM(latency_ms), 0)
                    FROM llm_calls
                    WHERE run_id = %s::uuid
                    """,
                    (snapshot["run_id"],),
                )
                calls, prompt_chars, response_chars, failures, latency_ms = cur.fetchone()
                snapshot["llm"] = {
                    "calls": int(calls or 0),
                    "prompt_chars": int(prompt_chars or 0),
                    "response_chars": int(response_chars or 0),
                    "failures": int(failures or 0),
                    "latency_ms": int(latency_ms or 0),
                }

                cur.execute(
                    """
                    SELECT metric_name, min_value, max_value
                    FROM benchmark_thresholds
                    WHERE profile = 'default' AND is_active
                    """
                )
                snapshot["thresholds"] = {
                    str(name): {"min": min_v, "max": max_v}
                    for name, min_v, max_v in cur.fetchall()
                }

        snapshot["db_available"] = True
        return snapshot
    except Exception as exc:
        warn(f"DB snapshot failed: {exc}")
        return snapshot
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def strip_markdown_to_text(markdown_text: str) -> str:
    """Flatten Markdown to plain prose for ROUGE-style comparisons."""
    text = re.sub(r"```.*?```", " ", markdown_text, flags=re.DOTALL)
    text = re.sub(r"`[^`]*`", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_~]{1,3}", "", text)
    text = re.sub(r"\[@[^\]]+\]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def extract_citation_keys(markdown_text: str) -> set[str]:
    keys: set[str] = set()

    # Pandoc markdown citations: [@P001; @P002]
    for bracket in re.findall(r"\[([^\]]+)\]", markdown_text):
        for match in re.findall(r"@([A-Za-z0-9_:\-.]+)", bracket):
            keys.add(match)

    # Bare inline citations (defensive: the writer should always bracket).
    for match in re.findall(r"(?<!\w)@([A-Za-z0-9_:\-.]+)", markdown_text):
        keys.add(match)

    # LaTeX citations are accepted for legacy/hand-edited input.
    for chunk in re.findall(r"\\cite[a-zA-Z]*\{([^}]+)\}", markdown_text):
        for key in chunk.split(","):
            if key.strip():
                keys.add(key.strip())

    return {k for k in keys if not k.startswith(("fig:", "tbl:", "tab:", "eq:", "sec:"))}


def citation_stats(markdown_text: str, valid_keys: set[str]) -> dict[str, Any]:
    cited = extract_citation_keys(markdown_text)
    aligned = cited & valid_keys if valid_keys else set()

    precision = len(aligned) / len(cited) if cited else None
    recall = len(aligned) / len(valid_keys) if valid_keys else None
    if precision is not None and recall is not None and (precision + recall) > 0:
        f1 = 2 * precision * recall / (precision + recall)
    elif precision is not None and recall is not None:
        f1 = 0.0
    else:
        f1 = None

    try:
        from src.output_qa import citation_density as _prose_density

        coverage, cited_paragraphs, prose_paragraphs = _prose_density(markdown_text)
    except Exception:
        paragraphs = [
            p.strip()
            for p in re.split(r"\n\s*\n", re.sub(r"```.*?```", "", markdown_text, flags=re.DOTALL))
            if p.strip() and not p.lstrip().startswith("#")
        ]
        cited_paragraphs = sum(1 for p in paragraphs if re.search(r"\[@[^\]]+\]", p))
        prose_paragraphs = len(paragraphs)
        coverage = (cited_paragraphs / prose_paragraphs) if prose_paragraphs else None

    words = len(re.findall(r"\b[\w'-]+\b", strip_markdown_to_text(markdown_text)))
    occurrences = len(re.findall(r"\[@[^\]]+\]", markdown_text))
    occurrences += len(re.findall(r"\\cite[a-zA-Z]*\{[^}]+\}", markdown_text))
    density = (occurrences / (words / 1000.0)) if words else None
    distinct_density = (len(cited) / (words / 1000.0)) if words else None

    return {
        "cited_keys": sorted(cited),
        "valid_keys": sorted(valid_keys),
        "invented_keys": sorted(cited - aligned),
        "missed_keys": sorted(valid_keys - aligned),
        "citation_precision": round(precision, 4) if precision is not None else None,
        "citation_recall": round(recall, 4) if recall is not None else None,
        "citation_f1": round(f1, 4) if f1 is not None else None,
        "paragraphs": prose_paragraphs,
        "cited_paragraphs": cited_paragraphs,
        "citation_coverage": round(coverage, 4) if coverage is not None else None,
        "citations_per_1000_words": round(density, 2) if density is not None else None,
        "distinct_keys_per_1000_words": round(distinct_density, 2) if distinct_density is not None else None,
        "word_count": words,
    }


def build_reference_text(papers: dict[str, dict[str, Any]]) -> str:
    chunks: list[str] = []
    for paper in papers.values():
        extracted = paper.get("extracted") or {}
        for key in ("abstract", "key_findings", "claims"):
            chunks.extend(_flatten_strings(extracted.get(key, [])))
        if not extracted:
            chunks.append(str(paper.get("title") or ""))
    return "\n".join(c for c in chunks if c.strip())


def _flatten_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        if value.strip():
            out.append(value.strip())
        return out
    if isinstance(value, list):
        for item in value:
            out.extend(_flatten_strings(item))
        return out
    if isinstance(value, dict):
        for item in value.values():
            out.extend(_flatten_strings(item))
    return out


def metric_rouge_l(markdown_text: str, reference_text: str) -> Optional[float]:
    if rouge_scorer is None:
        warn("ROUGE-L skipped: rouge-score not installed")
        return None
    hypothesis = strip_markdown_to_text(markdown_text)
    if not hypothesis or not reference_text.strip():
        warn("ROUGE-L skipped: hypothesis/reference text missing")
        return None
    try:
        scorer = rouge_scorer.RougeScorer(["rougeL"], use_stemmer=True)
        score = scorer.score(reference_text, hypothesis)["rougeL"].fmeasure
        return round(float(score), 4)
    except Exception as exc:
        warn(f"ROUGE-L failed: {exc}")
        return None


def extract_headings(markdown_text: str) -> list[str]:
    return [
        heading.strip()
        for heading in re.findall(r"(?m)^#{1,6}\s+(.+)$", markdown_text)
        if heading.strip()
    ]


def _content_tokens(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", text.lower())
        if token not in _STOPWORDS and len(token) > 1
    }


def _lexical_heading_match(phrase: str, headings: list[str], coverage: float = 0.6) -> bool:
    phrase_tokens = _content_tokens(phrase)
    if not phrase_tokens:
        return False
    for heading in headings:
        heading_tokens = _content_tokens(heading)
        if heading_tokens and len(phrase_tokens & heading_tokens) / len(phrase_tokens) >= coverage:
            return True
    return False


def maybe_embedding_match(phrase: str, headings: list[str], threshold: float = 0.6) -> bool:
    """Optional semantic heading match; returns False when disabled or absent."""
    global _HSR_EMBED_MODEL
    if not USE_EMBEDDINGS:
        return False
    try:
        from sentence_transformers import SentenceTransformer
        import numpy as np
    except Exception:
        return False

    try:
        if _HSR_EMBED_MODEL is None:
            _HSR_EMBED_MODEL = SentenceTransformer("all-MiniLM-L6-v2")
        embeddings = _HSR_EMBED_MODEL.encode([phrase] + headings, convert_to_numpy=True)
        p = embeddings[0]
        hs = embeddings[1:]
        p_norm = np.linalg.norm(p)
        if p_norm == 0 or hs.size == 0:
            return False
        hs_norm = np.linalg.norm(hs, axis=1)
        hs_norm[hs_norm == 0] = 1.0
        sims = (hs @ p) / (hs_norm * p_norm)
        return bool((sims > threshold).any())
    except Exception:
        return False


_GENERIC_HEADINGS = {
    "introduction",
    "background",
    "related work",
    "methodology",
    "methods",
    "results",
    "discussion",
    "conclusion",
    "conclusions",
    "limitations",
    "future work",
    "references",
    "appendix",
    "abstract",
    "table of contents",
}


def _split_target_phrases(target: str) -> list[str]:
    """Break a contract sentence into matchable sub-phrases.

    Contracts store full questions (30+ words). Comparing a whole question to a
    four-word heading always fails, which is why HSR read 0.0. Split on
    punctuation, em-dashes and coordinating conjunctions so each unit is a
    compact phrase a heading can actually cover.
    """
    parts = re.split(r"[;:?!.\u2014\u2013]|\b(?:and|or|including|such as)\b", target)
    phrases = [part.strip(" ,-()") for part in parts]
    phrases = [phrase for phrase in phrases if len(_content_tokens(phrase)) >= 2]
    return phrases or ([target.strip()] if target.strip() else [])


def _heading_covers_target(heading_tokens: set[str], target_tokens: set[str]) -> bool:
    """True when a heading is *about* the target.

    Reverse coverage (heading inside target) is the meaningful direction for
    long contract text: a heading "Multi-Agent Orchestration" is covered by a
    target that mentions multi-agent orchestration.
    """
    if len(heading_tokens) < 1 or not target_tokens:
        return False
    overlap = heading_tokens & target_tokens
    if len(overlap) < 2:
        return False
    return len(overlap) / len(heading_tokens) >= 0.5


def metric_hsr(contract: Optional[dict[str, Any]], markdown_text: str) -> Optional[float]:
    if not isinstance(contract, dict) or not contract:
        warn("HSR skipped: thematic contract missing/invalid")
        return None
    if not markdown_text.strip():
        warn("HSR skipped: output/survey.md missing/empty")
        return None

    targets: list[str] = []
    for key in ("themes", "key_concepts", "core_questions", "in_scope", "evaluation_focus"):
        targets.extend(_flatten_strings(contract.get(key, [])))
    if contract.get("global_theme"):
        targets.append(str(contract["global_theme"]))
    if not targets:
        for value in contract.values():
            targets.extend(_flatten_strings(value))

    seen: set[str] = set()
    unique_targets: list[str] = []
    for target in targets:
        lowered = target.lower().strip()
        if lowered and lowered not in seen:
            seen.add(lowered)
            unique_targets.append(target)

    if not unique_targets:
        warn("HSR skipped: no target phrases in the thematic contract")
        return None

    headings = extract_headings(markdown_text)
    if not headings:
        warn("HSR skipped: no Markdown headings found")
        return None

    headings_l = [h.lower() for h in headings]
    heading_pairs = [
        (h.lower().strip(" :"), _content_tokens(h))
        for h in headings
        if h.lower().strip(" :") not in _GENERIC_HEADINGS
    ]

    matched = 0
    for target in unique_targets:
        phrases = _split_target_phrases(target)
        target_tokens = _content_tokens(target)
        hit = False
        for phrase in phrases:
            phrase_l = phrase.lower()
            if any(phrase_l in heading for heading in headings_l):
                hit = True
                break
            # A heading that is a subset of the phrase is also a match, but
            # generic section names are excluded above.
            if any(
                tokens and _heading_covers_target(tokens, target_tokens)
                for _, tokens in heading_pairs
            ):
                hit = True
                break
            if _lexical_heading_match(phrase, headings, coverage=0.6):
                hit = True
                break
            if maybe_embedding_match(phrase, headings, threshold=0.6):
                hit = True
                break
        if hit:
            matched += 1

    return round(matched / len(unique_targets), 4)


# ---------------------------------------------------------------------------
# Optional LLM judge metrics
# ---------------------------------------------------------------------------


def _ensure_prompt_file(name: str, system_prompt: str) -> Path:
    PROMPT_DIR.mkdir(parents=True, exist_ok=True)
    path = PROMPT_DIR / name
    path.write_text(system_prompt.strip() + "\n", encoding="utf-8")
    return path


def llm_eval_json(system_prompt: str, payload: dict[str, Any], out_name: str) -> Optional[dict[str, Any]]:
    from src.graph.nodes import call_llm  # lazy: the deterministic path must stay light

    prompt_path = _ensure_prompt_file(out_name.replace(".json", ".system.txt"), system_prompt)
    out_path = BENCHMARK_DIR / out_name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        raw = call_llm(str(prompt_path), payload, str(out_path), max_retries=2)
    except Exception as exc:
        warn(f"LLM call failed for {out_name}: {exc}")
        return None
    try:
        return json.loads(raw)
    except Exception as exc:
        warn(f"LLM JSON parse failed for {out_name}: {exc}")
        return None


def metric_tri_judge(markdown_text: str) -> tuple[Optional[float], dict[str, Optional[float]], dict[str, Any]]:
    if not markdown_text.strip():
        warn("Tri-judge skipped: output/survey.md missing/empty")
        return None, {dim: None for dim in TRI_DIMS}, {}

    rubric = (
        "Evaluate the document strictly using these 7 dimensions (0-100):\n"
        "1) Scope: alignment with declared topic, no out-of-scope drift.\n"
        "2) Literature: coverage breadth, recency balance, key missing lines.\n"
        "3) Analysis: depth of comparison, contradictions, trade-off synthesis.\n"
        "4) Originality: synthesis beyond paper-by-paper summary.\n"
        "5) Organization: logical section flow and transitions.\n"
        "6) Presentation: clarity, precision, academic writing quality.\n"
        "7) References: citation integrity, consistency, no invented keys.\n\n"
        "Calibration guidance:\n"
        "- 90-100: excellent, publication-ready for that dimension.\n"
        "- 80-89: strong with minor weaknesses.\n"
        "- 70-79: acceptable but clear issues remain.\n"
        "- 50-69: weak, substantial revision needed.\n"
        "- 0-49: critically flawed.\n\n"
        "Penalty policy (apply strictly):\n"
        "- If claims are mostly descriptive with little synthesis, Analysis <= 65.\n"
        "- If references appear fabricated or inconsistent, References <= 40.\n"
        "- If structure drifts from topic/core questions, Scope <= 60.\n"
        "- If writing is coherent but repetitive, cap Presentation at 75.\n"
    )

    persona_focus = [
        "Focus extra weight on methodological rigor, systematic review completeness, and defensible evidence boundaries.",
        "Focus extra weight on technical depth, factual precision, and whether comparative claims are scientifically justified.",
        "Focus extra weight on narrative clarity, argument arc continuity, and citation-supported academic prose quality.",
    ]

    output_contract = (
        "Return ONLY valid JSON. No markdown, no prose, no code fences.\n"
        "Output exactly these numeric keys: Scope, Literature, Analysis, Originality, Organization, Presentation, References.\n"
        "Example: {\"Scope\":85,\"Literature\":72,\"Analysis\":68,\"Originality\":75,\"Organization\":80,\"Presentation\":77,\"References\":90}"
    )

    payload = {"document": markdown_text}
    raw: dict[str, Any] = {}
    values: list[float] = []
    per_dim_collect: dict[str, list[float]] = {dim: [] for dim in TRI_DIMS}

    for idx, persona in enumerate(JUDGE_PERSONAS, start=1):
        prompt = "\n\n".join([persona, rubric, persona_focus[idx - 1], output_contract])
        parsed = llm_eval_json(prompt, payload, f"tri_judge_{idx}.json")
        raw[f"judge_{idx}"] = parsed
        if not isinstance(parsed, dict):
            continue
        for dim in TRI_DIMS:
            score = safe_float(parsed.get(dim))
            if score is None:
                continue
            values.append(score)
            per_dim_collect[dim].append(score)

    per_dimension_mean: dict[str, Optional[float]] = {
        dim: (round(statistics.mean(arr), 2) if arr else None)
        for dim, arr in per_dim_collect.items()
    }
    tri = round(statistics.mean(values), 2) if values else None
    safe_write_json(BENCHMARK_DIR / "tri_judge_raw.json", raw)
    return tri, per_dimension_mean, raw


def metric_coherence(markdown_text: str) -> Optional[float]:
    if not markdown_text.strip():
        warn("Coherence skipped: output/survey.md missing/empty")
        return None
    prompt = (
        "You are evaluating the structural coherence of an academic survey. "
        "Score the document from 0 to 100 on a single coherence dimension defined as: "
        "logical progression between sections, smooth transitions, no redundancy, "
        "consistent argument arc from introduction to conclusion. "
        "Return ONLY a JSON object: {\"coherence\": <score>, \"rationale\": \"<50 words>\"}"
    )
    parsed = llm_eval_json(prompt, {"document": markdown_text}, "coherence_raw.json")
    if not isinstance(parsed, dict):
        return None
    score = safe_float(parsed.get("coherence"))
    if score is None:
        warn("Coherence parse failure: score missing/non-numeric")
        return None
    return round(score, 2)


def metric_sam(markdown_text: str) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    if not markdown_text.strip():
        warn("SAM skipped: output/survey.md missing/empty")
        return None, None, None, None

    prompts = {
        "SAM_R": (
            "Score the reference quality of this academic survey from 1 to 5. "
            "Criteria: citations are real, relevant, correctly attributed, and complete. "
            "Return ONLY: {\"SAM_R\": <1-5>, \"rationale\": \"<30 words>\"}"
        ),
        "SAM_O": (
            "Score the outline/structure quality of this academic survey from 1 to 5. "
            "Criteria: sections are logically ordered, headings are descriptive, depth is appropriate. "
            "Return ONLY: {\"SAM_O\": <1-5>, \"rationale\": \"<30 words>\"}"
        ),
        "SAM_C": (
            "Score the content quality of this academic survey from 1 to 5. "
            "Criteria: factual accuracy, depth of analysis, synthesis quality, no hallucinations. "
            "Return ONLY: {\"SAM_C\": <1-5>, \"rationale\": \"<30 words>\"}"
        ),
    }

    values: dict[str, Optional[float]] = {"SAM_R": None, "SAM_O": None, "SAM_C": None}
    for key, prompt in prompts.items():
        parsed = llm_eval_json(prompt, {"document": markdown_text}, f"{key.lower()}_raw.json")
        if not isinstance(parsed, dict):
            continue
        score = safe_float(parsed.get(key))
        if score is None:
            warn(f"SAM parse failure for {key}")
            continue
        values[key] = score

    normalized = [((v - 1.0) / 4.0) * 100.0 for v in values.values() if v is not None]
    return (
        values["SAM_R"],
        values["SAM_O"],
        values["SAM_C"],
        round(statistics.mean(normalized), 2) if normalized else None,
    )


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def _merged_thresholds(db_thresholds: dict[str, dict[str, Any]]) -> dict[str, float]:
    thresholds = dict(DEFAULT_THRESHOLDS)
    for name, bounds in (db_thresholds or {}).items():
        if name in thresholds and isinstance(bounds, dict):
            if bounds.get("max") is not None and name == "hallucination_rate":
                thresholds[name] = float(bounds["max"])
            elif bounds.get("min") is not None and name in thresholds:
                thresholds[name] = float(bounds["min"])

    override = load_json(BENCHMARK_DIR / "thresholds.json")
    if isinstance(override, dict):
        for name in thresholds:
            value = safe_float(override.get(name))
            if value is not None:
                thresholds[name] = value
    return thresholds


def evaluate_all_metrics(
    snapshot: dict[str, Any],
    summary: dict[str, Any],
    markdown_text: str,
    *,
    llm_metrics: bool = False,
    wall_clock_seconds: Optional[float] = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    missing: list[str] = []

    papers = snapshot.get("papers") or {}
    valid_keys = set(papers)
    citation_details = citation_stats(markdown_text, valid_keys)
    if not papers:
        missing.append("theme_papers rows (DB unavailable or theme has no papers)")

    if not markdown_text.strip():
        missing.append("output/survey.md")

    reference_text = build_reference_text(papers)
    rouge_l = metric_rouge_l(markdown_text, reference_text)

    contract = snapshot.get("contract") or load_json(ROOT / "thematic_contract.json") or {}
    hsr = metric_hsr(contract if isinstance(contract, dict) else None, markdown_text)

    verification = snapshot.get("verification") or {}
    hallucination_rate = safe_float(verification.get("hallucination_rate"))
    total_claims = verification.get("total_claims_checked")
    total_violations = verification.get("total_violations")
    repair_triggered = verification.get("repair_triggered")
    if hallucination_rate is None:
        missing.append("verification_runs row")

    rubric = snapshot.get("rubric") or {}
    publication_readiness = safe_float((rubric.get("publication_readiness") or {}).get("score"))
    evidence_integrity = safe_float((rubric.get("evidence_citation_integrity") or {}).get("score"))

    llm = snapshot.get("llm") or {}
    total_chars = int(llm.get("prompt_chars") or 0) + int(llm.get("response_chars") or 0)
    token_count = max(1, total_chars // 4) if total_chars else None
    estimated_cost = round((token_count / 1000.0) * 0.001, 6) if token_count else None

    tri_score: Optional[float] = None
    tri_per_dim: dict[str, Optional[float]] = {dim: None for dim in TRI_DIMS}
    tri_raw: dict[str, Any] = {}
    coherence: Optional[float] = None
    sam_r = sam_o = sam_c = sam_norm = None
    if llm_metrics:
        tri_score, tri_per_dim, tri_raw = metric_tri_judge(markdown_text)
        coherence = metric_coherence(markdown_text)
        sam_r, sam_o, sam_c, sam_norm = metric_sam(markdown_text)

    timings = summary.get("timings_seconds") or {}
    if wall_clock_seconds is None:
        wall_clock_seconds = safe_float(summary.get("wall_clock_seconds"))
    if wall_clock_seconds is None:
        wall_clock_seconds = safe_float((snapshot.get("run") or {}).get("wall_clock_seconds"))

    thresholds = _merged_thresholds(snapshot.get("thresholds") or {})

    def _pass(value: Optional[float], required: float, *, lower_is_better: bool = False) -> bool:
        if value is None:
            return False
        return value <= required if lower_is_better else value >= required

    candidates = {
        "citation_f1": (citation_details.get("citation_f1"), thresholds["citation_f1"]),
        "hsr": (hsr, thresholds["hsr"]),
        "hallucination_rate": (hallucination_rate, thresholds["hallucination_rate"]),
        "publication_readiness": (publication_readiness, thresholds["publication_readiness"]),
        "evidence_citation_integrity": (evidence_integrity, thresholds["evidence_citation_integrity"]),
    }
    if llm_metrics:
        candidates["tri_judge_score"] = (tri_score, 85.0)

    threshold_results: dict[str, Any] = {}
    for name, (actual, required) in candidates.items():
        lower = name == "hallucination_rate"
        skipped = actual is None
        threshold_results[name] = {
            "required": required,
            "actual": actual,
            "passed": (not skipped) and _pass(actual, required, lower_is_better=lower),
            "skipped": skipped,
            "status": "not_run" if skipped else ("pass" if _pass(actual, required, lower_is_better=lower) else "fail"),
            "direction": "<=" if lower else ">=",
        }

    claims_skipped = total_claims is None
    threshold_results["min_checked_claims"] = {
        "required": int(thresholds["min_checked_claims"]),
        "actual": total_claims,
        "passed": (not claims_skipped) and (total_claims or 0) >= int(thresholds["min_checked_claims"]),
        "skipped": claims_skipped,
        "status": "not_run" if claims_skipped else (
            "pass" if (total_claims or 0) >= int(thresholds["min_checked_claims"]) else "fail"
        ),
        "direction": ">=",
    }

    failed = [
        name
        for name, payload in threshold_results.items()
        if not payload["skipped"] and not payload["passed"]
    ]
    not_run = [name for name, payload in threshold_results.items() if payload["skipped"]]

    results: dict[str, Any] = {
        "run_id": snapshot.get("run_id") or summary.get("run_id"),
        "theme_slug": snapshot.get("theme_slug", ""),
        "theme_title": snapshot.get("theme_title", ""),
        "survey_path": str(SURVEY_PATH.relative_to(ROOT)) if SURVEY_PATH.exists() else "",
        "paper_count": len(papers),
        "tri_judge_score": tri_score,
        "tri_judge_per_dimension": tri_per_dim,
        "coherence_score": coherence,
        "sam_r": sam_r,
        "sam_o": sam_o,
        "sam_c": sam_c,
        "sam_normalized": sam_norm,
        "citation_precision": citation_details.get("citation_precision"),
        "citation_recall": citation_details.get("citation_recall"),
        "citation_f1": citation_details.get("citation_f1"),
        "citation_coverage": citation_details.get("citation_coverage"),
        "citations_per_1000_words": citation_details.get("citations_per_1000_words"),
        "distinct_keys_per_1000_words": citation_details.get("distinct_keys_per_1000_words"),
        "citation_details": citation_details,
        "word_count": citation_details.get("word_count"),
        "paragraphs": citation_details.get("paragraphs"),
        "cited_paragraphs": citation_details.get("cited_paragraphs"),
        "rouge_l": rouge_l,
        "hsr": hsr,
        "hallucination_rate": hallucination_rate,
        "repair_triggered": repair_triggered,
        "total_violations": total_violations,
        "total_claims_checked": total_claims,
        "publication_readiness": publication_readiness,
        "evidence_citation_integrity": evidence_integrity,
        "rubric": rubric,
        "wall_clock_seconds": wall_clock_seconds,
        "estimated_cost_usd": estimated_cost,
        "token_count_proxy": token_count,
        "llm_calls": llm.get("calls"),
        "llm_failures": llm.get("failures"),
        "agent_count": 18,
        "stage_timing_seconds": timings,
        "thresholds": thresholds,
        "threshold_results": threshold_results,
        "failed_threshold_metrics": failed,
        "not_run_metrics": not_run,
        "metric_status": {
            name: payload["status"] for name, payload in threshold_results.items()
        },
        "benchmark_passed": not failed,
        "delivery_status": (summary.get("delivery") or {}).get("status"),
        "delivery_strict": (summary.get("delivery") or {}).get("strict"),
        "corpus": summary.get("corpus") or {},
        "cost_note": "Estimated from llm_calls character counts (chars/4) at $0.001 per 1K tokens.",
        "llm_metrics_enabled": llm_metrics,
    }
    return results, tri_raw, citation_details, missing


def build_report(
    results: dict[str, Any],
    tri_raw: dict[str, Any],
    citation_details: dict[str, Any],
    summary: dict[str, Any],
    missing: list[str],
) -> dict[str, Any]:
    baselines = deepcopy(BASELINES)
    baselines["SurGen"] = {
        "tri_judge_score": results.get("tri_judge_score"),
        "coherence": results.get("coherence_score"),
        "citation_f1": results.get("citation_f1"),
        "time_seconds": results.get("wall_clock_seconds"),
        "cost_usd": results.get("estimated_cost_usd"),
        "sam_normalized": results.get("sam_normalized"),
        "rouge_l": results.get("rouge_l"),
        "hsr": results.get("hsr"),
        "hallucination_rate": results.get("hallucination_rate"),
        "agents": results.get("agent_count"),
        "paper": "This work",
    }

    return {
        "run_timestamp": datetime.now(timezone.utc).isoformat(),
        "run_id": results.get("run_id"),
        "theme_slug": results.get("theme_slug"),
        "theme_title": results.get("theme_title"),
        "paper_count": results.get("paper_count"),
        "surgen_results": results,
        "baselines": baselines,
        "tri_judge_raw": tri_raw,
        "citation_details": citation_details,
        "run_summary": {
            "run_id": summary.get("run_id"),
            "verification_passed": summary.get("verification_passed"),
            "delivery": summary.get("delivery"),
            "corpus": summary.get("corpus"),
            "errors": summary.get("errors"),
            "llm": summary.get("llm"),
            "timings_seconds": summary.get("timings_seconds"),
        },
        "missing_artifacts": sorted(set(missing)),
    }


def print_console_report(results: dict[str, Any], paper_count: int, topic: str) -> None:
    print("=" * 68)
    print("  SurGen BENCHMARK — Comparison Against Survey Systems")
    print("=" * 68)
    print()
    print("QUALITY METRICS (higher is better)")
    print("System        Tri-judge   Coherence   Citation F1   ROUGE-L   HSR")
    print("------------------------------------------------------------------")
    print("ARISE           92.48        —            —            —        —")
    print("SciSage           —         80.37         —            —        —")
    print("LiRA              —          —           0.76          —        —")
    print("SurveyG           —         80.37         —            —        —")
    print("AutoSurvey      82.46        —           0.63          —        —")
    print("SurveyForge       —          —            —            —        —")
    print(
        f"SurGen        {fmt(results.get('tri_judge_score')):>6}      "
        f"{fmt(results.get('coherence_score')):>6}       "
        f"{fmt(results.get('citation_f1'), 4):>6}       "
        f"{fmt(results.get('rouge_l'), 4):>6}  "
        f"{fmt(results.get('hsr'), 4):>6}"
    )
    print()
    print("SURVEY SHAPE")
    print("------------------------------------------------------------------")
    print(
        f"words={results.get('word_count')}  paragraphs={results.get('paragraphs')}  "
        f"citation coverage={fmt(results.get('citation_coverage'), 3)}  "
        f"citations/1k words={fmt(results.get('citations_per_1000_words'), 1)}"
    )
    print(
        f"cited keys={len((results.get('citation_details') or {}).get('cited_keys', []))}  "
        f"valid keys={len((results.get('citation_details') or {}).get('valid_keys', []))}"
    )
    print()
    print("EFFICIENCY METRICS")
    print("System        Time          Cost      Agents   Hallucination rate")
    print("------------------------------------------------------------------")
    print("ARISE           3.5h        $10-20      22         —")
    print("SurveyG        33min         $1.6        2         —")
    print("AutoSurvey      41sec        $0.08       1         —")
    print("SurveyForge      —           <$0.50      1         —")
    est_cost = results.get("estimated_cost_usd")
    est_cost_str = f"${est_cost:.4f}" if isinstance(est_cost, (int, float)) else "—"
    print(
        f"SurGen        {fmt_time(results.get('wall_clock_seconds')):>8}      {est_cost_str:>8}      "
        f"{results.get('agent_count')}        {fmt(results.get('hallucination_rate'), 4)}"
    )
    print(f"LLM calls={results.get('llm_calls')}  failures={results.get('llm_failures')}")
    print()
    rubric = results.get("rubric") or {}
    if rubric:
        print("PIPELINE RUBRIC (1-5)")
        print("------------------------------------------------------------------")
        for criterion, payload in sorted(rubric.items()):
            score = payload.get("score")
            maximum = payload.get("max_score", 5)
            print(f"- {criterion}: {fmt(score, 2)} / {maximum}")
        print()
    threshold_results = results.get("threshold_results") or {}
    failed = results.get("failed_threshold_metrics") or []
    if threshold_results:
        print("THRESHOLD GATES")
        for name, payload in threshold_results.items():
            print(
                f"- {name}: actual={payload.get('actual')} "
                f"required {payload.get('direction')} {payload.get('required')} -> "
                f"{'SKIP' if payload.get('skipped') else ('PASS' if payload.get('passed') else 'FAIL')}"
            )
        print(f"Overall threshold status: {'PASS' if not failed else 'FAIL'}")
        print()
    print(f"Note: \"—\" means the metric was not available for that system.")
    print(f"      SurGen results on {paper_count} papers, theme: {topic}.")
    print()
    print("=" * 68)
    print("  BENCHMARK SAVED TO: logs/benchmark/benchmark_report.json")
    print("=" * 68)


def fmt(value: Optional[float], digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.0f}sec"
    if seconds < 3600:
        return f"{seconds/60:.1f}min"
    return f"{seconds/3600:.2f}h"


def run_pipeline_subprocess(command: list[str]) -> dict[str, Any]:
    started = time.time()
    proc = subprocess.run(command, cwd=str(ROOT), capture_output=True, text=True)
    ended = time.time()
    return {
        "command": command,
        "return_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "started_at": started,
        "ended_at": ended,
        "wall_clock_seconds": ended - started,
    }


def run_benchmark(
    run_pipeline: bool = True,
    pipeline_cmd: Optional[list[str]] = None,
    run_id: str = "",
    llm_metrics: bool = False,
    embeddings: bool = False,
) -> dict[str, Any]:
    global USE_EMBEDDINGS
    USE_EMBEDDINGS = embeddings
    BENCHMARK_DIR.mkdir(parents=True, exist_ok=True)

    wall_clock = None
    if run_pipeline:
        cmd = pipeline_cmd or [sys.executable, "surgen.py"]
        print(f"[benchmark] Running pipeline: {' '.join(cmd)}")
        run_result = run_pipeline_subprocess(cmd)
        wall_clock = run_result["wall_clock_seconds"]
        (BENCHMARK_DIR / "pipeline_stdout.log").write_text(run_result["stdout"], encoding="utf-8")
        (BENCHMARK_DIR / "pipeline_stderr.log").write_text(run_result["stderr"], encoding="utf-8")
        if run_result["return_code"] != 0:
            warn(f"Pipeline exited with code {run_result['return_code']}. Metrics will still be attempted.")

    summary = load_json(SUMMARY_PATH) or {}
    if not summary:
        warn(f"Missing {SUMMARY_PATH.relative_to(ROOT)}; run the pipeline first or pass --skip-run after a run")

    snapshot = load_db_snapshot(run_id or str(summary.get("run_id") or ""))
    markdown_text = read_text(SURVEY_PATH)

    results, tri_raw, citation_details, missing = evaluate_all_metrics(
        snapshot,
        summary,
        markdown_text,
        llm_metrics=llm_metrics,
        wall_clock_seconds=wall_clock,
    )
    report = build_report(results, tri_raw, citation_details, summary, missing)
    safe_write_json(BENCHMARK_DIR / "benchmark_report.json", report)

    topic = (
        snapshot.get("theme_title")
        or snapshot.get("theme_slug")
        or (summary.get("config") or {}).get("llm_model")
        or "unknown"
    )
    print_console_report(results, results.get("paper_count") or 0, topic)
    if missing:
        print("\nMissing inputs (metrics suppressed, not guessed):")
        for item in sorted(set(missing)):
            print(f"  - {item}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="SurGen benchmark runner (markdown + PostgreSQL)")
    parser.add_argument(
        "--skip-run",
        action="store_true",
        help="Skip pipeline execution and score the existing output/survey.md.",
    )
    parser.add_argument(
        "--pipeline-cmd",
        nargs="+",
        default=None,
        help="Override pipeline command (default: python surgen.py).",
    )
    parser.add_argument(
        "--run-id",
        default="",
        help="Score a specific run UUID instead of the run referenced by logs/run_summary.json.",
    )
    parser.add_argument(
        "--llm-metrics",
        action="store_true",
        help="Also run the optional LLM judge panels (tri-judge, coherence, SAM); costs API calls.",
    )
    parser.add_argument(
        "--embeddings",
        action="store_true",
        help="Use sentence-transformers for semantic heading matching in HSR (loads the optional vector stack).",
    )
    args = parser.parse_args()

    run_benchmark(
        run_pipeline=not args.skip_run,
        pipeline_cmd=args.pipeline_cmd,
        run_id=args.run_id,
        llm_metrics=args.llm_metrics,
        embeddings=args.embeddings,
    )


if __name__ == "__main__":
    main()
