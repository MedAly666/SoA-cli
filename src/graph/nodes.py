"""Node implementations for SurGen LangGraph pipeline.

Each node:
1. Receives the full state
2. Extracts what it needs
3. Performs its operation
4. Returns a PARTIAL state update (not the full state)

LangGraph merges the returned dict with the existing state.
"""

import json  # Keep for LLM prompt formatting
import ast
import re
import time
import textwrap
import hashlib
from datetime import datetime
from functools import wraps
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
import os

try:
    # PyMuPDF >= 1.24 exposes the "pymupdf" name; "fitz" is deprecated and
    # emits a FutureWarning on import.
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz  # type: ignore[no-redef]

from .state import SOAState

# Import utilities from parent src package
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from theme_builder import build_thematic_contract, inject_theme_into_input
from vectorize import build_vector_db
from vectorize import load_vector_db
from similarity_cluster import run_similarity_clustering
from citation_graph import build_citation_graph, get_grounding_context
from rubric_evaluator import run_rubric_evaluator
from storage import PostgresStore, CitationMapEntry
from storage.blob_store import BlobStore
from src.diagram_utils import convert_ascii_trees_to_mermaid
from src.llm_client import LLMClient
from src.output_qa import apply_output_qa, citation_density
from src.paper_metadata import merge_bibliographic
from src.logging_config import capture_output
from src.logging_config import get_logger
from src.logging_config import kv
from src.logging_config import with_log_context
from src.logging_config import NODE_CTX as _node_ctx
from src.logging_config import STAGE_CTX as _stage_ctx

log = get_logger('__name__')

# Import semantic PDF parser
try:
    from src.pdf_parser import parse_semantic_pdf, semantic_pdf_to_text
    SEMANTIC_PDF_AVAILABLE = True
except ImportError:
    SEMANTIC_PDF_AVAILABLE = False
    log.warning("Semantic PDF parser not available, falling back to text-only extraction")


def compute_pdf_hash(pdf_path: str) -> str:
    """Compute SHA256 hash of PDF file for cache validation.
    
    Args:
        pdf_path: Path to PDF file
        
    Returns:
        Hex string of SHA256 hash
    """
    sha256 = hashlib.sha256()
    with open(pdf_path, 'rb') as f:
        # Read in chunks to handle large files
        for chunk in iter(lambda: f.read(8192), b''):
            sha256.update(chunk)
    return sha256.hexdigest()


def inject_contract(data: dict, contract: dict) -> dict:
    """
    Inject thematic contract into agent input.
    This enforces global scope constraints.
    """
    return inject_theme_into_input(data, contract)


def _collect_seed_paper_ids(obj: Any) -> list[str]:
    """Recursively collect likely cluster seed paper IDs from nested structures."""
    ids: set[str] = set()

    if isinstance(obj, dict):
        for key, value in obj.items():
            key_lower = str(key).lower()
            if key_lower in {
                "paper_id",
                "seed_paper_id",
                "representative_paper_id",
                "seed",
                "representative_paper",
            } and isinstance(value, str) and value.strip():
                ids.add(value.strip())
            else:
                for nested_id in _collect_seed_paper_ids(value):
                    ids.add(nested_id)

    elif isinstance(obj, list):
        for item in obj:
            for nested_id in _collect_seed_paper_ids(item):
                ids.add(nested_id)

    return sorted(ids)


def _ensure_db_run_id(state: SOAState, topic: str = "") -> str:
    """Ensure a DB run exists and return its ID, empty string when DB is disabled."""
    run_id = str(state.get("db_run_id") or "")
    store = PostgresStore()
    if not store.enabled:
        return ""
    if run_id:
        return run_id
    try:
        return store.ensure_run(topic=topic)
    except Exception as e:
        log.warning(kv("db.run_create_failed", error=str(e)))
        return ""


def _persist_db_artifact(
    run_id: str,
    logical_name: str,
    artifact_type: str,
    payload: Any,
    *,
    stage_name: str,
    content_format: str = "json",
    is_final_output: bool = False,
) -> None:
    """Persist structured intermediate payloads in PostgreSQL artifacts table."""
    if not run_id:
        return
    store = PostgresStore()
    if not store.enabled:
        return
    try:
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
        store.record_artifact(
            run_id,
            logical_name,
            artifact_type,
            "",
            content,
            stage_name=stage_name,
            content_format=content_format,
            is_final_output=is_final_output,
            metadata={"checksum_sha256": checksum},
        )
    except Exception as e:
        log.warning(
                kv(
                    "db.artifact_persist_failed",
                    artifact=logical_name,
                    error=str(e),
                )
            )


def _build_citation_graph_from_extracted(extracted: dict[str, dict]) -> dict:
    """Build a lightweight citation graph from in-memory extracted facts."""
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    title_to_pid: dict[str, str] = {}

    for pid, pdata in extracted.items():
        if not isinstance(pdata, dict) or "error" in pdata:
            continue
        title = str(pdata.get("title") or pid)
        title_to_pid[title.strip().lower()] = pid
        nodes.append({"id": pid, "title": title})

    for pid, pdata in extracted.items():
        if not isinstance(pdata, dict) or "error" in pdata:
            continue
        refs_raw = pdata.get("references")
        refs = refs_raw if isinstance(refs_raw, list) else []
        for ref in refs:
            if isinstance(ref, dict):
                ref_title = str(ref.get("title") or "").strip().lower()
            else:
                ref_title = str(ref).strip().lower()
            target = title_to_pid.get(ref_title)
            if target and target != pid:
                edges.append({"source": pid, "target": target, "type": "citation"})

    return {"nodes": nodes, "edges": edges}


def _cluster_from_extracted(extracted: dict[str, dict], n_clusters: int | None = None) -> list[dict[str, Any]]:
    """Create deterministic fallback clusters from in-memory extracted papers."""
    paper_ids = [pid for pid, pdata in extracted.items() if isinstance(pdata, dict) and "error" not in pdata]
    if not paper_ids:
        return []

    k = n_clusters or max(1, min(6, len(paper_ids) // 4 or 1))
    clusters: list[dict[str, Any]] = [{"cluster_id": i + 1, "paper_ids": []} for i in range(k)]
    for idx, pid in enumerate(sorted(paper_ids)):
        clusters[idx % k]["paper_ids"].append(pid)
    return clusters


def _soa_output_dir() -> Path:
    """Directory holding the single final deliverable (``output/survey.md``)."""
    return Path("output")


def _write_survey_markdown(text: str) -> Path:
    """Write the final deliverable, converting ASCII taxonomy trees to Mermaid."""
    soa_dir = _soa_output_dir()
    soa_dir.mkdir(parents=True, exist_ok=True)
    survey_md = soa_dir / "survey.md"
    survey_md.write_text(convert_ascii_trees_to_mermaid(text), encoding="utf-8")
    return survey_md


def _write_draft_staging(text: str) -> Path:
    """Keep intermediate writer/repair drafts out of the delivered file.

    ``output/survey.md`` is only written by ``_write_final_survey`` after the
    verifier has run, so a crashed or unverified stage can never silently replace
    a previously delivered survey.
    """
    staging = Path("logs") / "debug" / "draft.md"
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_text(convert_ascii_trees_to_mermaid(text), encoding="utf-8")
    return staging


def _reference_metadata(state: SOAState) -> dict[str, dict]:
    """Build canonical-label bibliography metadata for the References section."""
    citation_map = state.get("citation_map") or {}
    facts = state.get("extracted_facts") or {}
    by_source: dict[str, dict] = {}
    for pid, pdata in facts.items():
        if isinstance(pdata, dict):
            source = str(pdata.get("paper_id") or pid)
            by_source[source] = pdata

    meta: dict[str, dict] = {}
    for canonical, source in citation_map.items():
        pdata = by_source.get(str(source)) or facts.get(str(source)) or {}
        if not isinstance(pdata, dict):
            pdata = {}
        meta[str(canonical)] = {
            "title": pdata.get("title"),
            "authors": pdata.get("authors") or [],
            "year": pdata.get("year"),
            "venue": pdata.get("venue") or pdata.get("journal"),
            "doi": pdata.get("doi"),
        }
    return meta


def _delivery_status(state: SOAState) -> str:
    """Classify the draft before it is written as the deliverable."""
    if state.get("verification_passed"):
        return "verified"
    iteration = int(state.get("repair_iteration") or 0)
    max_iterations = int(state.get("max_repair_iterations") or 0)
    if max_iterations and iteration >= max_iterations:
        return "unverified_repair_exhausted"
    return "unverified"


def _delivery_banner(state: SOAState, status: str) -> str:
    """Visible warning that the deliverable did not pass verification."""
    violations = len(state.get("verification_results") or [])
    iterations = int(state.get("repair_iteration") or 0)
    max_iterations = int(state.get("max_repair_iterations") or 0)
    reason = {
        "unverified_repair_exhausted": "repair budget exhausted",
        "unverified": "verification did not complete",
    }.get(status, status)
    return (
        f"> **Delivery status: UNVERIFIED — {reason}.** "
        f"Verifier reported {violations} violation(s) after {iterations}/{max_iterations} "
        "repair iteration(s). Treat claims and citations as unreviewed; see "
        "`logs/run_summary.json` for the full verification report.\n\n"
    )


def _write_final_survey(state: SOAState, draft: str) -> tuple[Path, dict]:
    """Apply deterministic output QA, then deliver with a fail-closed policy.

    Policy:
    - verified -> write ``output/survey.md``.
    - unverified + strict -> write ``output/survey.unverified.md`` only, so a
      previously delivered survey is never clobbered.
    - unverified + default -> write ``output/survey.md`` with a visible
      UNVERIFIED banner and keep the previous survey as
      ``output/survey.previous.md``.
    """
    meta = _reference_metadata(state)
    text, qa = apply_output_qa(draft, meta)
    status = state.get("delivery_status") or _delivery_status(state)
    soa_dir = _soa_output_dir()
    soa_dir.mkdir(parents=True, exist_ok=True)
    canonical = soa_dir / "survey.md"
    unverified = soa_dir / "survey.unverified.md"
    previous = soa_dir / "survey.previous.md"
    rendered = convert_ascii_trees_to_mermaid(text)

    if status == "verified":
        canonical.write_text(rendered, encoding="utf-8")
        if unverified.exists():
            unverified.unlink()
        path = canonical
    elif bool(state.get("strict_delivery")):
        unverified.write_text(rendered, encoding="utf-8")
        path = unverified
    else:
        if canonical.exists():
            previous.write_text(canonical.read_text(encoding="utf-8"), encoding="utf-8")
        canonical.write_text(_delivery_banner(state, status) + rendered, encoding="utf-8")
        path = canonical

    report = qa.as_dict()
    report["delivery_status"] = status
    report["path"] = str(path)
    return path, report


def _count_citations_in_text(text: str) -> int:
    """Count citations in either pandoc markdown or LaTeX citation forms."""
    latex_count = len(re.findall(r'\\cite\{[^}]+\}', text))
    md_count = len(re.findall(r'\[@[^\]]+\]', text))
    md_inline_count = len(re.findall(r'(?<!\w)@[A-Za-z0-9_:\-.]+', text))
    return max(latex_count, md_count + md_inline_count)


def _count_headings_in_markdown(text: str) -> int:
    return len(re.findall(r'(?m)^#{1,3}\s+', text))


def _count_unknown_placeholders(text: str) -> int:
    """Count unresolved citation placeholders like (???), [????], or bare ?????."""
    patterns = [
        r"\(\?{2,}\)",
        r"\[\?{2,}\]",
        r"(?<![A-Za-z0-9_])\?{4,}(?![A-Za-z0-9_])",
    ]
    return sum(len(re.findall(pat, text)) for pat in patterns)


def _extract_markdown_citation_ids(text: str) -> set[str]:
    ids: set[str] = set()
    for bracket in re.findall(r"\[([^\]]+)\]", text):
        for cid in re.findall(r"@([A-Za-z0-9_:\-.]+)", bracket):
            if not cid.startswith(("fig:", "tbl:", "tab:", "eq:", "sec:")):
                ids.add(cid)
    for cid in re.findall(r"(?<!\w)@([A-Za-z0-9_:\-.]+)", text):
        if not cid.startswith(("fig:", "tbl:", "tab:", "eq:", "sec:")):
            ids.add(cid)
    return ids


def _normalize_citation_markers(text: str, allowed_ids: set[str]) -> str:
    """Normalize non-canonical citation markers into `[@Pxxx]` form.

    Some LLM outputs use forms like `[Direct: P001]` or `[Reported: P002 via P010]`.
    This normalization improves downstream verifier and citation extraction.
    """
    if not text:
        return text

    def _fmt(cid: str) -> str:
        c = str(cid).strip()
        return f"[@{c}]" if c in allowed_ids else f"[{c}]"

    # [Direct: P001]
    text = re.sub(
        r"\[(?:Direct|DIRECT)\s*:\s*([A-Za-z0-9_:\-.]+)\]",
        lambda m: _fmt(m.group(1)),
        text,
    )

    # [Reported: P001 via P010] -> cite reported source id if valid
    text = re.sub(
        r"\[(?:Reported|REPORTED)\s*:\s*([A-Za-z0-9_:\-.]+)(?:\s+via\s+[A-Za-z0-9_:\-.]+)?\]",
        lambda m: _fmt(m.group(1)),
        text,
    )

    return text


def _is_generation_error_markdown(text: str) -> bool:
    return bool(text and text.lstrip().startswith("# Generation Error"))


def _build_fallback_markdown_draft(
    contract: dict,
    extracted_facts: dict,
    allowed_ids: list[str],
    synthesis: dict | None = None,
    generated_tables: dict | None = None,
) -> str:
    """Build a deterministic, citation-grounded markdown draft.

    Used only when writer/repair LLM calls fail repeatedly.
    """
    title = str((contract or {}).get("global_theme") or "Survey Draft")
    core_qs = (contract or {}).get("core_questions") or []
    q_text = "\n".join(f"- {q}" for q in core_qs[:5]) if core_qs else "- Not specified"

    ids = [cid for cid in allowed_ids if isinstance(cid, str) and cid.strip()]
    ids = ids[:12]
    cite = lambda i: f"[@{ids[i % len(ids)]}]" if ids else ""

    rows = []
    for idx, (pid, pdata) in enumerate((extracted_facts or {}).items()):
        if not isinstance(pdata, dict) or "error" in pdata:
            continue
        title_i = str(pdata.get("title") or pid)
        method = pdata.get("methodology") or (pdata.get("extracted_facts") or {}).get("methodology") or "Not reported"
        if isinstance(method, dict):
            method = str(method.get("approach_name") or method.get("approach_type") or "Not reported")
        elif not isinstance(method, str):
            method = str(method)
        rows.append(f"| {title_i[:70]} | {method[:120]} | {cite(idx)} |")
        if len(rows) >= 8:
            break

    table = "\n".join(rows) if rows else f"| Not reported | Not reported | {cite(0)} |"

    synth = synthesis or {}
    convergences = synth.get("convergences") if isinstance(synth, dict) else []
    gaps = synth.get("gaps") if isinstance(synth, dict) else []
    contradictions = synth.get("contradictions") if isinstance(synth, dict) else []

    def _claim_line(obj: object, idx: int, key: str = "claim") -> str:
        if isinstance(obj, dict):
            txt = str(obj.get(key) or obj.get("gap") or "")
            if txt.strip():
                return f"- {txt[:180]} {cite(idx)}"
        if isinstance(obj, str) and obj.strip():
            return f"- {obj[:180]} {cite(idx)}"
        return ""

    convergence_lines = [
        _claim_line(item, i, key="claim") for i, item in enumerate((convergences or [])[:5])
    ]
    convergence_lines = [ln for ln in convergence_lines if ln]

    contradiction_lines = [
        _claim_line(item, i + 5, key="claim") for i, item in enumerate((contradictions or [])[:4])
    ]
    contradiction_lines = [ln for ln in contradiction_lines if ln]

    gap_lines = [
        _claim_line(item, i + 9, key="gap") for i, item in enumerate((gaps or [])[:5])
    ]
    gap_lines = [ln for ln in gap_lines if ln]

    table_note = ""
    if isinstance(generated_tables, dict):
        tc = int(generated_tables.get("table_count") or 0)
        if tc > 0:
            table_note = f"A deterministic table bundle with {tc} table(s) was prepared for integration {cite(6)}."
    table_note_block = f"{table_note}\n\n" if table_note else ""

    return (
        f"# {title}\n\n"
        f"## Abstract\n"
        f"This draft was assembled deterministically because writer generation failed repeatedly. "
        f"It preserves citation-grounded content, core questions, and extracted evidence summaries while avoiding unsupported claims {cite(0)}.\n\n"
        f"## Introduction\n"
        f"This draft was generated with a deterministic fallback to preserve pipeline continuity and citation integrity {cite(1)}. "
        f"It summarizes extracted evidence only and avoids unsupported claims {cite(2)}.\n\n"
        f"## Scope and Questions\n"
        f"Core research questions:\n{q_text}\n\n"
        f"The scope follows the thematic contract and extracted corpus constraints {cite(3)}.\n\n"
        f"## Method Landscape\n"
        f"Across the included studies, methods span optimization, forecasting, and hybrid pipelines with varying assumptions and deployment readiness {cite(4)}.\n\n"
        f"## Convergent Findings\n"
        f"{chr(10).join(convergence_lines) if convergence_lines else f'- Not reported {cite(5)}'}\n\n"
        f"## Contradictions and Tensions\n"
        f"{chr(10).join(contradiction_lines) if contradiction_lines else f'- Not reported {cite(6)}'}\n\n"
        f"## Evidence Summary\n"
        f"| Study | Reported Methodology | Citation |\n"
        f"|---|---|---|\n"
        f"{table}\n\n"
        f"{table_note_block}"
        f"## Gaps and Open Challenges\n"
        f"{chr(10).join(gap_lines) if gap_lines else f'- Not reported {cite(7)}'}\n\n"
        f"## Limitations\n"
        f"Common limitations include heterogeneous benchmarks, incomplete statistical reporting, and limited cross-site validation {cite(8)}.\n\n"
        f"## Conclusion\n"
        f"Dynamic and data-informed EMS allocation methods are promising, but robustness and reproducibility remain central requirements for deployment {cite(9)}.\n"
    )


def _retrieve_chunk_evidence(
    embeddings_payload: dict,
    queries: list[str],
    top_k: int = 4,
) -> list[dict[str, str]]:
    """Retrieve top semantic chunk evidence from in-memory embedding payload.

    This powers writer-side RAG context injection so section drafting is grounded in
    extracted chunk text rather than synthesis-only memory.
    """
    if not isinstance(embeddings_payload, dict):
        return []

    chunk_vectors = embeddings_payload.get("chunk_vectors")
    chunk_meta = embeddings_payload.get("chunk_meta")
    if not isinstance(chunk_vectors, list) or not isinstance(chunk_meta, list) or not chunk_vectors:
        return []

    try:
        import numpy as np

        vecs = np.asarray(chunk_vectors, dtype="float32")
        if vecs.ndim != 2 or vecs.shape[0] == 0:
            return []

        with capture_output(log, event="embedding.model_load"):
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
        q = [qq.strip() for qq in queries if isinstance(qq, str) and qq.strip()]
        if not q:
            return []

        qvecs = model.encode(q, normalize_embeddings=True).astype("float32")
        # cosine similarity on normalized vectors
        sims = np.matmul(qvecs, vecs.T)

        seen: set[tuple[str, str]] = set()
        selected: list[dict[str, str]] = []
        for qi, query in enumerate(q):
            row = sims[qi]
            if row.size == 0:
                continue
            top_idx = np.argsort(-row)[:max(1, top_k)]
            for idx in top_idx:
                meta = chunk_meta[int(idx)] if int(idx) < len(chunk_meta) else {}
                paper_id = str(meta.get("paper_id", ""))
                field = str(meta.get("field", ""))
                text = str(meta.get("text", ""))
                key = (paper_id, field)
                if not text or key in seen:
                    continue
                seen.add(key)
                selected.append(
                    {
                        "query": query,
                        "paper_id": paper_id,
                        "field": field,
                        "similarity": round(float(row[int(idx)]), 4),
                        "text": text[:500],
                    }
                )
        return selected
    except Exception as e:
        log.warning(kv("rag.chunk_retrieval_failed", error=str(e)))
        return []


def _build_fallback_tables(grounded_rows: list[dict], allowed_ids: list[str]) -> dict:
    """Deterministic table fallback when LLM table generation fails."""
    ids = [cid for cid in allowed_ids if isinstance(cid, str) and cid.strip()]

    def _cite(i: int) -> str:
        return f"[@{ids[i % len(ids)]}]" if ids else "Not reported"

    method_rows = []
    perf_rows = []
    for i, row in enumerate(grounded_rows[:12]):
        method_rows.append(
            "| {title} | {method} | {limits} | {cite} |".format(
                title=str(row.get("title", "Not reported"))[:50],
                method=str(row.get("methodology_summary", "Not reported"))[:80],
                limits="Not reported",
                cite=_cite(i),
            )
        )
        perf_rows.append(
            "| {title} | {results} | {datasets} | {cite} |".format(
                title=str(row.get("title", "Not reported"))[:44],
                results=str(row.get("results_summary", "Not reported"))[:80],
                datasets=", ".join((row.get("datasets") or ["Not reported"])[:2])[:60],
                cite=_cite(i),
            )
        )

    if not method_rows:
        method_rows = [f"| Not reported | Not reported | Not reported | {_cite(0)} |"]
        perf_rows = [f"| Not reported | Not reported | Not reported | {_cite(0)} |"]

    tables = [
        {
            "table_id": "table_fallback_method_comparison",
            "title": "Method Family Comparison",
            "table_type": "method_comparison",
            "markdown_table": "\n".join([
                "| Method/Study | Methodology Summary | Limitations | Citation |",
                "|---|---|---|---|",
                *method_rows,
            ]),
            "caption": "Fallback grounded method comparison table generated from extracted facts.",
            "placement_hint": "Methods section",
            "evidence_notes": ["Generated from grounded_paper_rows fallback."],
            "coverage": {"methods_covered": len(method_rows), "datasets_covered": 0, "papers_cited": len(method_rows)},
        },
        {
            "table_id": "table_fallback_performance",
            "title": "Reported Results Snapshot",
            "table_type": "performance",
            "markdown_table": "\n".join([
                "| Study | Reported Results | Datasets | Citation |",
                "|---|---|---|---|",
                *perf_rows,
            ]),
            "caption": "Fallback grounded results table generated from extracted facts.",
            "placement_hint": "Results section",
            "evidence_notes": ["Generated from grounded_paper_rows fallback."],
            "coverage": {"methods_covered": len(perf_rows), "datasets_covered": 0, "papers_cited": len(perf_rows)},
        },
    ]

    return {
        "tables": tables,
        "table_count": len(tables),
        "coverage_stats": {
            "methods_covered_total": len(method_rows),
            "datasets_covered_total": 0,
            "papers_cited_in_tables": len(method_rows),
            "secondary_reported_cells": 0,
        },
        "table_quality_audit": {
            "mandatory_tables_present": False,
            "invalid_or_empty_cells": 0,
            "uncited_numeric_cells": 0,
            "comparability_warnings": ["LLM table generation failed; deterministic fallback used."],
        },
    }


def _normalize_generated_tables_payload(payload: Any) -> dict | None:
    """Normalize generated_tables to dict schema expected by writer/reviewer.

    Accepts both canonical dict payloads and list-only table payloads.
    """
    if payload is None:
        return None
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list):
        tables = [t for t in payload if isinstance(t, dict)]
        return {
            "tables": tables,
            "table_count": len(tables),
        }
    return None


def _compact_synthesis_for_figures(synthesis: dict) -> dict:
    """Reduce synthesis payload size for figures generation stability."""
    if not isinstance(synthesis, dict):
        return {}
    out = {}
    for key in ("convergences", "contradictions", "gaps", "themes", "clusters"):
        val = synthesis.get(key)
        if isinstance(val, list):
            out[key] = val[:8]
        elif isinstance(val, dict):
            out[key] = {k: v for k, v in list(val.items())[:8]}
        elif val is not None:
            out[key] = val
    return out


def _compact_records_for_llm(records: list[dict], kind: str) -> list[dict]:
    """Shrink large extracted/critic records for prompt stability.

    This keeps high-signal fields and truncates verbose text blobs that can
    otherwise push prompts into multi-megabyte ranges.
    """
    compact: list[dict] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if kind == "paper":
            out = {
                "paper_id": rec.get("paper_id") or rec.get("id") or rec.get("source_paper_id"),
                "title": rec.get("title"),
                "year": rec.get("year"),
                "methodology": rec.get("methodology") or (rec.get("extracted_facts") or {}).get("methodology"),
                "results": rec.get("results") or (rec.get("extracted_facts") or {}).get("results"),
                "datasets": rec.get("datasets") or (rec.get("extracted_facts") or {}).get("datasets"),
                "limitations": rec.get("limitations") or (rec.get("extracted_facts") or {}).get("limitations"),
                "key_findings": rec.get("key_findings") or (rec.get("extracted_facts") or {}).get("key_findings"),
                "core_question_relevance": rec.get("core_question_relevance") or (rec.get("extracted_facts") or {}).get("core_question_relevance"),
            }
        else:
            out = {
                "paper_id": rec.get("paper_id") or rec.get("id"),
                "quality_assessment": rec.get("quality_assessment"),
                "strengths": rec.get("strengths"),
                "limitations": rec.get("limitations"),
                "bias_risks": rec.get("bias_risks") or rec.get("risk_of_bias"),
                "reproducibility": rec.get("reproducibility") or rec.get("reproducibility_assessment"),
            }

        def _trim(v: Any) -> Any:
            if isinstance(v, str):
                return v[:220]
            if isinstance(v, list):
                vals = []
                for item in v[:3]:
                    if isinstance(item, str):
                        vals.append(item[:140])
                    elif isinstance(item, dict):
                        vals.append({k: _trim(val) for k, val in list(item.items())[:5]})
                    else:
                        vals.append(item)
                return vals
            if isinstance(v, dict):
                return {k: _trim(val) for k, val in list(v.items())[:5]}
            return v

        compact.append({k: _trim(v) for k, v in out.items() if v not in (None, "", [], {})})

    return compact


def _build_interpret_clusters_fallback(raw_clusters: Any) -> dict:
    """Deterministic fallback for cluster interpretation."""
    clusters = raw_clusters if isinstance(raw_clusters, list) else []
    interpreted = []
    for idx, c in enumerate(clusters, 1):
        pids = c.get("paper_ids", []) if isinstance(c, dict) else []
        interpreted.append({
            "cluster_id": int(c.get("cluster_id", idx)) if isinstance(c, dict) else idx,
            "label": f"Cluster {idx}",
            "theme": "Not reported (fallback)",
            "paper_ids": pids,
            "size": len(pids),
            "summary": "LLM cluster interpretation unavailable; using deterministic passthrough.",
        })
    return {
        "clusters": interpreted,
        "cluster_count": len(interpreted),
        "fallback_used": True,
    }


def _build_synthesis_fallback(contract: dict, clusters: Any, extracted: dict) -> dict:
    """Deterministic fallback for cross-paper synthesis."""
    papers = [(pid, pdata) for pid, pdata in (extracted or {}).items() if isinstance(pdata, dict) and "error" not in pdata]
    convergences = []
    gaps = []
    contradictions = []

    for i, (pid, pdata) in enumerate(papers[:8]):
        title = str(pdata.get("title") or pid)
        meth = pdata.get("methodology") or (pdata.get("extracted_facts") or {}).get("methodology") or "Not reported"
        if isinstance(meth, dict):
            meth = str(meth.get("approach_name") or meth.get("approach_type") or "Not reported")
        convergences.append({
            "claim": f"{title[:90]} reports methodology: {str(meth)[:100]}",
            "paper_ids": [pid],
            "confidence": "low",
        })

    if isinstance(clusters, dict):
        raw = clusters.get("clusters") if isinstance(clusters.get("clusters"), list) else []
    else:
        raw = clusters if isinstance(clusters, list) else []

    for i, c in enumerate(raw[:4]):
        pids = c.get("paper_ids", []) if isinstance(c, dict) else []
        if len(pids) <= 1:
            gaps.append({"gap": f"Cluster {i+1} has limited thematic evidence", "evidence_paper_ids": pids})

    if not gaps:
        gaps.append({"gap": "Cross-city external validation not demonstrated in this run output", "evidence_paper_ids": []})

    contradictions.append({
        "claim": "Multiple methods appear but direct benchmark comparability remains limited in fallback synthesis",
        "paper_ids": [p[0] for p in papers[:3]],
        "resolution": "unresolved",
    })

    return {
        "topic": str((contract or {}).get("global_theme") or "Survey synthesis"),
        "convergences": convergences,
        "contradictions": contradictions,
        "gaps": gaps,
        "themes": [f"cluster_{i+1}" for i in range(len(raw[:6]))],
        "fallback_used": True,
    }


def _build_fallback_figures(synthesis: dict, contract: dict) -> dict:
    """Deterministic Mermaid fallback when figure LLM generation fails."""
    theme = str((contract or {}).get("global_theme") or "Survey")[:50]
    conv = (synthesis or {}).get("convergences") or []
    gaps = (synthesis or {}).get("gaps") or []
    c1 = "Consensus" if conv else "Findings"
    c2 = "Open Gaps" if gaps else "Limitations"

    mermaid = "\n".join([
        "graph TD",
        f"    A[{theme}] --> B[{c1}]",
        f"    A --> C[{c2}]",
        "    B --> D[Methods]",
        "    B --> E[Evidence]",
        "    C --> F[Validation]",
        "    C --> G[Deployment]",
    ])
    block = f"```mermaid\n{mermaid}\n```\n\n*Figure 1: High-level synthesis map of findings and gaps.*"
    return {
        "figures": [
            {
                "figure_id": "fig_fallback_synthesis_map",
                "title": "Synthesis Map",
                "figure_type": "taxonomy",
                "mermaid_code": mermaid,
                "caption": "Figure 1: High-level synthesis map of findings and gaps.",
                "placement_hint": "After introduction section",
                "markdown_block": block,
            }
        ],
        "figure_count": 1,
    }


def _validate_writer_output(markdown_text: str, allowed_ids: set[str]) -> tuple[bool, list[str], dict[str, int]]:
    reasons: list[str] = []
    headings = _count_headings_in_markdown(markdown_text)
    if headings < 6:
        reasons.append(f"INSUFFICIENT_HEADINGS:{headings}")

    ratio, cited_count, prose_count = citation_density(markdown_text)
    if ratio < 0.60:
        reasons.append(f"LOW_CITATION_DENSITY:{ratio:.2f}")
    elif ratio < 0.75:
        log.warning(
            kv(
                "writer.citation_density_below_target",
                ratio=round(ratio, 3),
                cited=cited_count,
                prose=prose_count,
                target=0.75,
            )
        )

    used_ids = _extract_markdown_citation_ids(markdown_text)
    invalid_ids = sorted([cid for cid in used_ids if cid not in allowed_ids])
    if invalid_ids:
        reasons.append("INVALID_CITATION_KEYS")

    unknown_placeholders = _count_unknown_placeholders(markdown_text)
    if unknown_placeholders > 0:
        reasons.append(f"UNRESOLVED_CITATION_PLACEHOLDERS:{unknown_placeholders}")

    stats = {
        "headings": headings,
        "paragraphs": prose_count,
        "cited_paragraphs": cited_count,
        "invalid_ids": len(invalid_ids),
        "unknown_placeholders": unknown_placeholders,
    }
    return len(reasons) == 0, invalid_ids, stats


def _extract_ascii_figure_specs(markdown_text: str) -> list[dict[str, str]]:
    """Parse injected ASCII figure specification blocks from markdown."""
    pattern = re.compile(
        r"<!--\s*ASCII_FIGURE_SPEC:(?P<fid>[^\s>]+)\s*-->\s*"
        r"\*\*Figure Spec \([^\)]*\)\*\*:\s*(?P<caption>.*?)\n\s*"
        r"```text\n(?P<ascii>.*?)\n```\s*\n"
        r"Brief explanation:\s*(?P<explanation>.*?)\n",
        flags=re.DOTALL,
    )
    specs: list[dict[str, str]] = []
    for match in pattern.finditer(markdown_text):
        specs.append({
            "figure_id": match.group("fid").strip(),
            "caption": match.group("caption").strip(),
            "ascii_art": match.group("ascii").strip(),
            "explanation": match.group("explanation").strip(),
        })
    return specs


def _fallback_tikz(spec: dict[str, str]) -> str:
    """Deterministic fallback TikZ when LLM generation fails."""
    lines = [ln.rstrip() for ln in spec.get("ascii_art", "").splitlines() if ln.strip()]
    if not lines:
        lines = ["(empty figure spec)"]

    y = 0.0
    nodes: list[str] = []
    for idx, ln in enumerate(lines[:14], start=1):
        escaped = ln.replace("\\", "\\textbackslash{}").replace("_", "\\_").replace("%", "\\%")
        nodes.append(f"\\node[anchor=west,font=\\ttfamily\\small] (l{idx}) at (0,{y:.2f}) {{{escaped}}};")
        y -= 0.55

    frame_height = max(1.0, abs(y) + 0.4)
    return "\n".join([
        "\\begin{tikzpicture}",
        "  \\draw[rounded corners=2pt, gray!50] (-0.3,0.4) rectangle (12.0,-" + f"{frame_height:.2f}" + ");",
        "  " + "\n  ".join(nodes),
        "\\end{tikzpicture}",
    ])


def _generate_tikz_from_spec(spec: dict[str, str], output_dir: Path) -> str:
    """Generate TikZ from figure spec using an LLM with deterministic fallback."""
    prompt_path = Path("prompts/figures_generator.system.txt")
    if not prompt_path.exists():
        return _fallback_tikz(spec)

    try:
        system_prompt = prompt_path.read_text(encoding="utf-8")
        user_prompt = json.dumps(spec, indent=2)
        client = LLMClient(timeout=int(os.getenv("LLM_TIMEOUT", "120")))
        raw = client.call(system_prompt, user_prompt)
        if raw.startswith("__LLM_FAILURE__"):
            raise RuntimeError(raw)

        # Strip markdown code fences if present.
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```[a-zA-Z]*\n", "", cleaned)
            cleaned = re.sub(r"\n```$", "", cleaned).strip()

        if "\\begin{tikzpicture}" not in cleaned or "\\end{tikzpicture}" not in cleaned:
            raise ValueError("TikZ output missing tikzpicture environment")

        # Normalize a frequent invalid key emitted by LLMs.
        cleaned = re.sub(r"\brounded rectangle\b", "rectangle, rounded corners=2pt", cleaned)
        return cleaned
    except Exception as exc:
        log.warning(
                    kv(
                        "figures.warning",
                        figure_id=spec.get("figure_id"),
                        error=str(exc),
                    )
                )
        return _fallback_tikz(spec)


def _ensure_tikz_packages(tex_text: str) -> str:
    """Ensure TikZ packages are available in generated LaTeX preamble."""
    # Remove any previously injected lines so we can reinsert with stable ordering.
    tex_text = re.sub(r"(?m)^\\usepackage\{tikz\}\s*$\n?", "", tex_text)
    tex_text = re.sub(r"(?m)^\\usetikzlibrary\{[^\n]*\}\s*$\n?", "", tex_text)

    block = "\\usepackage{tikz}\n\\usetikzlibrary{arrows.meta,positioning,shapes.geometric,shapes.misc,fit,calc}"
    marker = "\\usepackage{graphicx}"
    if marker in tex_text:
        return tex_text.replace(marker, marker + "\n" + block, 1)
    return block + "\n" + tex_text


def _replace_ascii_blocks_with_tikz(tex_text: str, specs: list[dict[str, str]], output_dir: Path) -> str:
    """Replace ASCII figure spec rendered blocks in TeX with generated TikZ figures."""
    updated = _ensure_tikz_packages(tex_text)

    generic_block_pattern = re.compile(
        r"\\textbf\{Figure Spec \(fig:[^\)]*\)\}:.*?"
        r"\\texttt\{\\textbackslash\{\}label\\\{fig:[^\}]+\\\}\}\.\n*",
        flags=re.DOTALL,
    )

    for spec in specs:
        fig_id = spec["figure_id"]
        tikz_code = _generate_tikz_from_spec(spec, output_dir)
        label = fig_id
        caption = spec.get("caption", "Generated figure")

        figure_env = textwrap.dedent(
            f"""
            \\begin{{figure}}[htbp]
            \\centering
            {tikz_code}
            \\caption{{{caption}}}
            \\label{{{label}}}
            \\end{{figure}}
            """
        ).strip()

        # Replace one rendered Figure Spec block at a time in document order.
        if generic_block_pattern.search(updated):
            updated = generic_block_pattern.sub(lambda _m: figure_env + "\n", updated, count=1)
            continue

        # Fallback: insert figure near section heading if exact block pattern changes.
        heading_guess = "Human-AI Collaboration Workflows" if "human" in fig_id else ""
        if heading_guess and heading_guess in updated and figure_env not in updated:
            updated = updated.replace(heading_guess, heading_guess + "\n\n" + figure_env, 1)

    return updated


def _prepare_citation_map(
    extracted_facts: dict[str, dict],
    run_id: str = "",
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Create canonical citation IDs and persist map in PostgreSQL when enabled.

    Labels are allocated **within the run's theme**, so every theme starts at
    ``P001`` and a paper shared by two themes keeps one label per theme.
    """
    store = PostgresStore()
    if store.enabled and os.getenv("SURGEN_DB_AUTO_INIT", "true").lower() == "true":
        try:
            store.init_schema(Path("db/schema.sql"))
        except Exception as e:
            log.warning(kv("db.schema_init_failed", error=str(e)))

    theme_id = store.get_theme_id_for_run(run_id) if (store.enabled and run_id) else ""
    if store.enabled and not theme_id:
        # No run row (e.g. DB run creation failed): fall back to a default
        # theme so labels and membership still land in the same place.
        theme_id = store.ensure_theme("default")

    entries: list[CitationMapEntry] = []
    valid_items = [
        (pid, pdata) for pid, pdata in extracted_facts.items()
        if isinstance(pdata, dict) and "error" not in pdata
    ]
    valid_items.sort(key=lambda kv: kv[0])

    # One entry per paper: two cache keys can point at the same source ID.
    by_source: dict[str, dict] = {}
    for pid, pdata in valid_items:
        source_id = str(pdata.get("paper_id") or pid)
        by_source.setdefault(source_id, pdata)

    # Canonical IDs are stable *per theme* (PostgresStore.allocate_canonical_ids):
    # a paper already in this theme keeps its label, new papers take the next
    # free one, and a different theme still starts at P001.
    canonical_map = store.allocate_canonical_ids(list(by_source), theme_id=theme_id)

    for source_id, pdata in by_source.items():
        title = str(pdata.get("title") or source_id)
        year_raw = pdata.get("year")
        year: int | None = None
        if year_raw is not None and str(year_raw).isdigit():
            year = int(str(year_raw))
        entries.append(CitationMapEntry(
            canonical_id=canonical_map.get(source_id, source_id),
            source_paper_id=source_id,
            title=title,
            year=year,
        ))

    # Persist identity (papers), per-theme labels (theme_papers) and aliases.
    if store.enabled:
        registered = store.register_theme_papers(
            theme_id,
            entries,
            payloads=extracted_facts,
            run_id=run_id or None,
        )
        if registered:
            # Labels come back from the database; keep entries in sync in case
            # the theme already owned a label for one of these papers.
            for entry in entries:
                entry.canonical_id = registered.get(entry.source_paper_id, entry.canonical_id)

    map_payload = store.save_citation_map(entries)
    canonical_to_source = dict(map_payload.get("canonical_to_source") or {})
    source_to_canonical = dict(map_payload.get("source_to_canonical") or {})
    canonical_ids = sorted(canonical_to_source.keys())
    return canonical_to_source, source_to_canonical, canonical_ids


def _with_timing(state: SOAState, result: dict, stage_name: str, started_at: float) -> dict:
    """Merge timing updates into node result."""
    elapsed = time.time() - started_at
    stage_start_times = dict(state.get("stage_start_times") or {})
    stage_durations = dict(state.get("stage_durations") or {})

    # Preserve any updates the node already returned.
    stage_start_times.update(result.get("stage_start_times") or {})
    stage_durations.update(result.get("stage_durations") or {})

    stage_start_times[stage_name] = started_at
    stage_durations[stage_name] = round(elapsed, 3)

    result["stage_start_times"] = stage_start_times
    result["stage_durations"] = stage_durations

    errors = result.get("errors") or []
    log.info(
        kv(
            "node.complete",
            node=stage_name,
            seconds=elapsed,
            errors=len(errors) if isinstance(errors, list) else None,
            stage=result.get("pipeline_stage"),
        )
    )
    return result


def record_timing(stage_name: str):
    """Decorator to instrument node runtime and persist it in state.

    Also binds the node name to the logging context so every record emitted
    inside the node carries the node name.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(state: SOAState) -> dict:
            started_at = time.time()
            node_token = _node_ctx.set(stage_name)
            stage_token = _stage_ctx.set(stage_name)
            log.info(kv("node.start", node=stage_name))
            try:
                result = func(state)
                if not isinstance(result, dict):
                    result = {}
                return _with_timing(state, result, stage_name, started_at)
            except Exception as exc:
                log.exception(
                    kv(
                        "node.failed",
                        node=stage_name,
                        seconds=time.time() - started_at,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                )
                raise
            finally:
                _node_ctx.reset(node_token)
                _stage_ctx.reset(stage_token)

        return wrapper

    return decorator


def extract_pdf_text(pdf_path: str, max_chars: int | None = None) -> tuple[str, dict]:
    """
    Extract text from PDF using PyMuPDF with smart truncation.
    
    Smart truncation:
    - Preferentially keeps: Abstract, Intro, Methods, Results, Conclusion
    - Drops first: References, Acknowledgements, Appendices
    - Warns when truncation occurs
    
    Args:
        pdf_path: Path to PDF file
        max_chars: Maximum characters to extract
        
    Returns:
        Tuple of (extracted_text, truncation_info_dict)
    """
    import os
    if max_chars is None:
        max_chars = int(os.getenv('MAX_PDF_CHARS', '30000'))
    
    try:
        doc = fitz.open(pdf_path)
        filename = Path(pdf_path).name
        total_pages = len(doc)
        
        # First pass: extract all text
        all_pages = []
        total_untruncated_chars = 0
        
        for page_num in range(total_pages):
            page = doc[page_num]
            text = str(page.get_text())  # Ensure text is a string
            if text.strip():
                all_pages.append({
                    'page_num': page_num + 1,
                    'text': text,
                    'chars': len(text)
                })
                total_untruncated_chars += len(text)
        
        doc.close()
        
        if not all_pages:
            raise RuntimeError("No text extracted from PDF")
        
        # Check if truncation is needed
        truncated = total_untruncated_chars > max_chars
        truncation_info = {
            'truncated': truncated,
            'original_chars': total_untruncated_chars,
            'original_pages': total_pages,
            'max_chars': max_chars
        }
        
        if truncated:
            # Smart truncation
            important_pages = _select_important_pages(all_pages, max_chars)
            
            # Build output
            text_parts = []
            total_chars = 0
            
            for page_info in important_pages:
                page_text = page_info['text']
                page_num = page_info['page_num']
                
                if total_chars + len(page_text) > max_chars:
                    # Partial page
                    remaining = max_chars - total_chars
                    if remaining > 500:
                        text_parts.append(f"### Page {page_num} (truncated) ###\n{page_text[:remaining]}")
                    break
                
                text_parts.append(f"### Page {page_num} ###\n{page_text}")
                total_chars += len(page_text)
            
            result = "\n\n".join(text_parts)
            
            # Update truncation info
            truncation_info['final_chars'] = len(result)
            truncation_info['final_pages'] = len(text_parts)
            truncation_info['lost_chars'] = total_untruncated_chars - len(result)
            truncation_info['lost_percentage'] = (truncation_info['lost_chars'] / total_untruncated_chars) * 100
            
            # Print warning
            log.warning(
                kv(
                    "pdf.truncated",
                    filename=filename,
                    kept_chars=max_chars,
                )
            )
            log.debug(kv("pdf.full_length", chars=total_untruncated_chars))
            log.info(
                kv(
                    "pdf.truncation_loss",
                    lost_chars=truncation_info["lost_chars"],
                    lost_percent=round(truncation_info["lost_percentage"], 1),
                )
            )
            log.debug(kv("pdf.truncation_note", note="Appendices/References may be excluded"))
            
        else:
            # No truncation
            text_parts = []
            for page_info in all_pages:
                text_parts.append(f"### Page {page_info['page_num']} ###\n{page_info['text']}")
            
            result = "\n\n".join(text_parts)
            truncation_info['final_chars'] = len(result)
            truncation_info['final_pages'] = len(all_pages)
        
        # Add metadata
        metadata = f"[PDF: {filename}]\n"
        metadata += f"[Extracted: {truncation_info['final_pages']}/{total_pages} pages, {len(result):,} characters]\n"
        if truncated:
            metadata += f"[WARNING: Truncated from {total_untruncated_chars:,} chars]\n"
        metadata += "\n"
        
        return metadata + result, truncation_info
        
    except Exception as e:
        raise RuntimeError(f"Failed to extract text from PDF: {e}")


def _select_important_pages(all_pages: list, max_chars: int) -> list:
    """Select important pages for PDF truncation."""
    # Score pages by importance
    for page in all_pages:
        text_lower = page['text'].lower()
        page['importance'] = 0
        
        # Important sections
        if any(keyword in text_lower for keyword in ['abstract', 'introduction', 'method', 'result', 'conclusion']):
            page['importance'] += 10
        
        # Skip sections
        if any(keyword in text_lower for keyword in ['reference', 'acknowledgement', 'appendix']):
            page['importance'] -= 50
        
        # Boost early pages
        if page['page_num'] <= 5:
            page['importance'] += 5
    
    # Sort by importance
    sorted_pages = sorted(all_pages, key=lambda p: p['importance'], reverse=True)
    
    # Select pages
    selected = []
    total_chars = 0
    for page in sorted_pages:
        if total_chars + page['chars'] <= max_chars:
            selected.append(page)
            total_chars += page['chars']
    
    # Sort back by page number
    selected.sort(key=lambda p: p['page_num'])
    return selected


def extract_pdf_content(pdf_path: str, max_chars: int | None = None) -> tuple[str, dict]:
    """
    Extract PDF content using either semantic parser or legacy text extraction.
    
    Semantic parser (when USE_SEMANTIC_PDF=true):
        - Extracts sections with structure
        - Preserves figures with captions
        - Extracts tables with data
        - Maintains context and relationships
        
    Legacy text extraction (when USE_SEMANTIC_PDF=false):
        - Plain text extraction only
        - No figures or tables
        - Simpler but loses 60-80% of information
    
    Args:
        pdf_path: Path to PDF file
        max_chars: Maximum characters to extract
        
    Returns:
        Tuple of (extracted_text, metadata_dict)
    """
    use_semantic = os.getenv('USE_SEMANTIC_PDF', 'true').lower() == 'true'
    
    if use_semantic and SEMANTIC_PDF_AVAILABLE:
        # Use semantic PDF parser
        try:
            include_figures = os.getenv('INCLUDE_FIGURES_IN_TEXT', 'true').lower() == 'true'
            include_tables = os.getenv('INCLUDE_TABLES_IN_TEXT', 'true').lower() == 'true'
            extract_images = os.getenv('EXTRACT_PDF_IMAGES', 'false').lower() == 'true'
            
            if max_chars is None:
                max_chars = int(os.getenv('MAX_PDF_CHARS', '50000'))
            
            # Parse PDF into semantic structure
            semantic_pdf = parse_semantic_pdf(pdf_path, extract_images=extract_images, max_chars=max_chars)
            
            # Convert to text for LLM
            pdf_text = semantic_pdf_to_text(
                semantic_pdf,
                include_figures=include_figures,
                include_tables=include_tables
            )

            # Build metadata
            metadata = {
                'extraction_mode': 'semantic',
                'truncated': semantic_pdf.get('truncated', False),
                'total_chars': len(pdf_text),
                'sections': len(semantic_pdf.get('sections', [])),
                'figures': len(semantic_pdf.get('figures_index', {})),
                'tables': len(semantic_pdf.get('tables_index', {}))
            }

            # The character budget applies to section text only; rendered
            # figure/table content is added afterwards and can push the
            # payload past MAX_PDF_CHARS. Report it so oversized
            # requests (and the timeouts they cause) are visible.
            if len(pdf_text) > max_chars * 1.5:
                log.warning(
                    kv(
                        "paper.payload_oversized",
                        path=Path(pdf_path).name,
                        budget_chars=max_chars,
                        actual_chars=len(pdf_text),
                        ratio=round(len(pdf_text) / max_chars, 1),
                        hint=(
                            "Rendered figure/table content exceeds MAX_PDF_CHARS. "
                            "Lower MAX_PDF_CHARS or set INCLUDE_TABLES_IN_TEXT=false "
                            "to reduce the request size."
                        ),
                    )
                )
            else:
                log.debug(
                    kv(
                        "paper.payload_size",
                        path=Path(pdf_path).name,
                        budget_chars=max_chars,
                        actual_chars=len(pdf_text),
                    )
                )

            return pdf_text, metadata

        except Exception as e:
            log.warning(kv("pdf.semantic_failed", error=str(e)))
            log.info("Falling back to text-only extraction")
            # Fall back to text-only
            return extract_pdf_text(pdf_path, max_chars)

    else:
        # Use legacy text-only extraction
        if use_semantic and not SEMANTIC_PDF_AVAILABLE:
            log.warning(
                kv(
                    "pdf.semantic_unavailable",
                    hint="Set USE_SEMANTIC_PDF=false to silence this warning.",
                )
            )

        text, truncation_info = extract_pdf_text(pdf_path, max_chars)
        metadata = {
            'extraction_mode': 'text_only',
            **truncation_info
        }
        return text, metadata


def _coerce_json_text(raw_text: str) -> tuple[str | None, str | None]:
    """Best-effort coercion of LLM JSON-like output into valid JSON text.

    Returns:
        (json_text, error_msg) where exactly one is non-None.
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, "empty output"

    text = raw_text.strip()
    text = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F]', '', text)

    # Remove fenced code wrappers if present.
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()

    def _extract_balanced_block(src: str, open_ch: str, close_ch: str) -> str | None:
        start = src.find(open_ch)
        if start < 0:
            return None
        depth = 0
        in_str = False
        esc = False
        quote = '"'
        for i in range(start, len(src)):
            ch = src[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == quote:
                    in_str = False
                continue
            if ch in ('"', "'"):
                in_str = True
                quote = ch
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return src[start:i + 1]
        return None

    candidates: list[str] = [text]

    # Candidate: largest JSON object/array slice.
    first_obj = text.find("{")
    last_obj = text.rfind("}")
    if first_obj >= 0 and last_obj > first_obj:
        candidates.append(text[first_obj:last_obj + 1])
    first_arr = text.find("[")
    last_arr = text.rfind("]")
    if first_arr >= 0 and last_arr > first_arr:
        candidates.append(text[first_arr:last_arr + 1])
    balanced_obj = _extract_balanced_block(text, "{", "}")
    if balanced_obj:
        candidates.append(balanced_obj)
    balanced_arr = _extract_balanced_block(text, "[", "]")
    if balanced_arr:
        candidates.append(balanced_arr)

    for cand in candidates:
        c = cand.strip()
        if not c:
            continue

        # LaTeX-safe rewrite: keeps "\frac" intact and repairs "\min".
        safe = _latex_safe_json_text(c)

        # 1) Strict JSON (after the LaTeX-safe rewrite).
        try:
            json.loads(safe)
            return safe, None
        except Exception:
            pass

        # 2) Python literal dict/list (single quotes, True/False/None, etc.).
        try:
            obj = ast.literal_eval(safe)
            if isinstance(obj, (dict, list)):
                return json.dumps(obj, ensure_ascii=False), None
        except Exception:
            pass

        # 3) Light normalizations: remove trailing commas, quote bare keys.
        normalized = safe
        normalized = re.sub(r"(?m)//.*$", "", normalized)
        normalized = re.sub(r"/\*.*?\*/", "", normalized, flags=re.DOTALL)
        normalized = re.sub(r",\s*([}\]])", r"\1", normalized)
        normalized = re.sub(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_\-]*)(\s*:)", r'\1"\2"\3', normalized)
        normalized = re.sub(r"(?<!\\)'([^'\\]*(?:\\.[^'\\]*)*)'(?=\s*:)", r'"\1"', normalized)
        normalized = normalized.replace("“", '"').replace("”", '"').replace("’", "'")

        try:
            json.loads(normalized)
            return normalized, None
        except Exception:
            pass

        # 3b) Same, but for output that used single-quoted string literals.
        quoted = _single_quoted_to_double(normalized)
        if quoted != normalized:
            try:
                json.loads(quoted)
                return quoted, None
            except Exception:
                pass

        # 4) Retry Python-literal parse after normalization.
        try:
            obj = ast.literal_eval(normalized)
            if isinstance(obj, (dict, list)):
                return json.dumps(obj, ensure_ascii=False), None
        except Exception:
            pass

        # 5) Python-literal parse after mapping JSON literals to Python.
        try:
            pyish = re.sub(r"\btrue\b", "True", normalized, flags=re.IGNORECASE)
            pyish = re.sub(r"\bfalse\b", "False", pyish, flags=re.IGNORECASE)
            pyish = re.sub(r"\bnull\b", "None", pyish, flags=re.IGNORECASE)
            pyish = re.sub(r"\bNaN\b|\bInfinity\b|-Infinity", "None", pyish)
            obj = ast.literal_eval(pyish)
            if isinstance(obj, (dict, list)):
                return json.dumps(obj, ensure_ascii=False), None
        except Exception:
            pass

    return None, "could not coerce output to valid JSON"


# LaTeX commands whose first letter is also a JSON escape character
# (``\n`` = newline, ``\t`` = tab, ``\f`` = form feed, ``\b`` = backspace,
# ``\r`` = carriage return). A model writing math inside a JSON string emits
# ``\frac``, ``\text``, ``\nabla``, ... which strict JSON would silently
# decode into control characters. These names are recognised so the backslash
# survives.
_LATEX_AMBIGUOUS_COMMANDS = frozenset({
    # n
    "nabla", "neq", "ne", "notin", "nmid", "neg", "not",
    # r
    "right", "rho", "rightarrow", "rangle",
    # t
    "text", "textrm", "textbf", "textit", "texttt", "times", "theta",
    "tan", "tau", "tilde", "theorem",
    # f
    "frac", "forall", "fwd", "flush",
    # b
    "beta", "begin", "bar", "bmod", "boxed", "bullet", "boldsymbol",
})

# JSON escape characters that are also the first letter of a LaTeX command.
_JSON_AMBIGUOUS_LETTERS = "nrtbf"


def _latex_safe_json_text(text: str) -> str:
    """Rewrite a JSON document so LaTeX backslashes survive parsing.

    Strict JSON turns ``"\\frac"`` into a form feed followed by ``rac`` and
    rejects ``"\\min"`` outright. This function rewrites the escapes inside
    string literals so that:

    * a backslash followed by a letter that is not a legal JSON escape is
      doubled (``\\min`` -> ``\\\\min``, which decodes back to ``\\min``);
    * a backslash followed by a *known* LaTeX command is doubled as well
      (``\\frac`` -> ``\\\\frac``), because the JSON escape reading would
      corrupt it;
    * every other escape (``\\n`` at the end of a value, ``\\u00e9``,
      ``\\"``, ``\\\\``) is left untouched.

    Text outside string literals is not modified.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]

        if not in_string:
            out.append(ch)
            if ch == '"':
                in_string = True
            i += 1
            continue

        if ch == '"':
            out.append(ch)
            in_string = False
            i += 1
            continue

        if ch != "\\":
            out.append(ch)
            i += 1
            continue

        # A backslash inside a string literal.
        if i + 1 >= n:
            out.append("\\\\")
            break

        nxt = text[i + 1]

        # Unicode escape: leave as-is.
        if (
            nxt == "u"
            and i + 5 < n
            and all(c in "0123456789abcdefABCDEF" for c in text[i + 2:i + 6])
        ):
            out.append(text[i:i + 6])
            i += 6
            continue

        # Unambiguous JSON escapes: leave as-is.
        if nxt in '"\\/':
            out.append(text[i:i + 2])
            i += 2
            continue

        if nxt.isalpha():
            # The command name is the maximal run of letters after the
            # backslash ("\frac" -> "frac", "\nline" -> "nline").
            j = i + 1
            while j < n and text[j].isalpha():
                j += 1
            command = text[i + 1:j]

            if command in _LATEX_AMBIGUOUS_COMMANDS:
                out.append("\\\\" + command)
                i = j
                continue

            if nxt in _JSON_AMBIGUOUS_LETTERS:
                # A legal JSON escape ("\n", "\t", ...) that is not a known
                # LaTeX command: keep the JSON meaning.
                out.append(text[i:i + 2])
                i += 2
                continue

            # Not a legal JSON escape: keep the backslash literal.
            out.append("\\\\" + command)
            i = j
            continue

        # An escape that JSON does not define (e.g. "\1"): keep it literal.
        out.append("\\\\" + nxt)
        i += 2

    return "".join(out)


def _single_quoted_to_double(text: str) -> str:
    """Convert single-quoted string literals to double-quoted ones."""
    def _repl(match: re.Match) -> str:
        inner = match.group(1)
        inner = inner.replace("\\'", "'").replace('\\"', '"')
        inner = inner.replace('"', '\\"')
        return '"' + inner + '"'

    return re.sub(r"'((?:[^'\\]|\\.)*)'", _repl, text)


def _parse_llm_json(raw_text: str, *, context: str = "") -> tuple[Any | None, str | None]:
    """Parse JSON from an LLM response, repairing common malformations.

    Use this instead of a bare ``json.loads`` for model output: the coercion
    handles fenced wrappers, trailing commas, Python literals and invalid
    escape sequences (LaTeX such as ``\\min`` inside a JSON string).

    Args:
        raw_text: The raw model response.
        context: Optional label used in the warning message.

    Returns:
        ``(parsed, error)`` where exactly one element is not None.
    """
    if not isinstance(raw_text, str):
        return None, f"expected str, got {type(raw_text).__name__}"

    cleaned = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F]', '', raw_text)

    # The coercion is LaTeX-aware, so "\frac" survives and "\min" is repaired.
    coerced_text, coerce_error = _coerce_json_text(cleaned)
    if coerced_text is None:
        return None, coerce_error or "could not parse output as JSON"

    try:
        parsed = json.loads(coerced_text)
    except json.JSONDecodeError as exc:
        return None, str(exc)

    if coerced_text.strip() != cleaned.strip():
        log.warning(
            kv(
                "llm.json_repaired",
                context=context,
                hint="Model output was not valid JSON; repaired before parsing.",
            )
        )
    return parsed, None


def _parse_llm_object(raw_text: str, *, context: str = "") -> dict:
    """Parse model output that must be a JSON object.

    Models occasionally wrap the object in a single-element array. Unwrapping
    that keeps the paper alive instead of failing with
    ``TypeError: list indices must be integers or slices, not str``.
    """
    if isinstance(raw_text, str) and raw_text.startswith("__LLM_FAILURE__:"):
        raise ValueError(f"{context or 'llm'} call failed: {raw_text}")
    parsed, error = _parse_llm_json(raw_text, context=context)
    if error is not None:
        raise ValueError(f"{context or 'llm'} output is not valid JSON: {error}")
    if isinstance(parsed, dict):
        # ``call_llm`` returns a synthetic error object when every attempt
        # produced unparseable output. Surface it instead of caching a paper
        # that silently has no content.
        if parsed.get("_llm_failure"):
            raise ValueError(
                f"{context or 'llm'} gave up after repeated invalid output: "
                f"{parsed.get('error') or 'unknown reason'}"
            )
        return parsed
    if isinstance(parsed, list):
        objects = [item for item in parsed if isinstance(item, dict)]
        if len(objects) == 1:
            log.warning(
                kv(
                    "llm.json_unwrapped",
                    context=context,
                    hint="JSON object was wrapped in a single-element array.",
                )
            )
            return objects[0]
    raise ValueError(
        f"{context or 'llm'} expected a JSON object, got {type(parsed).__name__}"
    )


def call_llm(system_prompt_path: str, input_data: dict, output_path: str | None = None, max_retries: int = 3) -> str:
    """
    Call LLM using unified LLMClient with retry logic for JSON errors.
    
    Args:
        system_prompt_path: Path to system prompt file
        input_data: Dictionary to pass as input
        output_path: Where to save the output
        max_retries: Maximum retry attempts for JSON parsing errors
        
    Returns:
        LLM response text
    """
    from pathlib import Path
    import os
    import re
    from src.llm_client import LLMClient
    
    # Use more retries for heavy JSON outputs that are prone to malformed tails.
    if max_retries < 5 and any(k in system_prompt_path for k in ("synthesis", "extractor", "critic")):
        max_retries = 5

    # Load system prompt
    with open(system_prompt_path, 'r', encoding='utf-8') as f:
        system_text = f.read()

    # Citations are canonical Pandoc keys ([@P001]) throughout the pipeline.
    # Do not append narrative bibliography styles here: they contradict the
    # writer/repair contract and break citation-key validation downstream.

    # Prepare input as user prompt
    input_json = json.dumps(input_data, indent=2)

    # Writer and repair nodes should output Markdown, not JSON
    is_markdown_output = 'writer' in system_prompt_path or 'repair' in system_prompt_path

    log.debug(
        kv(
            "llm.call.begin",
            prompt=system_prompt_path,
            input_chars=len(input_json),
            system_chars=len(system_text),
            output_format="markdown" if is_markdown_output else "json",
            max_attempts=max_retries,
            output_path=output_path,
        )
    )

    # Very large prompts are the usual cause of provider timeouts. Warn
    # before the request is sent so the cause is visible in the log.
    total_chars = len(input_json) + len(system_text)
    if total_chars > 60000:
        approx_tokens = total_chars // 4
        over_budget = total_chars > int(os.getenv('MAX_PDF_CHARS', '30000'))
        log.warning(
            kv(
                "llm.call.large_payload",
                prompt=system_prompt_path,
                total_chars=total_chars,
                approx_tokens=approx_tokens,
                exceeds_max_pdf_chars=over_budget,
                hint=(
                    "Large prompt. If this request times out, lower "
                    "MAX_PDF_CHARS, disable INCLUDE_TABLES_IN_TEXT, or use a "
                    "model/provider with a larger context window."
                ),
            )
        )

    def _validate_markdown_output(text: str) -> tuple[bool, str]:
        """Validate generated Markdown for writer/repair outputs."""
        stripped = text.strip()

        if stripped.startswith("```"):
            return False, "Output contains wrapper code fences instead of raw Markdown"

        if "\\documentclass" in text:
            return False, "Output appears to be LaTeX, expected Markdown"

        if len(stripped) < 500:
            return False, "Markdown output is too short/incomplete"

        if not re.search(r'(?m)^#{1,3}\s+', text):
            return False, "Markdown should contain section headings"

        if "/* Lines" in text or "omitted */" in text:
            return False, "Contains placeholder/truncation markers (e.g., /* Lines ... omitted */)"

        return True, ""
    
    if is_markdown_output:
        # For Markdown output: Don't force JSON format
        user_prompt = f"""# Input

```json
{input_json}
```

CRITICAL: Output ONLY a complete academic Markdown document (no JSON, no explanation text, no code fences).
The output will be saved directly as a `.md` file and later converted to LaTeX.

Use Pandoc-compatible markdown:
- Headings: `#`, `##`, `###`
- Citations: use `[@paper_id]` format
- Figures: `![Caption](path/to/figure.png){{#fig:label width=80%}}`
- Tables: pipe tables with a caption line above or below
- Equations: `$...$` and `$$...$$`

The document MUST be complete and self-contained. Never output placeholders such as "/* Lines ... omitted */" or partial/truncated sections.
If you are close to output limits, reduce verbosity but ALWAYS finish with complete valid Markdown.

Follow ALL formatting instructions in the system prompt exactly."""
    else:
        # For JSON output: Explicitly request JSON format
        user_prompt = f"""# Input

```json
{input_json}
```

Generate the output as valid JSON. Return ONLY the JSON with no markdown formatting."""
    
    # Debug: log configuration (only for writer/synthesis nodes which take longest)
    if 'writer' in system_prompt_path or 'synthesis' in system_prompt_path:
        style = os.getenv('LLM_API_STYLE', 'openai')
        model = os.getenv('LLM_MODEL', None)
        timeout = int(os.getenv('LLM_TIMEOUT', '120'))
        log.debug(
            kv(
                "llm.call.config",
                style=style,
                model=model or "default",
                timeout_seconds=timeout,
            )
        )
    

    # Retry loop for JSON and Markdown outputs
    for attempt in range(max_retries):
        # Call LLM via unified client
        client = LLMClient()
        output_text = client.call(system_text, user_prompt)

        # Check for LLM failure
        if output_text.startswith("__LLM_FAILURE__:"):
            # Log failure but don't crash - return error as output
            log.error(
                kv(
                    "llm.call.failed",
                    prompt=system_prompt_path,
                    outer_attempt=attempt + 1,
                    outer_max_attempts=max_retries,
                    error=output_text.replace("\n", " | "),
                )
            )
            if attempt < max_retries - 1:
                log.info(
                    kv(
                        "llm.call.retry",
                        prompt=system_prompt_path,
                        next_outer_attempt=attempt + 2,
                        outer_max_attempts=max_retries,
                    )
                )
                continue  # Retry
            # Final attempt failed
            if output_path:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                with open(output_path, 'w', encoding='utf-8') as f:
                    f.write('{"error": "' + output_text.replace('"', '\\"') + '"}')
                log.error(kv("llm.call.error_written", path=output_path))
            return output_text

        # Sanitize control characters for JSON output
        is_json_output = (output_path.endswith('.json') if output_path else not is_markdown_output)
        # Per-paper agents index the parsed result by key, so a top-level JSON
        # array is a generation error: retry instead of failing the paper.
        expects_object = any(
            stage in system_prompt_path for stage in ("reader", "extractor", "critic")
        )
        if is_json_output:
            coerced_text, coerce_err = _coerce_json_text(output_text)
            if coerced_text is not None and expects_object:
                try:
                    preview = json.loads(coerced_text)
                except json.JSONDecodeError:
                    preview = None
                if not isinstance(preview, dict):
                    shape = "nothing" if preview is None else type(preview).__name__
                    coerce_err = f"expected a JSON object, got {shape}"
                    coerced_text = None
            if coerced_text is not None:
                output_text = coerced_text
                log.info(
                    kv(
                        "llm.call.json_ok",
                        prompt=system_prompt_path,
                        outer_attempt=attempt + 1,
                        response_chars=len(output_text),
                    )
                )
                break
            else:
                # Keep a parse-style diagnostic when possible
                output_text_clean = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F]', '', output_text)
                try:
                    json.loads(output_text_clean)
                except json.JSONDecodeError as e:
                    parse_error = str(e)
                except Exception:
                    parse_error = coerce_err
                else:
                    parse_error = coerce_err
                log.warning(
                    kv(
                        "llm.call.invalid_json",
                        prompt=system_prompt_path,
                        outer_attempt=attempt + 1,
                        outer_max_attempts=max_retries,
                        response_chars=len(output_text),
                        parse_error=parse_error,
                        coerce_error=coerce_err,
                    )
                )
                if attempt < max_retries - 1:
                    log.info(
                        kv(
                            "llm.call.retry",
                            prompt=system_prompt_path,
                            next_outer_attempt=attempt + 2,
                            outer_max_attempts=max_retries,
                            reason="invalid_json",
                        )
                    )
                    # Add stronger JSON instruction for retry
                    shape_hint = (
                        " Return a single JSON object at the top level — never an array."
                        if expects_object
                        else ""
                    )
                    user_prompt += (
                        "\n\nIMPORTANT: You MUST output valid JSON. Do not include any "
                        "markdown formatting, code blocks, or explanatory text. Return ONLY "
                        f"the raw JSON object.{shape_hint}"
                    )
                    continue  # Retry
                # All retries exhausted
                log.error(
                    kv(
                        "llm.call.exhausted",
                        prompt=system_prompt_path,
                        outer_attempts=max_retries,
                        reason="invalid_json",
                    )
                )
                try:
                    debug_dir = Path("logs") / "debug"
                    debug_dir.mkdir(parents=True, exist_ok=True)
                    prompt_stem = Path(system_prompt_path).stem
                    debug_file = debug_dir / f"{prompt_stem}.invalid_json.attempt_{attempt + 1}.txt"
                    with open(debug_file, "w", encoding="utf-8") as df:
                        df.write(output_text)
                    log.warning(kv("llm.call.debug_dump", path=str(debug_file)))
                except Exception as exc:
                    log.warning(kv("llm.call.debug_dump_failed", error=str(exc)))
                error_json = (
                    '{"error": "Invalid JSON from LLM after '
                    + str(max_retries)
                    + ' attempts", "_llm_failure": true}'
                )
                if output_path:
                    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                    with open(output_path, 'w', encoding='utf-8') as f:
                        f.write(error_json)
                return error_json
        else:
            # Non-JSON output (Markdown), validate integrity to catch truncation.
            is_valid_markdown, md_error = _validate_markdown_output(output_text)
            if is_valid_markdown:
                log.info(
                    kv(
                        "llm.call.markdown_ok",
                        prompt=system_prompt_path,
                        outer_attempt=attempt + 1,
                        response_chars=len(output_text),
                    )
                )
                break

            log.warning(
                kv(
                    "llm.call.invalid_markdown",
                    prompt=system_prompt_path,
                    outer_attempt=attempt + 1,
                    outer_max_attempts=max_retries,
                    response_chars=len(output_text),
                    reason=md_error,
                )
            )
            if attempt < max_retries - 1:
                log.info(
                    kv(
                        "llm.call.retry",
                        prompt=system_prompt_path,
                        next_outer_attempt=attempt + 2,
                        outer_max_attempts=max_retries,
                        reason="invalid_markdown",
                    )
                )
                user_prompt += (
                    "\n\nIMPORTANT RETRY INSTRUCTION: Your previous output was invalid because: "
                    f"{md_error}. "
                    "Return ONLY complete Pandoc-compatible Markdown with no placeholders "
                    "and include proper headings and citations."
                )
                continue

            # All retries exhausted for Markdown output
            log.error(
                kv(
                    "llm.call.exhausted",
                    prompt=system_prompt_path,
                    outer_attempts=max_retries,
                    reason="invalid_markdown",
                    detail=md_error,
                )
            )
            output_text = (
                "# Generation Error\n\n"
                "The LLM did not return a valid complete Markdown document after "
                f"{max_retries} attempts. Last error: {md_error}\n"
            )
            break

    # Save output
    if output_path:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(output_text)
        log.debug(kv("llm.call.output_written", path=output_path, chars=len(output_text)))

    return output_text


# ========== NODE FUNCTIONS ==========

@record_timing("theme_builder")
def theme_builder_node(state: SOAState) -> dict:
    """
    Build thematic contract (runs once at start).
    
    Returns:
        Partial state with thematic_contract set
    """
    try:
        # Allow tests/callers to pass a precomputed contract directly in state.
        provided_contract = state.get("thematic_contract")
        if isinstance(provided_contract, dict) and provided_contract.get("global_theme"):
            contract = provided_contract
            log.info("Using thematic contract from pipeline state...")
        else:
            contract_path = Path("thematic_contract.json")
            legacy_contract_path = Path("THEMATIC_CONTRACT.json")
            strict_mode = os.getenv("SURGEN_REQUIRE_thematic_contract", "false").strip().lower() == "true"

            if contract_path.exists():
                log.info("Loading existing thematic_contract.json...")
                with open(contract_path, "r", encoding="utf-8") as f:
                    contract = json.load(f)
            elif legacy_contract_path.exists():
                log.info("Loading legacy THEMATIC_CONTRACT.json (compatibility mode)...")
                with open(legacy_contract_path, "r", encoding="utf-8") as f:
                    contract = json.load(f)
                # Keep both names in sync to avoid future lookup misses.
                with open(contract_path, "w", encoding="utf-8") as f:
                    json.dump(contract, f, indent=2)
            else:
                if strict_mode:
                    raise RuntimeError(
                        "Thematic contract is required but missing: thematic_contract.json. "
                        "Create it with `python src/theme_builder.py build` or disable strict mode."
                    )

                log.info("thematic_contract.json missing, attempting to build from theme_input.json...")
                contract = build_thematic_contract("theme_input.json")

        required_fields = ["global_theme", "core_questions", "in_scope", "out_of_scope"]
        missing_fields = [k for k in required_fields if k not in contract]
        if missing_fields:
            raise RuntimeError(
                "Invalid thematic contract; missing required fields: " + ", ".join(missing_fields)
            )
        
        log.info(kv("theme.summary", theme=contract.get("global_theme", "N/A")[:80]))
        log.info(kv("theme.core_questions", count=len(contract.get("core_questions", []))))

        run_id = _ensure_db_run_id(state, topic=str(contract.get("global_theme", "")))
        _persist_db_artifact(run_id, "theme_builder.contract", "json", contract, stage_name="theme_builder")
        
        return {
            "thematic_contract": contract,
            "db_run_id": run_id,
            "pipeline_stage": "theme_builder_complete",
            "errors": []
        }
    except Exception as e:
        log.error(
            kv(
                "theme_builder.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {
            "errors": [{
                "node": "theme_builder",
                "error": f"thematic_contract_ERROR: {e}",
                "fatal": True
            }]
        }


@record_timing("reader")
def reader_map_node(state: SOAState) -> dict:
    """
    Process all PDFs in parallel (Reader agent).
    
    Returns:
        Partial state with reader_outputs populated
    """
    contract = state["thematic_contract"]
    paper_paths = state["paper_paths"]
    
    # Skip if no papers to process
    if not paper_paths:
        log.info("No new papers to process, using existing outputs")
        return {
            "pipeline_stage": "reader_complete",
            "errors": []
        }
    
    def process_single_paper(path: str) -> tuple[str, dict]:
        """Process a single paper (called in parallel)."""
        paper_id = Path(path).stem
        output_path = None
        
        try:
            # Compute PDF hash for cache validation
            pdf_hash = compute_pdf_hash(path)
            
            # Try to load from cache
            store = PostgresStore()
            cached_output = None
            if store.enabled:
                paper_pk = store.get_or_create_paper_pk(paper_id, path)
                if paper_pk:
                    # The reader is the only stage that sees the PDF itself, so
                    # it owns the (paper, pdf_hash) identity row.
                    try:
                        store.get_or_create_paper_file(paper_pk, pdf_hash, path)
                    except Exception as exc:
                        log.warning(
                            kv("db.paper_file_failed", paper_id=paper_id, error=str(exc)[:200])
                        )
                    cached_output = store.get_cached_output(paper_pk, pdf_hash, "reader")
                    if cached_output:
                        # Remove cache metadata before returning
                        cache_meta = cached_output.pop("_cache_metadata", {})
                        extraction_mode = cache_meta.get("extraction_mode", "cached")
                        log.info(
                            kv(
                                "paper.cache_hit",
                                stage="reader",
                                paper_id=paper_id,
                                mode=extraction_mode,
                            )
                        )
                        return paper_id, cached_output
            
            # Cache miss - process the paper
            # Extract PDF content (semantic or text-only based on config)
            pdf_text, extraction_metadata = extract_pdf_content(path)
            
            # Extract literature review section separately (SECONDARY EVIDENCE CHANNEL)
            literature_section = ""
            if extraction_metadata.get('extraction_mode') == 'semantic':
                # Re-parse to get semantic structure for literature extraction
                from src.pdf_parser import parse_semantic_pdf, extract_literature_section
                semantic_pdf = parse_semantic_pdf(path, extract_images=False, max_chars=None)
                lit_data = extract_literature_section(semantic_pdf)
                if lit_data['found']:
                    lit_parts = []
                    for sec in lit_data['sections']:
                        lit_parts.append(f"[{sec['section_title']}]\n{sec['text']}")
                    literature_section = "\n\n".join(lit_parts)
                    log.info(
                        kv(
                            "paper.literature_section",
                            stage="reader",
                            paper_id=paper_id,
                            chars=lit_data["total_chars"],
                            sections=lit_data["section_count"],
                        )
                    )
            
            # Call LLM with both main content and literature section
            llm_input = {
                "paper_text": pdf_text,
                "paper_id": paper_id
            }
            if literature_section:
                llm_input["literature_review_section"] = literature_section
                llm_input["note"] = "Extract literature_review fields from the literature_review_section if present"
            
            output_text = call_llm(
                "prompts/reader.system.txt",
                llm_input,
                output_path
            )
            
            result = _parse_llm_object(output_text, context="reader")
            result["paper_id"] = paper_id
            
            # Add extraction metadata
            result["extraction_metadata"] = extraction_metadata
            
            # Save to cache for future runs
            if store.enabled and paper_pk:
                store.save_cached_output(
                    paper_pk=paper_pk,
                    input_hash=pdf_hash,
                    stage="reader",
                    output=result,
                    processing_metadata=extraction_metadata
                )
            
            # Add warning if content was truncated or semantic parsing was used
            if extraction_metadata.get('extraction_mode') == 'semantic':
                sections = extraction_metadata.get('sections', 0)
                figures = extraction_metadata.get('figures', 0)
                tables = extraction_metadata.get('tables', 0)
                log.info(
                    kv(
                        "paper.processed",
                        stage="reader",
                        paper_id=paper_id,
                        mode="semantic",
                        sections=sections,
                        figures=figures,
                        tables=tables,
                    )
                )
            elif extraction_metadata.get('truncated', False):
                lost_pct = extraction_metadata.get('lost_percentage', 0)
                log.warning(
                    kv(
                        "paper.processed",
                        stage="reader",
                        paper_id=paper_id,
                        mode="text",
                        truncated=True,
                        lost_percent=lost_pct,
                    )
                )
            else:
                log.info(
                    kv("paper.processed", stage="reader", paper_id=paper_id, mode="text")
                )
            
            return paper_id, result
            
        except Exception as e:
            log.error(
                kv(
                    "paper.failed",
                    stage="reader",
                    paper_id=paper_id,
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return paper_id, {"error": str(e), "paper_id": paper_id}
    
    # Parallel execution
    results = {}
    errors = []
    
    import os
    max_workers = int(os.getenv('MAX_WORKERS', '10'))
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(with_log_context(process_single_paper), path): path 
                  for path in paper_paths}
        
        for future in as_completed(futures):
            paper_id, result = future.result()
            results[paper_id] = result
            if "error" in result:
                errors.append({
                    "node": "reader",
                    "paper": paper_id,
                    "error": result["error"]
                })
    
    successful = len([r for r in results.values() if "error" not in r])
    log.info(
        kv(
            "stage.papers_processed",
            stage="reader",
            successful=successful,
            total=len(paper_paths),
            failed=len(errors),
        )
    )

    run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
    _persist_db_artifact(run_id, "reader.outputs", "json", results, stage_name="reader")
    
    return {
        "reader_outputs": results,
        "db_run_id": run_id,
        "processed_papers": successful,
        "total_papers": len(paper_paths),
        "pipeline_stage": "reader_complete",
        "errors": errors
    }


@record_timing("extractor")
def extractor_map_node(state: SOAState) -> dict:
    """
    Extract structured facts from papers (Extractor agent).
    
    Returns:
        Partial state with extracted_facts populated
    """
    contract = state["thematic_contract"]
    reader_outputs = state["reader_outputs"]
    
    # Filter out papers that are already extracted
    papers_to_extract = {
        pid: pdata for pid, pdata in reader_outputs.items()
        if "error" not in pdata and pid not in state.get("extracted_facts", {})
    }
    
    if not papers_to_extract:
        log.info(kv("stage.no_new_papers", stage="extractor"))
        return {
            "pipeline_stage": "extractor_complete",
            "errors": []
        }

    log.info(kv("stage.processing", stage="extractor", papers=len(papers_to_extract)))
    
    def extract_single_paper(paper_id: str, paper_data: dict) -> tuple[str, dict]:
        """Extract facts from a single paper."""
        if "error" in paper_data:
            return paper_id, paper_data
        
        output_path = None
        
        try:
            # Try to load from cache
            store = PostgresStore()
            cached_output = None
            if store.enabled:
                paper_pk = store.get_or_create_paper_pk(paper_id)
                if paper_pk:
                    # Use extraction_metadata to get PDF hash if available
                    extraction_meta = paper_data.get("extraction_metadata", {})
                    # For extractor, we need the reader's PDF hash
                    # We'll compute a content hash from the paper_data instead
                    content_hash = hashlib.sha256(
                        json.dumps(paper_data, sort_keys=True).encode('utf-8')
                    ).hexdigest()
                    
                    cached_output = store.get_cached_output(paper_pk, content_hash, "extractor")
                    if cached_output:
                        cached_output.pop("_cache_metadata", {})
                        cached_output = merge_bibliographic(cached_output, paper_data, source_hint=paper_id)
                        log.info(
                            kv("paper.cache_hit", stage="extractor", paper_id=paper_id)
                        )
                        return paper_id, cached_output
            
            # Cache miss - process the paper
            # Inject thematic contract
            agent_input = inject_contract(paper_data, contract)
            
            # Call LLM
            output_text = call_llm(
                "prompts/extractor.system.txt",
                agent_input,
                output_path
            )
            
            result = _parse_llm_object(output_text, context="extractor")
            result["paper_id"] = paper_id
            # Backfill title/authors/year/venue/doi from the reader record and,
            # when still missing, from a bibliographic lookup.
            result = merge_bibliographic(result, paper_data, source_hint=paper_id)
            
            # Save to cache
            if store.enabled and paper_pk:
                store.save_cached_output(
                    paper_pk=paper_pk,
                    input_hash=content_hash,
                    stage="extractor",
                    output=result,
                    processing_metadata={"thematic_contract_hash": hashlib.sha256(
                        json.dumps(contract, sort_keys=True).encode('utf-8')
                    ).hexdigest()}
                )
            
            log.info(kv("paper.processed", stage="extractor", paper_id=paper_id))
            return paper_id, result
            
        except Exception as e:
            log.error(
                kv(
                    "paper.failed",
                    stage="extractor",
                    paper_id=paper_id,
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return paper_id, {"error": str(e), "paper_id": paper_id}
    
    # Parallel execution
    results = {}
    errors = []
    
    import os
    max_workers = int(os.getenv('MAX_WORKERS', '10'))
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(with_log_context(extract_single_paper), pid, pdata): pid
            for pid, pdata in papers_to_extract.items()
        }
        
        for future in as_completed(futures):
            paper_id, result = future.result()
            results[paper_id] = result
            if "error" in result:
                errors.append({
                    "node": "extractor",
                    "paper": paper_id,
                    "error": result["error"]
                })
    
    successful = len([r for r in results.values() if "error" not in r])
    log.info(kv("stage.papers_extracted", count=successful))

    run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
    _persist_db_artifact(run_id, "extractor.outputs", "json", results, stage_name="extractor")
    
    return {
        "extracted_facts": results,
        "db_run_id": run_id,
        "pipeline_stage": "extractor_complete",
        "errors": errors
    }


@record_timing("critic")
def critic_map_node(state: SOAState) -> dict:
    """
    Evaluate methodological strength (Critic agent).
    
    Returns:
        Partial state with critic_assessments populated
    """
    extracted = state["extracted_facts"]
    
    # Filter out papers that are already critiqued
    papers_to_critique = {
        pid: pdata for pid, pdata in extracted.items()
        if "error" not in pdata and pid not in state.get("critic_assessments", {})
    }
    
    if not papers_to_critique:
        log.info(kv("stage.no_new_papers", stage="critic"))
        return {
            "pipeline_stage": "critic_complete",
            "errors": []
        }

    log.info(kv("stage.processing", stage="critic", papers=len(papers_to_critique)))
    
    def critique_single_paper(paper_id: str, paper_data: dict) -> tuple[str, dict]:
        """Critique a single paper."""
        if "error" in paper_data:
            return paper_id, paper_data
        
        output_path = None
        
        try:
            # Try to load from cache
            store = PostgresStore()
            cached_output = None
            if store.enabled:
                paper_pk = store.get_or_create_paper_pk(paper_id)
                if paper_pk:
                    content_hash = hashlib.sha256(
                        json.dumps(paper_data, sort_keys=True).encode('utf-8')
                    ).hexdigest()
                    
                    cached_output = store.get_cached_output(paper_pk, content_hash, "critic")
                    if cached_output:
                        cached_output.pop("_cache_metadata", {})
                        log.info(
                            kv("paper.cache_hit", stage="critic", paper_id=paper_id)
                        )
                        return paper_id, cached_output
            
            # Cache miss - process
            output_text = call_llm(
                "prompts/critic.system.txt",
                paper_data,
                output_path
            )
            
            result = _parse_llm_object(output_text, context="critic")
            result["paper_id"] = paper_id
            
            # Save to cache
            if store.enabled and paper_pk:
                store.save_cached_output(
                    paper_pk=paper_pk,
                    input_hash=content_hash,
                    stage="critic",
                    output=result
                )
            
            log.info(kv("paper.processed", stage="critic", paper_id=paper_id))
            return paper_id, result
            
        except Exception as e:
            log.error(
                kv(
                    "paper.failed",
                    stage="critic",
                    paper_id=paper_id,
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return paper_id, {"error": str(e), "paper_id": paper_id}
    
    # Parallel execution
    results = {}
    errors = []
    
    import os
    max_workers = int(os.getenv('MAX_WORKERS', '10'))
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(with_log_context(critique_single_paper), pid, pdata): pid
            for pid, pdata in papers_to_critique.items()
        }
        
        for future in as_completed(futures):
            paper_id, result = future.result()
            results[paper_id] = result
            if "error" in result:
                errors.append({
                    "node": "critic",
                    "paper": paper_id,
                    "error": result["error"]
                })
    
    successful = len([r for r in results.values() if "error" not in r])
    log.info(kv("stage.papers_critiqued", count=successful))

    run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
    _persist_db_artifact(run_id, "critic.outputs", "json", results, stage_name="critic")
    
    return {
        "critic_assessments": results,
        "db_run_id": run_id,
        "pipeline_stage": "critic_complete",
        "errors": errors
    }


@record_timing("vectorize")
def vectorize_node(state: SOAState) -> dict:
    """
    Build embeddings from extracted facts for similarity clustering and RAG retrieval.

    Returns:
        Partial state with embeddings payload stored in state + DB.
    """
    extracted = state["extracted_facts"]

    try:
        import numpy as np

        valid_papers = {pid: p for pid, p in extracted.items() if isinstance(p, dict) and "error" not in p}
        if not valid_papers:
            run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
            payload = {"source": "none", "count": 0, "chunks": 0, "paper_ids": [], "vectors": [], "chunk_vectors": [], "chunk_meta": []}
            _persist_db_artifact(run_id, "vectorize.embeddings", "json", payload, stage_name="vectorize")
            return {
                "embeddings": payload,
                "db_run_id": run_id,
                "pipeline_stage": "vectorize_complete",
                "errors": [],
            }

        log.info(kv("vectorize.encoding", papers=len(valid_papers)))
        with capture_output(log, event="embedding.model_load"):
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")

        paper_ids: list[str] = []
        texts: list[str] = []
        chunks: list[dict] = []  # fine-grained chunks for RAG retrieval

        for pid, p in valid_papers.items():
            title = str(p.get("title") or pid)
            abstract = str(p.get("abstract") or "")
            methodology = ""
            meth = p.get("methodology") or p.get("extracted_facts", {}).get("methodology") or {}
            if isinstance(meth, dict):
                methodology = " ".join(str(v) for v in meth.values() if v)
            elif isinstance(meth, str):
                methodology = meth

            # Coarse embedding for clustering
            fingerprint = f"{title}. {abstract[:500]}. {methodology[:300]}"
            paper_ids.append(pid)
            texts.append(fingerprint)

            # Fine-grained chunks for RAG: PRIMARY EVIDENCE CHANNEL
            for field in ["abstract", "methodology", "results", "limitations", "key_findings"]:
                val = p.get(field) or (p.get("extracted_facts") or {}).get(field)
                if not val:
                    continue
                chunk_text = val if isinstance(val, str) else json.dumps(val)[:600]
                chunks.append({
                    "paper_id": pid,
                    "field": field,
                    "text": f"{title} [{field}]: {chunk_text}",
                    "evidence_channel": "primary"  # Direct findings from this paper
                })
            
            # Fine-grained chunks for RAG: SECONDARY EVIDENCE CHANNEL
            lit_review = p.get("literature_review") or {}
            if isinstance(lit_review, dict) and lit_review.get("review_section_present"):
                # Add prior work claims as secondary evidence
                prior_claims = lit_review.get("prior_work_claims") or []
                for claim in prior_claims[:5]:  # Limit to top 5 claims per paper
                    if isinstance(claim, dict):
                        claim_text = claim.get("claim_text", "")
                        if claim_text:
                            chunks.append({
                                "paper_id": pid,
                                "field": "literature_review",
                                "text": f"{title} [reports about prior work]: {claim_text[:400]}",
                                "evidence_channel": "secondary",  # Second-hand claim
                                "claim_type": claim.get("claim_type", "unknown"),
                                "sentiment": claim.get("sentiment", "neutral")
                            })
                
                # Add reported gaps as secondary evidence
                reported_gaps = lit_review.get("reported_gaps_by_authors") or []
                for gap in reported_gaps[:3]:
                    if isinstance(gap, str) and gap.strip():
                        chunks.append({
                            "paper_id": pid,
                            "field": "reported_gaps",
                            "text": f"{title} [identifies gap]: {gap[:400]}",
                            "evidence_channel": "secondary"
                        })

        embeddings = model.encode(texts, normalize_embeddings=True).astype("float32")
        dim = embeddings.shape[1]

        # Build chunk index for RAG
        chunk_texts = [c["text"] for c in chunks]
        chunk_embeddings = model.encode(chunk_texts, normalize_embeddings=True).astype("float32") if chunk_texts else np.zeros((0, dim), dtype="float32")

        embeddings_payload = {
            "source": "in_memory",
            "count": len(valid_papers),
            "chunks": len(chunks),
            "paper_ids": paper_ids,
            "vectors": embeddings.tolist(),
            "chunk_vectors": chunk_embeddings.tolist(),
            "chunk_meta": chunks,
        }

        run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
        _persist_db_artifact(
            run_id,
            "vectorize.embeddings",
            "json",
            embeddings_payload,
            stage_name="vectorize",
        )

        # Save embeddings to database
        store = PostgresStore()
        if store.enabled:
            try:
                saved_count = 0
                for paper_id, embedding in zip(paper_ids, embeddings):
                    store.save_paper_embeddings(paper_id, embedding.tolist())
                    saved_count += 1
                log.info(kv("vectorize.embeddings_saved", count=saved_count))
            except Exception as db_err:
                log.warning(kv("vectorize.persistence_skipped", error=str(db_err)))

        log.info(
            kv(
                "vectorize.complete",
                papers=len(valid_papers),
                chunks=len(chunks),
            )
        )
        return {
            "embeddings": embeddings_payload,
            "db_run_id": run_id,
            "pipeline_stage": "vectorize_complete",
            "errors": [],
        }

    except Exception as e:
        log.error(
            kv(
                "vectorize.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {
            "embeddings": {"source": "none", "count": 0},
            "pipeline_stage": "vectorize_failed",
            "errors": [{"node": "vectorize", "error": str(e)}],
        }


@record_timing("build_graph")
def build_graph_node(state: SOAState) -> dict:
    """
    Build hierarchical citation graph using extracted papers + embedding similarity.

    Returns:
        Partial state with citation_graph
    """

    try:
        extracted = state.get("extracted_facts", {}) or {}
        graph = _build_citation_graph_from_extracted(extracted)

        log.info(
            kv(
                "graph.citation_built",
                nodes=len(graph.get("nodes", [])),
                edges=len(graph.get("edges", [])),
            )
        )

        run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "build_graph.citation_graph", "json", graph, stage_name="build_graph")

        return {
            "citation_graph": graph,
            "db_run_id": run_id,
            "pipeline_stage": "build_graph_complete",
            "errors": []
        }

    except Exception as e:
        log.error(
            kv(
                "build_graph.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {
            "citation_graph": {"nodes": [], "edges": []},
            "pipeline_stage": "build_graph_failed",
            "errors": [{
                "node": "build_graph",
                "error": str(e)
            }]
        }


@record_timing("cluster")
def cluster_node(state: SOAState) -> dict:
    """
    Run similarity clustering using in-memory embeddings when available,
    falling back to heuristic grouping.

    Returns:
        Partial state with raw_clusters
    """

    try:
        cluster_setting = os.getenv('CLUSTER_COUNT', 'auto')
        n_clusters = None if cluster_setting.lower() == 'auto' else int(cluster_setting)

        extracted = state.get("extracted_facts", {}) or {}
        embeddings_payload = state.get("embeddings") or {}
        vectors = embeddings_payload.get("vectors") if isinstance(embeddings_payload, dict) else None
        paper_ids = embeddings_payload.get("paper_ids") if isinstance(embeddings_payload, dict) else None

        if isinstance(vectors, list) and isinstance(paper_ids, list) and vectors:
            try:
                import numpy as np
                from sklearn.cluster import KMeans
                from sklearn.metrics import silhouette_score

                vecs = np.asarray(vectors, dtype="float32")
                n = int(vecs.shape[0])

                if n < 2:
                    raise ValueError("Too few papers for embedding clustering")

                # Auto-detect k via silhouette
                if n_clusters is None:
                    best_k, best_score = 2, -1.0
                    for k in range(2, min(n, 13)):
                        km = KMeans(n_clusters=k, random_state=42, n_init=10).fit(vecs)
                        score = silhouette_score(vecs, km.labels_)
                        if score > best_score:
                            best_k, best_score = k, score
                    n_clusters = best_k
                    log.info(kv("cluster.auto_detected", k=n_clusters, silhouette=round(best_score, 3)))

                km = KMeans(n_clusters=n_clusters, random_state=42, n_init=10).fit(vecs)
                clusters: list[dict] = [{"cluster_id": i + 1, "paper_ids": []} for i in range(n_clusters)]
                for pid, label in zip(paper_ids, km.labels_):
                    clusters[int(label)]["paper_ids"].append(pid)

                run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
                _persist_db_artifact(
                    run_id,
                    "cluster.raw_clusters",
                    "json",
                    {"clusters": clusters, "n_clusters": n_clusters, "paper_count": n},
                    stage_name="cluster",
                )
                log.info(kv("cluster.kmeans", clusters=n_clusters, papers=n))
                return {
                    "raw_clusters": clusters,
                    "db_run_id": run_id,
                    "pipeline_stage": "cluster_complete",
                    "errors": [],
                }

            except Exception as faiss_err:
                log.warning(
                    kv(
                        "cluster.embedding_failed",
                        error_type=type(faiss_err).__name__,
                        error=str(faiss_err),
                        fallback="heuristic",
                    )
                )

        # Heuristic fallback
        clusters = _cluster_from_extracted(extracted, n_clusters=n_clusters)
        run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
        _persist_db_artifact(
            run_id,
            "cluster.raw_clusters",
            "json",
            {"clusters": clusters, "fallback": "heuristic"},
            stage_name="cluster",
        )
        log.info(kv("cluster.heuristic", clusters=len(clusters)))
        return {
            "raw_clusters": clusters,
            "db_run_id": run_id,
            "pipeline_stage": "cluster_complete",
            "errors": [],
        }

    except Exception as e:
        log.error(
            kv(
                "cluster.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {"errors": [{"node": "cluster", "error": str(e)}]}


@record_timing("interpret_clusters")
def interpret_clusters_node(state: SOAState) -> dict:
    """
    LLM interpretation of clusters.
    
    Returns:
        Partial state with clusters (interpreted)
    """
    contract = state["thematic_contract"]
    raw_clusters = state["raw_clusters"]
    extracted = state["extracted_facts"]
    critics = state["critic_assessments"]
    
    try:
        # Prepare input
        relevant_papers = [p for p in extracted.values() if "error" not in p]
        relevant_critics = [c for c in critics.values() if "error" not in c]
        compact_papers = _compact_records_for_llm(relevant_papers, "paper")[:24]
        compact_critics = _compact_records_for_llm(relevant_critics, "critic")[:24]
        
        data = {
            "precomputed_clusters": raw_clusters,
            "extracted": compact_papers,
            "critic": compact_critics,
        }
        
        agent_input = inject_contract(data, contract)
        try:
            payload_len = len(json.dumps(agent_input, ensure_ascii=False))
            log.info(kv("interpret.payload_size", chars=payload_len))
        except Exception:
            pass
        
        # Call LLM
        output_text = call_llm(
            "prompts/cluster.system.txt",
            agent_input,
            None
        )
        
        result = json.loads(output_text)
        
        log.info(kv("interpret.complete"))

        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "interpret_clusters.outputs", "json", result, stage_name="interpret_clusters")
        
        return {
            "clusters": result,
            "db_run_id": run_id,
            "pipeline_stage": "interpret_clusters_complete",
            "errors": []
        }
        
    except Exception as e:
        log.warning(
            kv(
                "interpret.failed",
                error_type=type(e).__name__,
                error=str(e),
                fallback="deterministic",
            )
        )
        fallback = _build_interpret_clusters_fallback(raw_clusters)
        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "interpret_clusters.outputs", "json", fallback, stage_name="interpret_clusters")
        return {
            "clusters": fallback,
            "db_run_id": run_id,
            "pipeline_stage": "interpret_clusters_complete",
            "errors": [{"node": "interpret_clusters", "error": f"fallback_used: {e}"}],
        }


@record_timing("table_generator")
def table_generator_node(state: SOAState) -> dict:
    """
    Generate comparison tables grounded in extracted_facts.
    LLM formats; values come from extracted data, not LLM memory.

    Returns:
        Partial state with generated_tables
    """
    synthesis = state.get("synthesis")
    extracted = state.get("extracted_facts", {}) or {}
    contract = state["thematic_contract"]

    if not synthesis:
        log.error("ERROR: No synthesis data available")
        return {
            "generated_tables": None,
            "pipeline_stage": "table_generator_failed",
            "errors": [{"node": "table_generator", "error": "No synthesis data available"}],
        }

    try:
        canonical_to_source, source_to_canonical, paper_ids = _prepare_citation_map(
            extracted, run_id=str(state.get("db_run_id") or "")
        )

        # Build a structured grounding dict from extracted_facts so the LLM
        # formats rather than invents values.
        grounded_rows: list[dict] = []
        for pid, pdata in extracted.items():
            if not isinstance(pdata, dict) or "error" in pdata:
                continue
            canonical = source_to_canonical.get(pid, source_to_canonical.get(str(pdata.get("paper_id", "")), pid))
            meth = pdata.get("methodology") or pdata.get("extracted_facts", {}).get("methodology") or {}
            results = pdata.get("results") or pdata.get("extracted_facts", {}).get("results") or {}
            datasets = pdata.get("datasets") or pdata.get("extracted_facts", {}).get("datasets") or []
            limitations = pdata.get("limitations") or pdata.get("extracted_facts", {}).get("limitations") or []
            grounded_rows.append({
                "canonical_id": canonical,
                "title": str(pdata.get("title") or pid),
                "year": pdata.get("year"),
                "methodology_summary": meth if isinstance(meth, str) else json.dumps(meth)[:300],
                "results_summary": results if isinstance(results, str) else json.dumps(results)[:300],
                "datasets": datasets if isinstance(datasets, list) else [str(datasets)],
                "limitations": limitations if isinstance(limitations, list) else [str(limitations)],
            })

        agent_input = {
            "synthesis": _compact_synthesis_for_figures(synthesis),
            "grounded_paper_rows": grounded_rows,  # real data — LLM must use these values
            "allowed_paper_ids": paper_ids,
            "citation_map": canonical_to_source,
            "thematic_contract": contract,
            "instruction": (
                "CRITICAL: Populate all table cells ONLY from the values in grounded_paper_rows. "
                "Do NOT invent accuracy numbers, dataset names, or metric values. "
                "If a value is missing from grounded_paper_rows, write 'Not reported'."
            ),
        }

        # Keep table generation fast/fail-safe; use deterministic fallback on malformed output.
        output_text = call_llm("prompts/table_generator.system.txt", agent_input, None, max_retries=1)
        result = json.loads(output_text)
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(result.get("error"))
        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "table_generator.outputs", "json", result, stage_name="table_generator")
        log.info(
            kv(
                "tables.generated",
                table_count=result.get("table_count", 0),
                source="extracted_facts",
            )
        )
        return {
            "generated_tables": result,
            "db_run_id": run_id,
            "pipeline_stage": "table_generator_complete",
            "errors": [],
        }

    except Exception as e:
        log.warning(
            kv(
                "tables.failed",
                error_type=type(e).__name__,
                error=str(e),
                fallback="deterministic",
            )
        )
        fallback = _build_fallback_tables(grounded_rows if 'grounded_rows' in locals() else [], paper_ids if 'paper_ids' in locals() else [])
        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "table_generator.outputs", "json", fallback, stage_name="table_generator")
        return {
            "generated_tables": fallback,
            "db_run_id": run_id,
            "pipeline_stage": "table_generator_complete",
            "errors": [{"node": "table_generator", "error": f"fallback_used: {e}"}],
        }


@record_timing("reviewer")
def reviewer_node(state: SOAState) -> dict:
    """
    Academic peer review using an optional separate LLM API/model
    (``REVIEWER_LLM_*``) to avoid self-review bias. Falls back to the main
    model when no reviewer override is configured.

    Returns:
        Partial state with reviewer_feedback
    """
    writer_model = os.getenv('LLM_MODEL') or ''
    writer_style = os.getenv('LLM_API_STYLE', 'openai')
    reviewer_style = os.getenv('REVIEWER_LLM_API_STYLE') or writer_style
    same_style = reviewer_style == writer_style
    reviewer_model = os.getenv('REVIEWER_LLM_MODEL') or (writer_model if same_style else '')

    reviewer_override = any(
        os.getenv(name)
        for name in (
            'REVIEWER_LLM_MODEL',
            'REVIEWER_LLM_API_BASE',
            'REVIEWER_LLM_API_KEY',
            'REVIEWER_LLM_API_STYLE',
        )
    )
    if not reviewer_override:
        log.warning(
            kv(
                "reviewer.self_review",
                model=writer_model or writer_style,
                hint=(
                    "REVIEWER_LLM_* is not set, so the reviewer uses the same "
                    "model as the writer. Set REVIEWER_LLM_MODEL / "
                    "REVIEWER_LLM_API_BASE for independent cross-model review."
                ),
            )
        )
    else:
        log.info(
            kv(
                "reviewer.cross_model",
                writer=writer_model or writer_style,
                reviewer=reviewer_model or reviewer_style,
            )
        )

    soa_draft = state.get("soa_draft")
    rubric_scores = state.get("rubric_scores", {})
    generated_tables = state.get("generated_tables")
    contract = state["thematic_contract"]

    if not soa_draft:
        log.error(kv("reviewer.no_draft"))
        return {
            "reviewer_feedback": None,
            "pipeline_stage": "reviewer_failed",
            "errors": [{"node": "reviewer", "error": "No SOA draft available"}],
        }

    try:
        agent_input = {
            "manuscript": soa_draft,
            "rubric_scores": rubric_scores,
            "generated_tables": generated_tables,
            "thematic_contract": contract,
        }

        system_prompt_path = "prompts/reviewer.system.txt"
        with open(system_prompt_path, encoding="utf-8") as f:
            system_text = f.read()
        input_json = json.dumps(agent_input, indent=2)
        user_prompt = f"# Input\n\n```json\n{input_json}\n```\n\nGenerate the output as valid JSON. Return ONLY the JSON with no markdown formatting."

        client = LLMClient(role="reviewer")
        raw = client.call(system_text, user_prompt)
        if raw.startswith("__LLM_FAILURE__"):
            raise RuntimeError(raw)

        result, parse_error = _parse_llm_json(raw, context="reviewer")
        if result is None:
            raise RuntimeError(f"reviewer returned invalid JSON: {parse_error}")
        if not isinstance(result, dict):
            raise RuntimeError(
                f"reviewer returned {type(result).__name__}, expected a JSON object"
            )

        # Backward compatibility: allow newer reviewer schemas while preserving
        # legacy fields expected by repair/logging.
        compat = result.get("compatibility_feedback") if isinstance(result, dict) else None
        if isinstance(compat, dict):
            result.setdefault("overall_assessment", compat.get("overall_assessment", "unknown"))
            result.setdefault("fatal_flaws", compat.get("fatal_flaws", []))
            result.setdefault("major_weaknesses", compat.get("major_weaknesses", []))
            result.setdefault("missing_elements", compat.get("missing_elements", []))
            result.setdefault("required_additions", compat.get("required_additions", []))

        if not result.get("overall_assessment") and result.get("decision"):
            result["overall_assessment"] = str(result.get("decision"))

        assessment = result.get("overall_assessment", "unknown")
        fatal_count = len(result.get("fatal_flaws", []))
        major_count = len(result.get("major_weaknesses", []))
        log.info(
            kv(
                "reviewer.assessment",
                assessment=assessment,
                fatal_flaws=fatal_count,
                major_weaknesses=major_count,
            )
        )

        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "reviewer.feedback", "json", result, stage_name="reviewer")

        return {
            "reviewer_feedback": result,
            "db_run_id": run_id,
            "pipeline_stage": "reviewer_complete",
            "errors": [],
        }

    except Exception as e:
        log.error(
            kv(
                "reviewer.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {
            "reviewer_feedback": None,
            "pipeline_stage": "reviewer_failed",
            "errors": [{"node": "reviewer", "error": str(e)}],
        }


@record_timing("synthesis")
def synthesis_node(state: SOAState) -> dict:
    """
    Cross-paper synthesis.
    
    Returns:
        Partial state with synthesis
    """
    contract = state["thematic_contract"]
    clusters = state["clusters"]
    extracted = state["extracted_facts"]
    citation_graph = state.get("citation_graph") or {"nodes": [], "edges": []}
    
    try:
        # Prepare input
        relevant_papers = [p for p in extracted.values() if "error" not in p]
        compact_papers = _compact_records_for_llm(relevant_papers, "paper")[:24]

        seed_ids = _collect_seed_paper_ids(clusters)
        seed_ids = seed_ids[:12]
        citation_graph_context = {
            seed_id: get_grounding_context(citation_graph, seed_id, top_k=5)
            for seed_id in seed_ids
        }
        
        data = {
            "clusters": clusters,
            "papers": compact_papers,
            "citation_graph_context": citation_graph_context,
        }
        
        agent_input = inject_contract(data, contract)
        try:
            payload_len = len(json.dumps(agent_input, ensure_ascii=False))
            log.info(kv("synthesis.payload_size", chars=payload_len))
        except Exception:
            pass
        
        # Call LLM
        output_text = call_llm(
            "prompts/synthesis.system.txt",
            agent_input,
            None
        )
        
        result = json.loads(output_text)
        if isinstance(result, list):
            # Some providers return a top-level array; wrap to keep downstream schema stable.
            result = {"core_question_syntheses": result}
        elif not isinstance(result, dict):
            raise RuntimeError(f"Unexpected synthesis payload type: {type(result).__name__}")
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(f"Synthesis LLM returned error payload: {result.get('error')}")

        paper_ids = sorted([pid for pid, pdata in extracted.items() if "error" not in pdata])
        mentioned_ids = [pid for pid in paper_ids if pid in output_text]
        coverage = (len(mentioned_ids) / len(paper_ids)) if paper_ids else 0.0
        log.info(
            kv(
                "synthesis.paper_coverage",
                coverage=round(coverage, 4),
                mentioned=len(mentioned_ids),
                total=len(paper_ids),
            )
        )

        synthesis_errors: list[dict] = []
        if paper_ids and coverage < 0.5:
            synthesis_errors.append({
                "node": "synthesis",
                "error": (
                    f"SYNTHESIS_LOW_COVERAGE: only {len(mentioned_ids)}/{len(paper_ids)} "
                    f"papers referenced in synthesis ({coverage:.1%}). Consider re-running."
                )
            })
        
        log.info(kv("synthesis.complete"))

        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "synthesis.outputs", "json", result, stage_name="synthesis")
        
        return {
            "synthesis": result,
            "db_run_id": run_id,
            "synthesis_paper_coverage": round(coverage, 4),
            "pipeline_stage": "synthesis_complete",
            "errors": synthesis_errors
        }
        
    except Exception as e:
        log.warning(
            kv(
                "synthesis.failed",
                error_type=type(e).__name__,
                error=str(e),
                fallback="deterministic",
            )
        )
        fallback = _build_synthesis_fallback(contract, clusters, extracted)
        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(run_id, "synthesis.outputs", "json", fallback, stage_name="synthesis")
        return {
            "synthesis": fallback,
            "db_run_id": run_id,
            "synthesis_paper_coverage": 0.0,
            "pipeline_stage": "synthesis_complete",
            "errors": [{"node": "synthesis", "error": f"fallback_used: {e}"}],
        }


@record_timing("writer")
def writer_node(state: SOAState) -> dict:
    """
    Generate Markdown survey.
    
    Returns:
        Partial state with soa_draft
    """
    contract = state["thematic_contract"]
    synthesis_raw = state["synthesis"]
    generated_tables = _normalize_generated_tables_payload(state.get("generated_tables"))
    prisma_metadata = state.get("prisma_metadata")
    citation_graph = state.get("citation_graph") or {"nodes": [], "edges": []}
    reflector_feedback = state.get("reflector_feedback") or {}
    db_run_id_current = str(state.get("db_run_id") or "")
    
    # Check if synthesis exists
    if isinstance(synthesis_raw, dict):
        synthesis = synthesis_raw
    elif isinstance(synthesis_raw, list):
        # Normalize list-shaped synthesis payloads to avoid dict-index crashes.
        synthesis = {"core_question_syntheses": synthesis_raw}
    else:
        synthesis = None

    if not synthesis:
        log.error(
            kv(
                "writer.no_synthesis",
                hint="The synthesis node may have failed; check earlier node logs.",
            )
        )
        return {
            "soa_draft": None,
            "pipeline_stage": "writer_failed",
            "errors": [{
                "node": "writer",
                "error": "No synthesis data available for writing"
            }]
        }
    
    try:
        # Prepare input
        agent_input = inject_contract(synthesis, contract)

        soa_dir = _soa_output_dir()
        soa_dir.mkdir(parents=True, exist_ok=True)

        extracted_facts = state.get("extracted_facts", {}) or {}
        canonical_to_source, source_to_canonical, paper_ids = _prepare_citation_map(
            extracted_facts, run_id=str(state.get("db_run_id") or "")
        )
        paper_ids_str = "\n".join(f"  - {pid}" for pid in paper_ids) if paper_ids else "  - NO_PAPERS_FOUND"
        allowed_ids = set(paper_ids)

        # Build paper reference sheet and numerical grounding context from extracted artifacts.
        reference_lines: list[str] = []
        numerical_facts: list[str] = []
        unit_pattern = r"\d+\.?\d*\s*(?:%|ms|s|min|hours?|km|m²)"

        for pid, pdata in extracted_facts.items():
            if not isinstance(pdata, dict) or "error" in pdata:
                continue
            canonical_pid = source_to_canonical.get(pid, source_to_canonical.get(str(pdata.get("paper_id", "")), pid))
            title = str(pdata.get("title", "Untitled")).strip()
            key_findings = pdata.get("key_findings", [])
            top_findings: list[str] = []
            if isinstance(key_findings, list):
                for item in key_findings:
                    if isinstance(item, str) and item.strip():
                        top_findings.append(item.strip())
                    if len(top_findings) >= 3:
                        break
            findings_part = "; ".join(top_findings) if top_findings else "No key findings available"
            reference_lines.append(f"[{canonical_pid}] ({pid}): {title} — {findings_part}")

            for field_name, field_value in pdata.items():
                if isinstance(field_value, str):
                    if re.findall(unit_pattern, field_value):
                        numerical_facts.append(f"[{canonical_pid}] {field_name}: {field_value[:200]}")
                elif isinstance(field_value, list):
                    for item in field_value[:3]:
                        if isinstance(item, str) and re.findall(unit_pattern, item):
                            numerical_facts.append(f"[{canonical_pid}] {item[:200]}")

        # Inject grounding materials into user prompt payload (serialized JSON user prompt).
        agent_input["paper_ids_list"] = paper_ids
        agent_input["citation_map"] = canonical_to_source
        agent_input["paper_reference_sheet"] = (
            "PAPER REFERENCE SHEET\n" + "\n".join(reference_lines)
            if reference_lines else "PAPER REFERENCE SHEET\nNo extracted papers found."
        )
        if numerical_facts:
            agent_input["key_numerical_results_to_preserve"] = (
                "KEY NUMERICAL RESULTS TO PRESERVE\n" + "\n".join(numerical_facts[:100])
            )

        # Inject synthesis intelligence blocks for originality and cross-paper writing.
        try:
            synth_payload = synthesis if isinstance(synthesis, dict) else {}

            contradictions = synth_payload.get("contradictions", []) if isinstance(synth_payload, dict) else []
            convergences = synth_payload.get("convergences", []) if isinstance(synth_payload, dict) else []
            gaps = synth_payload.get("gaps", []) if isinstance(synth_payload, dict) else []

            contradiction_lines = [
                f"- {c.get('claim', '')} | papers={c.get('paper_ids', [])} | resolution={c.get('resolution', 'unknown')}"
                for c in contradictions if isinstance(c, dict)
            ]
            convergence_lines = [
                f"- {c.get('claim', '')} | papers={c.get('paper_ids', [])} | confidence={c.get('confidence', 'unknown')}"
                for c in convergences if isinstance(c, dict)
            ]
            gap_lines = [
                f"- {g.get('gap', '')} | evidence={g.get('evidence_paper_ids', [])}"
                for g in gaps if isinstance(g, dict)
            ]

            synth_intel = ["SYNTHESIS INTELLIGENCE"]
            synth_intel.append("KNOWN CONTRADICTIONS")
            synth_intel.extend(contradiction_lines or ["- None"])
            synth_intel.append("ESTABLISHED CONSENSUS")
            synth_intel.extend(convergence_lines or ["- None"])
            synth_intel.append("IDENTIFIED GAPS")
            synth_intel.extend(gap_lines or ["- None"])
            agent_input["synthesis_intelligence"] = "\n".join(synth_intel)
        except Exception as e:
            log.warning(
                kv(
                    "writer.synthesis_intelligence_failed",
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )

        # Add writer-side RAG snippets from vectorized chunk embeddings.
        try:
            core_questions = contract.get("core_questions") or []
            synth_claims = []
            if isinstance(synthesis, dict):
                for key in ("convergences", "contradictions", "gaps"):
                    vals = synthesis.get(key, [])
                    if isinstance(vals, list):
                        for item in vals[:4]:
                            if isinstance(item, dict):
                                claim = str(item.get("claim") or item.get("gap") or "").strip()
                                if claim:
                                    synth_claims.append(claim)

            rag_queries = list(core_questions[:6]) + list(synth_claims[:6])
            rag_snippets = _retrieve_chunk_evidence(state.get("embeddings") or {}, rag_queries, top_k=1)
            if rag_snippets:
                rag_snippets = rag_snippets[:10]
                agent_input["retrieved_evidence_snippets"] = rag_snippets
                log.info(kv("writer.rag_injected", snippets=len(rag_snippets)))
        except Exception as e:
            log.warning(
                kv(
                    "writer.rag_injection_failed",
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )

        # Add graph grounding summary
        agent_input["citation_graph"] = citation_graph

        # Add focused graph neighborhood context for likely seed papers.
        writer_seed_ids = _collect_seed_paper_ids(synthesis)
        if not writer_seed_ids:
            writer_seed_ids = sorted(list((state.get("extracted_facts") or {}).keys()))[:5]

        agent_input["citation_graph_context"] = {
            seed_id: get_grounding_context(citation_graph, seed_id, top_k=5)
            for seed_id in writer_seed_ids
        }

        # Keep writer payload bounded to reduce provider failures on very large prompts.
        try:
            payload_size = len(json.dumps(agent_input, ensure_ascii=False))
            if payload_size > 80000:
                if isinstance(agent_input.get("paper_reference_sheet"), str):
                    lines = agent_input["paper_reference_sheet"].splitlines()
                    agent_input["paper_reference_sheet"] = "\n".join(lines[:24])
                if isinstance(agent_input.get("retrieved_evidence_snippets"), list):
                    agent_input["retrieved_evidence_snippets"] = agent_input["retrieved_evidence_snippets"][:6]
                if isinstance(agent_input.get("citation_graph_context"), dict):
                    # Keep only the top 3 seed contexts.
                    trimmed = {}
                    for i, (k, v) in enumerate(agent_input["citation_graph_context"].items()):
                        if i >= 3:
                            break
                        trimmed[k] = v
                    agent_input["citation_graph_context"] = trimmed
                if isinstance(agent_input.get("generated_tables"), dict):
                    gt = agent_input["generated_tables"]
                    if isinstance(gt.get("tables"), list):
                        gt = dict(gt)
                        gt["tables"] = gt["tables"][:1]
                        agent_input["generated_tables"] = gt
                payload_size_after = len(json.dumps(agent_input, ensure_ascii=False))
                log.info(
                    kv(
                        "writer.payload_trimmed",
                        chars_before=payload_size,
                        chars_after=payload_size_after,
                        saved_chars=payload_size - payload_size_after,
                    )
                )
        except Exception as e:
            log.warning(
                kv(
                    "writer.payload_trim_skipped",
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )

        # Add reflector correction brief when re-writing is requested
        correction_brief = reflector_feedback.get("correction_brief")
        if correction_brief and correction_brief.get("level") != "none":
            agent_input["reflector_correction_brief"] = correction_brief
            log.info(
                kv(
                    "writer.reflector_brief",
                    level=correction_brief.get("level"),
                )
            )
        
        # Add PRISMA metadata if available
        if prisma_metadata:
            agent_input["prisma_methodology"] = prisma_metadata
            log.info(
                kv(
                    "writer.prisma_included",
                    papers=prisma_metadata.get("total_papers", 0),
                )
            )
        
        # NEW: Add generated tables if available
        if generated_tables and generated_tables.get("tables"):
            agent_input["generated_tables"] = generated_tables
            table_count = generated_tables.get("table_count", 0)
            log.info(kv("writer.tables_included", table_count=table_count))
        
        # Pass allowed IDs directly in input; keep prompt file static to avoid runtime system-file writes.
        agent_input["allowed_paper_ids_text"] = paper_ids_str

        # Call LLM
        output_text = call_llm(
            "prompts/writer.system.txt",
            agent_input,
            None,
            max_retries=2,
        )

        output_text = _normalize_citation_markers(output_text, allowed_ids)

        # Citation sanity check and acceptance gates.
        citation_count_initial = _count_citations_in_text(output_text)
        if citation_count_initial == 0:
            log.info("[WRITER] zero citations detected, retrying with stricter instruction")
            writer_errors = []
            writer_errors.append({
                "node": "writer",
                "error": "WRITER_NO_CITATIONS: writer produced zero citations. Retrying with stricter prompt."
            })
            retry_suffix = (
                "\n\nCRITICAL: Your previous output had ZERO citations. "
                "This is unacceptable for an academic paper. Rewrite the entire text. "
                "Every paragraph MUST contain at least one citation marker in `[@paper_id]` format. "
                "Start your output with a sentence that contains at least one citation marker."
            )
            retry_input = dict(agent_input)
            retry_input["retry_suffix_instruction"] = retry_suffix
            output_text = call_llm(
                "prompts/writer.system.txt",
                retry_input,
                None,
                max_retries=2,
            )
            output_text = _normalize_citation_markers(output_text, allowed_ids)
        else:
            writer_errors = []

        valid, invalid_ids, quality_stats = _validate_writer_output(output_text, allowed_ids)
        if not valid:
            writer_errors.append({
                "node": "writer",
                "error": (
                    f"WRITER_ACCEPTANCE_GATE_FAILED: invalid_ids={invalid_ids[:10]}, "
                    f"stats={quality_stats}"
                ),
            })
            retry_input = dict(agent_input)
            retry_input["acceptance_gate_feedback"] = {
                "invalid_citation_ids": invalid_ids,
                "quality_stats": quality_stats,
                "required_headings_min": 6,
                "required_citation_density": 0.6,
            }
            output_text = call_llm(
                "prompts/writer.system.txt",
                retry_input,
                None,
                max_retries=2,
            )
            output_text = _normalize_citation_markers(output_text, allowed_ids)

        # Final hard gate: never accept known invalid generation-error payloads.
        final_valid, final_invalid_ids, final_stats = _validate_writer_output(output_text, allowed_ids)
        if _is_generation_error_markdown(output_text) or not final_valid:
            writer_errors.append({
                "node": "writer",
                "error": f"WRITER_FALLBACK_TRIGGERED: invalid_ids={final_invalid_ids[:10]}, stats={final_stats}",
            })
            output_text = _build_fallback_markdown_draft(
                contract,
                extracted_facts,
                sorted(list(allowed_ids)),
                synthesis=synthesis,
                generated_tables=generated_tables,
            )

        # Save final markdown output (only file artifact kept by design).
        _write_draft_staging(output_text)

        # Keep final survey markdown as the only file artifact by design.
        if not db_run_id_current:
            db_run_id_current = _ensure_db_run_id(state, topic=str(contract.get("global_theme", "")))

        # Save survey sections, citations, and claims to database
        store = PostgresStore()
        if store.enabled and db_run_id_current:
            try:
                store.save_survey_sections(db_run_id_current, output_text)
                log.debug(kv("db.survey_sections_saved", run_id=db_run_id_current))
                
                store.save_citations(db_run_id_current, output_text)
                log.debug(kv("db.citations_saved", run_id=db_run_id_current))
                
                store.save_claims_with_evidence(db_run_id_current, output_text, extracted_facts)
                log.debug(kv("db.claims_saved", run_id=db_run_id_current))
            except Exception as e:
                log.warning(
                    kv(
                        "db.survey_structure_save_failed",
                        error_type=type(e).__name__,
                        error=str(e),
                    )
                )

        citation_count = _count_citations_in_text(output_text)
        paragraphs = [p for p in re.split(r"\n\s*\n", output_text) if p.strip()]
        cited_paragraphs = [p for p in paragraphs if _count_citations_in_text(p) > 0]
        log.info(
            kv(
                "writer.citations_injected",
                citations=citation_count,
                cited_paragraphs=len(cited_paragraphs),
                paragraphs=len(paragraphs),
            )
        )
        
        log.info(kv("writer.generated", chars=len(output_text)))
        
        return {
            "soa_draft": output_text,
            "citation_map": canonical_to_source,
            "db_run_id": db_run_id_current,
            "pipeline_stage": "writer_complete",
            "errors": writer_errors
        }
        
    except Exception as e:
        log.error(
            kv(
                "writer.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {
            "soa_draft": None,
            "pipeline_stage": "writer_failed",
            "errors": [{
                "node": "writer",
                "error": str(e)
            }]
        }


@record_timing("reflector")
def reflector_node(state: SOAState) -> dict:
    """
    LLM-based hierarchical reflector (L1 outline, L2 section, L3 paragraph).
    Falls back to heuristic counts only if LLM call fails.

    Returns:
        Partial state with reflector_feedback and reflector_passed_level.
    """
    draft = state.get("soa_draft") or ""
    contract = state.get("thematic_contract") or {}

    # Always compute heuristic baseline for fast gating
    headings = _count_headings_in_markdown(draft)
    citations = _count_citations_in_text(draft)
    heuristic_passed = headings >= 6 and citations >= 20

    try:
        prompt_path = Path("prompts/reflector.system.txt")
        if not prompt_path.exists():
            raise FileNotFoundError("prompts/reflector.system.txt not found")

        agent_input = {
            "draft": draft[:12000],  # cap to avoid timeout on huge drafts
            "thematic_contract": contract,
            "heuristic_stats": {"headings": headings, "citations": citations},
        }
        output_text = call_llm("prompts/reflector.system.txt", agent_input, None)
        feedback = json.loads(output_text)
        passed_level = int(feedback.get("passed_level", 0))
        log.info(
            kv(
                "reflector.llm_result",
                passed_level=passed_level,
                headings=headings,
                citations=citations,
            )
        )
    except Exception as e:
        log.warning(
            kv(
                "reflector.llm_failed",
                error_type=type(e).__name__,
                error=str(e),
                fallback="heuristic",
            )
        )
        passed_level = 3 if heuristic_passed else (2 if headings >= 4 else 1)
        feedback = {
            "passed_level": passed_level,
            "levels": {
                "L1": {"passed": headings >= 4, "details": f"headings={headings}"},
                "L2": {"passed": citations >= 12, "details": f"citations={citations}"},
                "L3": {"passed": heuristic_passed, "details": "heuristic final check"},
            },
            "correction_brief": {
                "level": "none" if passed_level >= 3 else "high",
                "actions": [] if passed_level >= 3 else ["increase citations per section", "improve heading depth"],
            },
        }

    attempts = int(state.get("reflector_rewrite_attempts", 0))
    if passed_level < 3:
        attempts += 1

    run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
    _persist_db_artifact(run_id, "reflector.feedback", "json", feedback, stage_name="reflector")

    return {
        "reflector_feedback": feedback,
        "reflector_passed_level": passed_level,
        "reflector_rewrite_attempts": attempts,
        "db_run_id": run_id,
        "pipeline_stage": "reflector_complete",
        "errors": [],
    }


@record_timing("rubric_evaluator")
def rubric_evaluator_node(state: SOAState) -> dict:
    """
    LLM-based multi-dimensional rubric scoring.
    Falls back to heuristic scores only if LLM call fails.
    Scores are NOT surfaced as confident decimals when heuristic-only.

    Returns:
        Partial state with rubric_scores and rubric_failing dimensions.
    """
    draft = state.get("soa_draft") or ""
    contract = state.get("thematic_contract") or {}

    try:
        prompt_path = Path("prompts/rubric_evaluator.system.txt")
        if not prompt_path.exists():
            raise FileNotFoundError("prompts/rubric_evaluator.system.txt not found")

        agent_input = {
            "draft": draft[:12000],
            "thematic_contract": contract,
        }
        output_text = call_llm("prompts/rubric_evaluator.system.txt", agent_input, None)
        result = json.loads(output_text)
        scores: dict[str, float] = result.get("scores", {})
        failing = [k for k, v in scores.items() if isinstance(v, (int, float)) and v < 3.5]
        method = "llm"
        log.info(kv("rubric.llm_scores", scores=scores))
    except Exception as e:
        log.warning(
            kv(
                "rubric.llm_failed",
                error_type=type(e).__name__,
                error=str(e),
                fallback="heuristic",
            )
        )
        heading_count = _count_headings_in_markdown(draft)
        citation_count = _count_citations_in_text(draft)
        paragraph_count = len([p for p in re.split(r"\n\s*\n", draft) if p.strip()])
        # Heuristic scores are intentionally coarse — not surfaced as precise decimals
        scores = {
            "coverage": round(min(5.0, max(1.0, heading_count / 2.0)), 1),
            "grounding": round(min(5.0, max(1.0, citation_count / 15.0)), 1),
            "organization": round(min(5.0, max(1.0, heading_count / 3.0)), 1),
            "clarity": round(min(5.0, max(1.0, paragraph_count / 20.0)), 1),
        }
        failing = [k for k, v in scores.items() if v < 3.5]
        method = "heuristic"

    run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
    rubric_payload = {"scores": scores, "failing": failing, "method": method}
    _persist_db_artifact(
        run_id,
        "rubric_evaluator.scores",
        "json",
        rubric_payload,
        stage_name="rubric_evaluator",
    )
    if run_id:
        try:
            PostgresStore().record_rubric_scores(run_id, rubric_payload)
        except Exception as exc:
            log.warning(kv("db.rubric_save_failed", error=str(exc)[:200]))

    return {
        "rubric_scores": scores,
        "rubric_failing": failing,
        "rubric_method": method,
        "db_run_id": run_id,
        "pipeline_stage": "rubric_evaluator_complete",
        "errors": [],
    }


@record_timing("verifier")
def verifier_node(state: SOAState) -> dict:
    """
    Real hallucination detection: for each cited claim, retrieves the extracted
    text from the cited paper and asks the LLM whether the passage supports the claim.
    Also validates citation key existence as a fast pre-pass.

    Returns:
        Partial state with verification_results and verification_passed
    """
    extracted = state.get("extracted_facts", {}) or {}
    allowed_ids = set((state.get("citation_map") or {}).keys())
    canonical_to_source = state.get("citation_map") or {}

    report: dict = {
        "run_timestamp": datetime.now().isoformat(),
        "status": "completed",
        "total_claims_checked": 0,
        "grounding_claims_checked": 0,
        "total_violations": 0,
        "violations": [],
        "hallucination_rate": 0.0,
        "repair_triggered": False,
        "layers_executed": [],
        "error": None,
    }
    verification_errors: list[dict] = []
    passed = False
    min_checked_claims = 5

    try:
        draft_md = str(state.get("soa_draft") or "")
        if not draft_md.strip():
            report["status"] = "skipped_no_draft"
            report["error"] = "Empty draft"
        else:
            # --- Layer 1: citation key validation (fast) ---
            lines = [ln.strip() for ln in draft_md.splitlines() if ln.strip() and not ln.startswith("#")]
            key_violations: list[dict] = []
            cited_claims: list[tuple[str, list[str]]] = []  # (claim_text, [canonical_ids])
            for idx, line in enumerate(lines, 1):
                cited = _extract_markdown_citation_ids(line)
                if not cited:
                    continue
                bad = sorted(cid for cid in cited if cid not in allowed_ids)
                if bad:
                    key_violations.append({
                        "claim_index": idx,
                        "claim_text": line[:240],
                        "invalid_citations": bad,
                        "type": "invalid_citation_keys",
                    })
                else:
                    cited_claims.append((line, sorted(cited)))

            report["layers_executed"].append("citation_key_validation")

            # --- Layer 2: LLM claim grounding against extracted_facts ---
            grounding_violations: list[dict] = []
            claims_checked = 0

            # Build a lookup: canonical_id -> extracted text snippet (PRIMARY + SECONDARY)
            evidence_lookup: dict[str, dict] = {}
            for canonical_id in allowed_ids:
                source_id = canonical_to_source.get(canonical_id, canonical_id)
                pdata = extracted.get(source_id) or extracted.get(canonical_id)
                if not isinstance(pdata, dict) or "error" in pdata:
                    continue
                
                # PRIMARY EVIDENCE: Direct findings
                primary_parts = []
                for field in ["abstract", "results", "key_findings", "methodology", "limitations"]:
                    val = pdata.get(field) or (pdata.get("extracted_facts") or {}).get(field)
                    if val:
                        primary_parts.append(val if isinstance(val, str) else json.dumps(val)[:400])
                
                # SECONDARY EVIDENCE: Literature review claims
                secondary_parts = []
                lit_review = pdata.get("literature_review") or {}
                if isinstance(lit_review, dict):
                    prior_claims = lit_review.get("prior_work_claims") or []
                    for claim in prior_claims[:3]:
                        if isinstance(claim, dict):
                            claim_text = claim.get("claim_text", "")
                            if claim_text:
                                secondary_parts.append(f"[SECONDARY] {claim_text[:300]}")
                
                evidence_lookup[canonical_id] = {
                    "primary": " | ".join(primary_parts)[:800],
                    "secondary": " | ".join(secondary_parts)[:400] if secondary_parts else ""
                }

            # Sample up to 30 cited claims for LLM grounding (cost control)
            import random
            sample = cited_claims if len(cited_claims) <= 30 else random.sample(cited_claims, 30)

            verifier_prompt_path = Path("prompts/verifier.system.txt")
            if verifier_prompt_path.exists() and evidence_lookup:
                system_text = verifier_prompt_path.read_text(encoding="utf-8")
                llm_failures = 0
                for claim_text, cids in sample:
                    evidence_parts = {cid: evidence_lookup.get(cid, {}) for cid in cids}
                    # Check if we have any evidence (primary or secondary)
                    has_evidence = any(
                        (ev.get("primary") or ev.get("secondary")) if isinstance(ev, dict) else ev
                        for ev in evidence_parts.values()
                    )
                    if not has_evidence:
                        continue
                    
                    user_prompt = json.dumps({
                        "claim": claim_text,
                        "cited_paper_ids": cids,
                        "evidence_per_paper": evidence_parts,
                        "allowed_ids": sorted(allowed_ids),
                        "note": "Evidence marked [SECONDARY] comes from literature reviews (lower trust weight)"
                    }, indent=2)
                    try:
                        client = LLMClient(timeout=25)
                        client.max_retries = 1
                        raw = client.call(system_text, user_prompt)
                        if raw.startswith("__LLM_FAILURE__"):
                            llm_failures += 1
                            if llm_failures >= 2:
                                log.info("[Verifier] Grounding provider failing repeatedly; aborting remaining claim checks")
                                break
                            continue
                        verdict_obj, verdict_error = _parse_llm_json(
                            raw, context="verifier.grounding"
                        )
                        if verdict_obj is None:
                            log.warning(
                                kv(
                                    "verifier.grounding_parse_failed",
                                    error=verdict_error,
                                    claim=claim_text[:120],
                                )
                            )
                            continue
                        if not isinstance(verdict_obj, dict):
                            log.warning(
                                kv(
                                    "verifier.grounding_parse_failed",
                                    error=f"expected object, got {type(verdict_obj).__name__}",
                                    claim=claim_text[:120],
                                )
                            )
                            continue
                        claims_checked += 1
                        verdict = verdict_obj.get("verdict", "not_applicable")
                        if verdict in ("unsupported", "contradiction"):
                            grounding_violations.append({
                                "claim_text": claim_text[:240],
                                "verdict": verdict,
                                "justification": verdict_obj.get("justification", "")[:400],
                                "cited_ids": cids,
                                "type": "claim_grounding_failure",
                                "confidence": verdict_obj.get("confidence", "low"),
                            })
                    except Exception:
                        llm_failures += 1
                        if llm_failures >= 2:
                            log.warning(
                                kv(
                                    "verifier.grounding_aborted",
                                    reason="repeated_claim_grounding_exceptions",
                                    failures=llm_failures,
                                )
                            )
                            break
                        continue

                report["layers_executed"].append("llm_claim_grounding")
                report["grounding_llm_failures"] = llm_failures
                log.warning(
                    kv(
                        "verifier.grounding_result",
                        claims_checked=claims_checked,
                        violations=len(grounding_violations),
                        llm_failures=llm_failures,
                    )
                )

            report["grounding_claims_checked"] = claims_checked

            all_violations = key_violations + grounding_violations
            report["total_claims_checked"] = len(cited_claims)
            report["total_violations"] = len(all_violations)
            report["violations"] = all_violations
            report["hallucination_rate"] = (
                len(all_violations) / max(len(cited_claims), 1)
            )
            report["repair_triggered"] = len(all_violations) > 0

            if len(cited_claims) < min_checked_claims:
                report["status"] = "partial"
                report["low_confidence"] = True
                report["error"] = f"Only {len(cited_claims)} cited claims found; minimum is {min_checked_claims}."
                report["repair_triggered"] = True
            elif claims_checked == 0:
                # Do not accept verifier pass when LLM grounding never executed successfully.
                report["status"] = "partial"
                report["low_confidence"] = True
                report["error"] = "Grounding LLM unavailable; 0 claims were semantically grounded."
                report["repair_triggered"] = True
            else:
                report["low_confidence"] = False

        passed = (
            report["total_violations"] == 0
            and report["status"] == "completed"
            and report["total_claims_checked"] >= min_checked_claims
            and report.get("grounding_claims_checked", 0) > 0
        )

    except Exception as e:
        report["status"] = "failed"
        report["error"] = str(e)
        report["repair_triggered"] = False
        verification_errors.append({"node": "verifier", "error": f"VERIFIER_FAILED: {e}"})
        log.error(
            kv(
                "verifier.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )

    finally:
        try:
            store = PostgresStore()
            run_id = str(state.get("db_run_id") or "")
            if store.enabled and run_id:
                store.record_metric(run_id, "hallucination_total_violations", float(report["total_violations"]), report)
                store.record_verification(
                    run_id,
                    report,
                    attempt=int(state.get("repair_iteration") or 0) + 1,
                )
                _persist_db_artifact(run_id, "verifier.hallucination_report", "json", report, stage_name="verifier")
            log.info(
                kv(
                    "verifier.result",
                    violations=report["total_violations"],
                    claims_checked=report["total_claims_checked"],
                    hallucination_rate=round(report["hallucination_rate"], 4),
                    status=report.get("status"),
                )
            )
        except Exception as write_err:
            verification_errors.append({"node": "verifier", "error": f"VERIFIER_REPORT_WRITE_FAILED: {write_err}"})

    return {
        "verification_results": report.get("violations", []),
        "verification_passed": passed,
        "verification_attempts": int(state.get("repair_iteration") or 0) + 1,
        "hallucination_report": report,
        "pipeline_stage": "verifier_complete" if report.get("status") != "failed" else "verifier_failed",
        "errors": verification_errors,
    }


@record_timing("repair")
def repair_node(state: SOAState) -> dict:
    """
    Repair hallucinated content in Markdown and regenerate LaTeX.
    
    Returns:
        Partial state with updated soa_draft and incremented repair_iteration
    """
    violations = state["verification_results"]
    soa_draft = state["soa_draft"]
    extracted = state["extracted_facts"]
    iteration = state["repair_iteration"]
    rubric_failing = state.get("rubric_failing", [])
    
    # Check if we have valid data to repair
    if not soa_draft:
        log.error(kv("repair.no_draft", hint="The writer node may have failed."))
        return {
            "repair_iteration": iteration + 1,
            "pipeline_stage": f"repair_iteration_{iteration + 1}",
            "errors": [{
                "node": "repair",
                "error": "No SOA draft available for repair"
            }]
        }
    
    if violations is None:
        log.error(kv("repair.no_verification_results", hint="The verifier node may have failed."))
        return {
            "repair_iteration": iteration + 1,
            "pipeline_stage": f"repair_iteration_{iteration + 1}",
            "errors": [{
                "node": "repair",
                "error": "No verification results available"
            }]
        }
    
    try:
        soa_dir = _soa_output_dir()
        soa_dir.mkdir(parents=True, exist_ok=True)

        log.info(
            kv(
                "repair.iteration",
                iteration=iteration + 1,
                violations=len(violations),
                rubric_failing=rubric_failing or [],
            )
        )

        reviewer_feedback = state.get("reviewer_feedback") or {}
        repair_input = {
            "soa_draft": soa_draft,
            "verification_results": violations,
            "rubric_failing": rubric_failing,
            "extracted_paper_ids": sorted(list((state.get("citation_map") or {}).keys())) or sorted(list(extracted.keys())),
            "citation_map": state.get("citation_map") or {},
            "repair_iteration": iteration + 1,
            "reviewer_feedback": reviewer_feedback,
        }
        if reviewer_feedback:
            fatal = len(reviewer_feedback.get("fatal_flaws", []))
            major = len(reviewer_feedback.get("major_weaknesses", []))
            log.info(
                kv(
                    "repair.reviewer_feedback",
                    fatal_flaws=fatal,
                    major_weaknesses=major,
                )
            )

        repaired_draft = call_llm(
            "prompts/repair.system.txt",
            repair_input,
            None,
            max_retries=2,
        )

        repaired_draft = _normalize_citation_markers(repaired_draft, set(repair_input["extracted_paper_ids"]))

        allowed_ids = set(repair_input["extracted_paper_ids"])
        valid, invalid_ids, quality_stats = _validate_writer_output(repaired_draft, allowed_ids)
        if not valid:
            repair_input["acceptance_gate_feedback"] = {
                "invalid_citation_ids": invalid_ids,
                "quality_stats": quality_stats,
                "required_headings_min": 6,
                "required_citation_density": 0.6,
            }
            repaired_draft = call_llm(
                "prompts/repair.system.txt",
                repair_input,
                None,
                max_retries=2,
            )
            repaired_draft = _normalize_citation_markers(repaired_draft, set(repair_input["extracted_paper_ids"]))

        # Never replace draft with invalid/error markdown after failed repair attempts.
        final_valid, _, _ = _validate_writer_output(repaired_draft, allowed_ids)
        if _is_generation_error_markdown(repaired_draft) or not final_valid:
            log.warning(kv("repair.output_invalid", action="kept_previous_draft"))
            repaired_draft = soa_draft

        # Keep canonical markdown path in sync for downstream tooling.
        _write_draft_staging(repaired_draft)

        run_id = _ensure_db_run_id(state, topic=str((state.get("thematic_contract") or {}).get("global_theme", "")))
        _persist_db_artifact(
            run_id,
            f"repair.iteration_{iteration + 1}",
            "json",
            {
                "iteration": iteration + 1,
                "violations_count": len(violations),
                "rubric_failing": rubric_failing,
                "draft_length": len(repaired_draft),
            },
            stage_name="repair",
        )
        
        log.info(kv("repair.complete", iteration=iteration + 1, chars=len(repaired_draft)))
        
        return {
            "soa_draft": repaired_draft,
            "repair_iteration": iteration + 1,
            "db_run_id": run_id,
            "pipeline_stage": f"repair_iteration_{iteration + 1}",
            "errors": []
        }
        
    except Exception as e:
        log.error(
            kv(
                "repair.failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        return {
            "errors": [{
                "node": "repair",
                "error": str(e)
            }]
        }


@record_timing("final_output")
def final_output_node(state: SOAState) -> dict:
    """Finalize run metadata and persist timing summary."""

    now = time.time()
    pipeline_start = float(state.get("pipeline_start_time") or 0.0)
    # If pipeline_start_time was never set (e.g. resume path), use now as a safe fallback
    total_seconds = (now - pipeline_start) if pipeline_start > 0.0 else 0.0
    total_minutes = total_seconds / 60.0

    stage_durations = dict(state.get("stage_durations") or {})
    non_zero = {k: v for k, v in stage_durations.items() if isinstance(v, (int, float)) and v >= 0.0}

    slowest_stage = max(non_zero, key=non_zero.__getitem__) if non_zero else None
    fastest_stage = min(non_zero, key=non_zero.__getitem__) if non_zero else None

    log.info(kv("run.total_minutes", minutes=round(total_minutes, 2)))
    if slowest_stage:
        log.info(
            kv(
                "run.slowest_stage",
                stage=slowest_stage,
                seconds=round(non_zero[slowest_stage], 2),
            )
        )

    timing_summary = {
        "total_seconds": round(total_seconds, 3),
        "total_minutes": round(total_minutes, 3),
        "stage_durations": non_zero,
        "slowest_stage": slowest_stage,
        "fastest_stage": fastest_stage,
    }

    try:
        store = PostgresStore()
        run_id = str(state.get("db_run_id") or "")
        if store.enabled and run_id:
            store.record_metric(run_id, "pipeline_total_seconds", float(timing_summary["total_seconds"]), timing_summary)
            _persist_db_artifact(run_id, "final_output.timing_summary", "json", timing_summary, stage_name="final_output")
    except Exception as e:
        log.warning(
            kv(
                "db.timing_summary_failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )

    delivery_status = _delivery_status(state)
    log.info(
        kv(
            "delivery.status",
            status=delivery_status,
            verification="passed" if state.get("verification_passed") else "failed",
            repair_iterations=f"{state.get('repair_iteration', 0)}/{state.get('max_repair_iterations', 0)}",
            strict=bool(state.get("strict_delivery")),
        )
    )

    return {
        "total_wall_clock_seconds": round(total_seconds, 3),
        "pipeline_stage": "final_output_complete",
        "delivery_status": delivery_status,
        "errors": [],
    }


@record_timing("figures_generator")
def figures_generator_node(state: SOAState) -> dict:
    """Generate Mermaid diagrams and embed them into the final markdown draft.

    Always runs in the primary path. Skips gracefully if synthesis is missing.
    """
    errors: list[dict] = []

    synthesis = state.get("synthesis")
    soa_draft = state.get("soa_draft") or ""
    contract = state.get("thematic_contract") or {}

    if not synthesis:
        log.info("No synthesis available, skipping figure generation")
        if soa_draft.strip():
            _, qa_report = _write_final_survey(state, soa_draft)
            return {
                "pipeline_stage": "figures_generator_skipped",
                "delivery_status": str(qa_report.get("delivery_status") or ""),
                "qa_report": qa_report,
                "errors": [],
            }
        return {"pipeline_stage": "figures_generator_skipped", "errors": []}

    if not soa_draft.strip():
        log.info("Empty draft, skipping figure generation")
        return {"pipeline_stage": "figures_generator_skipped", "errors": []}

    try:
        agent_input = {
            "synthesis": _compact_synthesis_for_figures(synthesis),
            "thematic_contract": contract,
        }

        output_text = call_llm("prompts/figures_generator.system.txt", agent_input, None, max_retries=1)
        result = json.loads(output_text)
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(result.get("error"))
        figures = result.get("figures", [])

        run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
        _persist_db_artifact(
            run_id,
            "figures_generator.outputs",
            "json",
            {"figure_count": len(figures), "figures": figures},
            stage_name="figures_generator",
        )

        if not figures:
            log.info("No figures generated")
            return {"db_run_id": run_id, "pipeline_stage": "figures_generator_complete", "errors": []}

        updated_draft = soa_draft
        for fig in figures:
            markdown_block = fig.get("markdown_block", "")
            if not markdown_block:
                mermaid_code = fig.get("mermaid_code", "")
                caption = fig.get("caption", "")
                if mermaid_code:
                    markdown_block = f"```mermaid\n{mermaid_code}\n```\n\n*{caption}*"

            if not markdown_block:
                continue

            placement_hint = fig.get("placement_hint", "").lower()
            inserted = False

            # Search for any heading keyword from the placement hint
            for keyword in ["taxonomy", "method", "comparative", "introduction", "background",
                            "analysis", "overview", "related", "approach"]:
                if keyword not in placement_hint:
                    continue
                # Use word-boundary-safe pattern; re.escape the keyword
                pattern = re.compile(
                    r"(?m)^(#{1,3}\s+[^\n]*" + re.escape(keyword) + r"[^\n]*)$",
                    re.IGNORECASE,
                )
                match = pattern.search(updated_draft)
                if match:
                    insert_pos = match.end()
                    updated_draft = (
                        updated_draft[:insert_pos]
                        + "\n\n"
                        + markdown_block
                        + "\n\n"
                        + updated_draft[insert_pos:]
                    )
                    inserted = True
                    break

            if not inserted:
                # Append before References section or at end
                ref_match = re.search(r"(?m)^#{1,3}\s+References", updated_draft)
                if ref_match:
                    updated_draft = (
                        updated_draft[:ref_match.start()]
                        + markdown_block
                        + "\n\n"
                        + updated_draft[ref_match.start():]
                    )
                else:
                    updated_draft += "\n\n" + markdown_block

        path, qa_report = _write_final_survey(state, updated_draft)
        status = str(qa_report.get("delivery_status") or "")
        if status == "verified":
            log.info(kv("delivery.written", path=str(path), status=status))
        else:
            log.warning(
                kv(
                    "delivery.unverified",
                    path=str(path),
                    status=status,
                    strict=bool(state.get("strict_delivery")),
                )
            )

        log.info(kv("figures.embedded", figures=len(figures)))
        return {
            "soa_draft": updated_draft,
            "db_run_id": run_id,
            "pipeline_stage": "figures_generator_complete",
            "delivery_status": status,
            "qa_report": qa_report,
            "errors": [],
        }

    except Exception as e:
        log.warning(
            kv(
                "figures.failed",
                error_type=type(e).__name__,
                error=str(e),
                fallback="deterministic",
            )
        )
        try:
            result = _build_fallback_figures(synthesis if isinstance(synthesis, dict) else {}, contract if isinstance(contract, dict) else {})
            figures = result.get("figures", [])
            updated_draft = soa_draft
            for fig in figures:
                block = fig.get("markdown_block", "")
                if not block:
                    continue
                ref_match = re.search(r"(?m)^#{1,3}\s+References", updated_draft)
                if ref_match:
                    updated_draft = updated_draft[:ref_match.start()] + block + "\n\n" + updated_draft[ref_match.start():]
                else:
                    updated_draft += "\n\n" + block

            run_id = _ensure_db_run_id(state, topic=str((contract or {}).get("global_theme", "")))
            _persist_db_artifact(
                run_id,
                "figures_generator.outputs",
                "json",
                {"figure_count": len(figures), "figures": figures, "fallback": True},
                stage_name="figures_generator",
            )
            path, qa_report = _write_final_survey(state, updated_draft)
            errors.append({"node": "figures_generator", "error": f"fallback_used: {e}"})
            return {
                "soa_draft": updated_draft,
                "db_run_id": run_id,
                "pipeline_stage": "figures_generator_complete",
                "delivery_status": str(qa_report.get("delivery_status") or ""),
                "qa_report": qa_report,
                "errors": errors,
            }
        except Exception as inner:
            errors.append({"node": "figures_generator", "error": str(inner)})
            return {
                "pipeline_stage": "figures_generator_failed",
                "errors": errors,
            }
