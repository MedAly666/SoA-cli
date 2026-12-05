#!/usr/bin/env python3
"""
SurGen: Multi-Agent Survey Generator

Production-grade pipeline using LangGraph for fault-tolerant orchestration.
Automatically generates academically rigorous surveys from research papers.
"""

import os
import sys
import json  # Keep for state serialization compatibility
import time
import shutil
import re
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

from src.graph.builder import compile_graph
from src.graph.state import SOAState
from src.storage import PostgresStore
from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger('__name__')


def _checkpoint_path(thread_id: str) -> Path:
    """Return checkpoint file path for a thread id."""
    cp_dir = Path(".checkpoints")
    cp_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", thread_id)
    return cp_dir / f"{safe}.json"


def _save_checkpoint_state(thread_id: str, state: dict) -> None:
    """Persist full pipeline state to disk after each stage."""
    cp = _checkpoint_path(thread_id)
    payload = {
        "saved_at": time.time(),
        "thread_id": thread_id,
        "state": state,
    }
    with open(cp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def _load_checkpoint_state(thread_id: str) -> Optional[dict]:
    """Load previously saved state for resume mode."""
    cp = _checkpoint_path(thread_id)
    if not cp.exists():
        return None
    with open(cp, "r", encoding="utf-8") as f:
        payload = json.load(f)
    state = payload.get("state")
    return state if isinstance(state, dict) else None


def load_paper_paths(papers_dir: str = "papers", allow_empty: bool = False) -> list[str]:
    """Load all PDF paths from papers directory."""
    papers_path = Path(papers_dir)
    if not papers_path.exists():
        if allow_empty:
            # Create directory if it doesn't exist
            papers_path.mkdir(parents=True, exist_ok=True)
            return []
        raise FileNotFoundError(f"Papers directory not found: {papers_dir}")
    
    pdf_files = list(papers_path.glob("*.pdf"))
    
    if not pdf_files:
        if allow_empty:
            return []
        raise FileNotFoundError(f"No PDF files found in {papers_dir}")
    
    return [str(p.absolute()) for p in sorted(pdf_files)]


def clear_artifacts():
    """
    Clear all artifacts while preserving directory structure and .gitkeep files.
    Removes all files from artifacts/ subdirectories but keeps the folders themselves.
    """
    import shutil
    
    artifacts_dir = Path("artifacts")
    if not artifacts_dir.exists():
        log.info(kv("clean.no_artifacts"))
        return

    log.info(kv("clean.start", artifacts_dir=str(artifacts_dir)))
    
    # Directories to clean
    subdirs_to_clean = [
        "states",
        "prisma",
        "reader",
        "extracted",
        "extracted_facts",
        "extracted_filtered",
        "extractions",
        "critic",
        "clusters",
        "synthesis",
        "soa",
        "vector_db"
    ]
    
    files_deleted = 0

    # Clean each subdirectory
    for subdir in subdirs_to_clean:
        subdir_path = artifacts_dir / subdir
        if subdir_path.exists():
            # Delete all files except .gitkeep
            for item in subdir_path.iterdir():
                if item.is_file() and item.name != ".gitkeep":
                    try:
                        item.unlink()
                        files_deleted += 1
                    except Exception as e:
                        log.warning(kv("clean.delete_failed", path=str(item), error=str(e)))
                elif item.is_dir():
                    # Recursively delete subdirectories (e.g., temp files)
                    try:
                        shutil.rmtree(item)
                        files_deleted += 1
                    except Exception as e:
                        log.warning(kv("clean.delete_failed", path=str(item), error=str(e)))

    # Also clean root-level files in artifacts/ (except .gitkeep)
    for item in artifacts_dir.iterdir():
        if item.is_file() and item.name != ".gitkeep":
            try:
                item.unlink()
                files_deleted += 1
            except Exception as e:
                log.warning(kv("clean.delete_failed", path=str(item), error=str(e)))

    log.info(kv("clean.complete", files_deleted=files_deleted))


def load_existing_artifacts(paper_paths: list[str]) -> tuple[dict, dict, dict, list[str]]:
    """
    Load existing artifacts and identify unprocessed papers.
    
    Args:
        paper_paths: List of all PDF paths
    
    Returns:
        Tuple of (reader_outputs, extracted_facts, critic_assessments, unprocessed_paper_paths)
    """
    reader_outputs = {}
    extracted_facts = {}
    critic_assessments = {}
    unprocessed_paths = []
    
    for path in paper_paths:
        paper_id = Path(path).stem
        
        # Check for existing artifacts (JSON only)
        reader_file = Path(f"artifacts/reader/{paper_id}.json")
        extracted_file = Path(f"artifacts/extracted/{paper_id}.json")
        critic_file = Path(f"artifacts/critic/{paper_id}.json")
        
        # Load reader output if exists
        if reader_file.exists():
            try:
                with open(reader_file, 'r', encoding='utf-8') as f:
                    reader_outputs[paper_id] = json.load(f)
            except (json.JSONDecodeError, IOError, Exception) as e:
                log.warning(
                    kv("artifact.corrupted", stage="reader", paper_id=paper_id, error=str(e))
                )
                unprocessed_paths.append(path)
                continue
        else:
            unprocessed_paths.append(path)
            continue
        
        # Load extracted facts if exists
        if extracted_file.exists():
            try:
                with open(extracted_file, 'r', encoding='utf-8') as f:
                    extracted_facts[paper_id] = json.load(f)
            except (json.JSONDecodeError, IOError, Exception) as e:
                log.warning(
                    kv("artifact.corrupted", stage="extractor", paper_id=paper_id, error=str(e))
                )
                if path not in unprocessed_paths:
                    unprocessed_paths.append(path)
                continue
        else:
            if path not in unprocessed_paths:
                unprocessed_paths.append(path)
            continue
        
        # Load critic assessment if exists
        if critic_file.exists():
            try:
                with open(critic_file, 'r', encoding='utf-8') as f:
                    critic_assessments[paper_id] = json.load(f)
            except (json.JSONDecodeError, IOError, Exception) as e:
                log.warning(
                    kv("artifact.corrupted", stage="critic", paper_id=paper_id, error=str(e))
                )
                if path not in unprocessed_paths:
                    unprocessed_paths.append(path)
    
    return reader_outputs, extracted_facts, critic_assessments, unprocessed_paths


def create_initial_state(
    paper_paths: list[str], 
    max_repair: int = 3,
    existing_reader: Optional[dict] = None,
    existing_extracted: Optional[dict] = None,
    existing_critic: Optional[dict] = None,
    prisma_metadata: Optional[dict] = None,
    strict_delivery: bool = False,
) -> SOAState:
    """
    Create initial state for the graph.
    
    Args:
        paper_paths: List of PDF file paths (only unprocessed papers)
        max_repair: Maximum repair iterations
        existing_reader: Pre-loaded reader outputs
        existing_extracted: Pre-loaded extracted facts
        existing_critic: Pre-loaded critic assessments
        prisma_metadata: PRISMA search methodology metadata (if papers auto-fetched)
    
    Returns:
        Initial state dictionary
    """
    return {
        # Inputs
        "thematic_contract": {},
        "paper_paths": paper_paths,
        "max_repair_iterations": max_repair,

        # Collections (may have pre-loaded data)
        "reader_outputs": existing_reader or {},
        "extracted_facts": existing_extracted or {},
        "critic_assessments": existing_critic or {},
        "errors": [],

        # Single values
        "embeddings": None,
        "raw_clusters": None,
        "clusters": None,
        "synthesis": None,
        "synthesis_paper_coverage": 0.0,
        "generated_tables": None,
        "soa_draft": None,
        "citation_map": {},
        "db_run_id": "",
        "prisma_metadata": prisma_metadata,
        "citation_graph": None,

        # Quality signals
        "rubric_scores": {},
        "rubric_failing": [],
        "rubric_method": "",
        "reflector_feedback": {},
        "reflector_passed_level": 0,
        "reflector_rewrite_attempts": 0,
        "reviewer_feedback": None,

        # Verification
        "verification_results": None,
        "verification_passed": False,
        "verification_attempts": 0,
        "hallucination_report": {},
        "repair_iteration": 0,

        # Delivery
        "delivery_status": "",
        "strict_delivery": strict_delivery,
        "qa_report": {},

        # Timing
        "pipeline_start_time": 0.0,
        "stage_start_times": {},
        "stage_durations": {},
        "total_wall_clock_seconds": 0.0,

        # Metadata
        "pipeline_stage": "initialized",
        "total_papers": len(paper_paths) + len(existing_reader or {}),
        "processed_papers": len(existing_reader or {}),
    }


def _run_config() -> dict:
    """Effective run configuration recorded in ``runs.config``."""
    return {
        "llm_style": os.getenv("LLM_API_STYLE", "openai"),
        "llm_model": os.getenv("LLM_MODEL", ""),
        "llm_base": os.getenv("LLM_API_BASE", ""),
        "llm_timeout_seconds": int(os.getenv("LLM_TIMEOUT", "120")),
        "llm_max_tokens": int(os.getenv("LLM_MAX_TOKENS", "8192")),
        "max_pdf_chars": int(os.getenv("MAX_PDF_CHARS", "30000")),
        "max_workers": int(os.getenv("MAX_WORKERS", "10")),
        "include_tables_in_text": os.getenv("INCLUDE_TABLES_IN_TEXT", "true").lower()
        == "true",
        "use_semantic_pdf": os.getenv("USE_SEMANTIC_PDF", "true").lower() == "true",
    }


def _resolve_db_topic() -> str:
    """Read the theme title from the thematic contract on disk, if present."""
    for name in ("thematic_contract.json", "THEMATIC_CONTRACT.json"):
        path = Path(name)
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            for key in ("global_theme", "theme", "topic", "title"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def _install_db_llm_sink(store, run_id: str) -> None:
    """Persist one ``llm_calls`` row per LLM call for the active run."""
    try:
        from src.llm_client import set_call_sink
    except Exception:
        return
    if not (store and store.enabled and run_id):
        set_call_sink(None)
        return

    def sink(record: dict) -> None:
        record["run_id"] = run_id
        store.record_llm_call(record)

    set_call_sink(sink)


def _persist_run_telemetry(store, final_state: dict, thread_id: str) -> None:
    """Write run status, node timings and errors to PostgreSQL."""
    run_id = str(final_state.get("db_run_id") or "")
    if not (store and store.enabled and run_id):
        return
    errors = final_state.get("errors") or []
    status = "failed" if final_state.get("pipeline_stage") == "failed" else "completed"
    try:
        store.update_run_stats(
            run_id,
            thread_id=thread_id,
            pipeline_stage=str(final_state.get("pipeline_stage") or ""),
            wall_clock_seconds=final_state.get("total_wall_clock_seconds"),
            verification_passed=bool(final_state.get("verification_passed")),
            repair_iterations=int(final_state.get("repair_iteration") or 0),
            repair_max_iterations=int(final_state.get("max_repair_iterations") or 0),
            error_count=len(errors),
            papers_total=int(final_state.get("total_papers") or 0),
            papers_processed=int(final_state.get("processed_papers") or 0),
            config=_run_config(),
        )
        for stage, seconds in (final_state.get("stage_durations") or {}).items():
            try:
                store.record_node_timing(run_id, str(stage), float(seconds))
            except Exception:
                continue
        for err in errors:
            if isinstance(err, dict):
                store.record_run_error(
                    run_id,
                    str(err.get("node") or "unknown"),
                    str(err.get("error") or ""),
                    severity="critical" if err.get("fatal") else "error",
                    detail=err,
                )
            else:
                store.record_run_error(run_id, "unknown", str(err))
        store.finalize_run(run_id, status)
        log.info(kv("db.telemetry_saved", run_id=run_id, nodes=len(final_state.get("stage_durations") or {}), errors=len(errors)))
    except Exception as exc:
        log.warning(kv("db.telemetry_failed", run_id=run_id, error=str(exc)[:300]))


def _write_run_summary(
    final_state: dict,
    thread_id: str,
    store=None,
    output_dir: Path | str | None = None,
) -> Path:
    """Write a machine-readable run summary and log a timing table.

    The summary contains node timings, errors, LLM call statistics and the
    run configuration. It is written to ``logs/run_summary.json`` unless
    ``output_dir`` is supplied (used by tests to avoid clobbering a real run).
    """
    from src.llm_client import get_llm_stats

    stage_durations = dict(final_state.get("stage_durations") or {})
    errors = final_state.get("errors") or []
    llm_stats = get_llm_stats()

    error_counts: dict[str, int] = {}
    for err in errors:
        node = err.get("node", "unknown") if isinstance(err, dict) else "unknown"
        error_counts[node] = error_counts.get(node, 0) + 1

    summary = {
        "thread_id": thread_id,
        "run_id": final_state.get("db_run_id"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "pipeline_stage": final_state.get("pipeline_stage"),
        "papers": {
            "processed": final_state.get("processed_papers", 0),
            "total": final_state.get("total_papers", 0),
        },
        "corpus": {
            "min_papers": final_state.get("corpus_min_papers"),
            "too_small": bool(
                final_state.get("corpus_min_papers")
                and 0
                < int(final_state.get("total_papers", 0) or 0)
                < int(final_state.get("corpus_min_papers") or 0)
            ),
        },
        "verification_passed": bool(final_state.get("verification_passed")),
        "verification_attempts": final_state.get("verification_attempts", 0),
        "repair": {
            "iterations": final_state.get("repair_iteration", 0),
            "max_iterations": final_state.get("max_repair_iterations", 0),
        },
        "delivery": {
            "status": final_state.get("delivery_status") or "",
            "strict": bool(final_state.get("strict_delivery")),
            "qa": final_state.get("qa_report") or {},
        },
        "timings_seconds": {
            stage: round(float(duration), 2)
            for stage, duration in sorted(
                stage_durations.items(), key=lambda kv: -float(kv[1])
            )
        },
        "wall_clock_seconds": final_state.get("total_wall_clock_seconds"),
        "config": _run_config(),
        "errors": {
            "count": len(errors),
            "by_node": error_counts,
            "items": [
                {
                    "node": err.get("node", "unknown"),
                    "error": str(err.get("error", ""))[:1000],
                }
                if isinstance(err, dict)
                else {"node": "unknown", "error": str(err)[:1000]}
                for err in errors
            ],
        },
        "llm": llm_stats,
    }

    summary_dir = Path(output_dir) if output_dir is not None else Path("logs")
    summary_path = summary_dir / "run_summary.json"
    try:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as exc:
        log.warning(kv("summary.write_failed", path=str(summary_path), error=str(exc)))

    # Human-readable timing table.
    durations = summary["timings_seconds"]
    if durations:
        log.info("")
        log.info("Node timings")
        log.info(f"{'node':<28}{'seconds':>10}")
        log.info("-" * 38)
        for stage, duration in durations.items():
            log.info(f"{stage:<28}{duration:>10.2f}")
        log.info("-" * 38)
        log.info(f"{'total (node sum)':<28}{sum(durations.values()):>10.2f}")

    if llm_stats.get("calls"):
        log.info("")
        log.info("LLM usage")
        log.info(
            kv(
                "llm.summary",
                calls=llm_stats.get("calls"),
                attempts=llm_stats.get("attempts"),
                retries=llm_stats.get("retries"),
                failures=llm_stats.get("failures"),
                prompt_chars=llm_stats.get("prompt_chars"),
                response_chars=llm_stats.get("response_chars"),
                api_seconds=llm_stats.get("total_seconds"),
            )
        )

    log.info(kv("summary.written", path=str(summary_path)))
    return summary_path


def run_pipeline(
    papers_dir: str = "papers",
    max_repair: int = 3,
    thread_id: str = "default",
    resume: bool = False,
    output_format: str = "markdown",
    strict_delivery: bool = False,
    min_papers: int = 12,
) -> dict:
    """
    Run the complete SOA pipeline with LangGraph.
    
    Args:
        papers_dir: Directory containing PDF papers
        max_repair: Maximum repair iterations
        thread_id: Unique ID for checkpointing
        resume: Whether to resume from checkpoint
        output_format: Output format (latex, markdown, docx, or all)
    
    Returns:
        Final state dictionary
    """
    
    log.info(kv("pipeline.start", papers_dir=papers_dir, max_repair=max_repair,
                thread_id=thread_id, resume=resume, output_format=output_format,
                strict_delivery=strict_delivery))

    all_paper_paths = load_paper_paths(papers_dir, allow_empty=True)

    prisma_metadata = None

    # If no papers found, trigger automatic paper search
    if not all_paper_paths:
        log.warning(kv("papers.none_found", papers_dir=papers_dir))
        log.info(kv("paper_search.triggered", reason="no_pdfs_found"))

        try:
            # Run paper search
            search_papers_command(auto_download=False)

            log.info(kv("paper_search.completed", action_required=True))
            log.info("Next steps: review paper_candidates.json -> set status approved/rejected "
                     "-> python surgen.py --download-papers -> python surgen.py")
            sys.exit(0)

        except Exception as e:
            log.exception(kv("paper_search.failed", error_type=type(e).__name__, error=str(e)))
            log.info(f"Alternatives: 1. Manually add PDFs to {papers_dir}/  "
                     "2. Run: python surged.py --search-papers")
            sys.exit(1)

    log.info(kv("papers.discovered", count=len(all_paper_paths), papers_dir=papers_dir))
    if 0 < len(all_paper_paths) < min_papers:
        log.warning(
            kv(
                "corpus.too_small",
                found=len(all_paper_paths),
                min_papers=min_papers,
                hint="The survey will read as a comparative review; run --search-papers or add PDFs.",
            )
        )

    # Enforce DB-first operation for all intermediate artifacts.
    store = PostgresStore()
    if not store.enabled:
        raise RuntimeError(
            "PostgreSQL is required in DB-first mode. Set SURGEN_DB_DSN and ensure psycopg is installed."
        )
    try:
        store.init_schema(Path("db/schema.sql"))
        log.info(kv("db.connected", schema="db/schema.sql"))
    except Exception as e:
        raise RuntimeError(f"Failed to initialize PostgreSQL schema: {e}")
    
    # DB mode processes from current paper set and keeps state in DB + in-memory graph state.
    unprocessed_paths = all_paper_paths
    existing_reader = {}
    existing_extracted = {}
    existing_critic = {}
    
    # Resolve the theme that owns this run's corpus. Citation labels are
    # allocated per theme, so a new theme starts again at P001.
    db_topic = _resolve_db_topic()
    db_theme_id = store.ensure_theme(db_topic or "default")
    if db_theme_id:
        log.info(kv("db.theme_resolved", theme_id=db_theme_id, topic=db_topic or "default"))

    # Compile graph
    log.info(kv("graph.compile"))
    app = compile_graph()
    
    # Create state with pre-loaded data
    config = {"configurable": {"thread_id": thread_id}}
    
    if not resume:
        log.info(kv("state.create"))

        initial_state = create_initial_state(
            unprocessed_paths,
            max_repair,
            existing_reader,
            existing_extracted,
            existing_critic,
            prisma_metadata,
            strict_delivery,
        )
        initial_state["pipeline_start_time"] = time.time()
        initial_state["stage_start_times"] = {}
        initial_state["stage_durations"] = {}
        initial_state["total_wall_clock_seconds"] = 0.0
        initial_state["db_run_id"] = store.ensure_run(topic=db_topic, theme_id=db_theme_id)
        initial_state["db_theme_id"] = db_theme_id
        initial_state["corpus_min_papers"] = min_papers
    else:
        log.info(kv("state.resume_requested", thread_id=thread_id))
        resumed = _load_checkpoint_state(thread_id)
        if resumed:
            initial_state = resumed
            log.info(kv("state.checkpoint_loaded", thread_id=thread_id,
                        stage=initial_state.get("pipeline_stage", "unknown")))
        else:
            log.warning(kv("state.checkpoint_missing", thread_id=thread_id))
            initial_state = create_initial_state(
                unprocessed_paths,
                max_repair,
                existing_reader,
                existing_extracted,
                existing_critic,
                prisma_metadata,
                strict_delivery,
            )
            initial_state["pipeline_start_time"] = time.time()
            initial_state["stage_start_times"] = {}
            initial_state["stage_durations"] = {}
            initial_state["total_wall_clock_seconds"] = 0.0
            initial_state["db_run_id"] = store.ensure_run(topic=db_topic, theme_id=db_theme_id)
        initial_state["db_theme_id"] = db_theme_id
        initial_state["corpus_min_papers"] = min_papers

    _install_db_llm_sink(store, str(initial_state.get("db_run_id") or ""))

    # Run graph
    log.info(kv("graph.execute", nodes=18))

    # Stream execution and save state after each stage for crash-safe resume.
    final_state = None
    try:
        for step_state in app.stream(initial_state, config, stream_mode="values"):
            if isinstance(step_state, dict):
                final_state = step_state
                _save_checkpoint_state(thread_id, final_state)
    except TypeError:
        # Fallback for older langgraph versions without this stream signature.
        final_state = app.invoke(initial_state, config)
        if isinstance(final_state, dict):
            _save_checkpoint_state(thread_id, final_state)

    if final_state is None:
        raise RuntimeError("Pipeline execution did not produce a final state")
    
    # ------------------------------------------------------------------
    # Run summary (structured, machine-readable, and human-readable)
    # ------------------------------------------------------------------
    _write_run_summary(final_state, thread_id, store)
    _persist_run_telemetry(store, final_state, thread_id)
    try:
        from src.llm_client import set_call_sink

        set_call_sink(None)
    except Exception:
        pass

    log.info("")
    log.info(kv("pipeline.complete"))

    stage = final_state.get("pipeline_stage", "unknown")
    processed = final_state.get("processed_papers", 0)
    total = final_state.get("total_papers", 0)
    errors = final_state.get("errors", []) or []
    verified = bool(final_state.get("verification_passed"))
    repair_iter = final_state.get("repair_iteration", 0)
    max_repair = final_state.get("max_repair_iterations", 0)

    log.info(
        kv(
            "run.result",
            stage=stage,
            papers=f"{processed}/{total}",
            errors=len(errors),
            verification="passed" if verified else "failed",
            repair_iterations=f"{repair_iter}/{max_repair}",
            delivery_status=final_state.get("delivery_status") or "",
            wall_clock_seconds=final_state.get("total_wall_clock_seconds"),
        )
    )
    log.info("")

    # Export the single final deliverable. The graph already writes it; fall
    # back to the in-memory draft only when the file is missing.
    soa_draft = final_state.get('soa_draft')
    if soa_draft:
        log.info(kv("export.start"))
        markdown_path = Path("output") / "survey.md"
        if not markdown_path.exists():
            from src.graph.nodes import _write_final_survey

            markdown_path, qa_report = _write_final_survey(final_state, str(soa_draft))
            log.info(
                kv(
                    "export.fallback_qa",
                    path=str(markdown_path),
                    status=qa_report.get("delivery_status"),
                )
            )
        chars = len(str(soa_draft))
        log.info(kv("export.complete", path=str(markdown_path), chars=chars))

    # Log errors if any
    if errors:
        log.warning(kv("run.errors", count=len(errors)))
        for i, err in enumerate(errors, 1):
            node = err.get("node", "unknown") if isinstance(err, dict) else "unknown"
            message = err.get("error", "unknown error") if isinstance(err, dict) else str(err)
            log.error(kv("run.error", index=i, node=node, error=message[:500]))

    # Automatic cleanup
    log.info(kv("cleanup.start"))
    try:
        from src.cleanup import cleanup_after_run
        cleanup_after_run(
            keep_survey=True,
            organize=True,
            run_id=final_state.get('db_run_id')
        )
        log.info(kv("cleanup.complete"))
    except Exception as e:
        log.warning(kv("cleanup.failed", error=str(e)))
    
    return final_state


def search_papers_command(auto_download: bool = False):
    """Execute paper search with PRISMA methodology."""
    from src.paper_fetcher import PRISMAPaperFetcher
    from src.theme_builder import ensure_theme_input, build_thematic_contract
    
    log.info(kv("paper_search.start"))

    # Ensure theme_input.json exists
    log.info(kv("paper_search.loading_contract"))
    user_input_file = "theme_input.json"

    try:
        # Use None to let functions create their own LLMClient with proper settings
        user_input = ensure_theme_input(user_input_file, model=None)

        # Build thematic contract (pass filename, not dict)
        contract = build_thematic_contract(user_input_file, model=None)
        log.info(kv("paper_search.theme", theme=contract.get('global_theme', 'N/A')))

    except Exception as e:
        log.error(
            kv(
                "paper_search.contract_failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        sys.exit(1)

    # Load paper fetcher configuration from environment
    config = {
        'sources': os.getenv('PAPER_SOURCES', 'semantic_scholar,openalex,arxiv').split(','),
        'max_papers': int(os.getenv('PAPER_MAX_RESULTS', '50')),
        'min_year': int(os.getenv('PAPER_MIN_YEAR', '2015')),
        'min_citations': int(os.getenv('PAPER_MIN_CITATIONS', '10')),
        'require_venue_whitelist': os.getenv('PAPER_REQUIRE_WHITELIST', 'true').lower() == 'true'
    }

    log.info(
        kv(
            "paper_search.config",
            sources=",".join(config['sources']),
            max_papers=config['max_papers'],
            min_year=config['min_year'],
            min_citations=config['min_citations'],
            venue_whitelist=config['require_venue_whitelist'],
        )
    )

    # Run PRISMA search
    fetcher = PRISMAPaperFetcher(contract, config)
    report = fetcher.run_systematic_search(auto_download=auto_download)

    log.info(kv("paper_search.complete"))

    return report


def download_papers_command(auto_approve: bool = False):
    """Download approved papers from candidates file.

    ``auto_approve`` is the explicit human-in-the-loop override: without it the
    command only downloads candidates a human marked ``approved``.
    """
    from src.paper_fetcher import PRISMAPaperFetcher, PaperCandidate
    
    log.info(kv("paper_download.start", auto_approve=auto_approve))

    candidates_file = "paper_candidates.json"

    if not Path(candidates_file).exists():
        log.error(
            kv(
                "paper_download.candidates_missing",
                path=candidates_file,
                hint="Run --search-papers first to generate candidates.",
            )
        )
        sys.exit(1)

    # Load candidates
    with open(candidates_file, 'r', encoding='utf-8') as f:
        data = json.load(f)

    candidates = data.get('candidates', [])

    # Filter approved papers
    approved = [c for c in candidates if c.get('status') == 'approved']
    if auto_approve:
        unscreened = [c for c in candidates if c.get('status') in {'pending', 'candidate'}]
        if unscreened:
            approved.extend(unscreened)
            log.warning(
                kv(
                    "paper_download.auto_approved",
                    count=len(unscreened),
                    hint="--approve-all overrides human screening.",
                )
            )

    if not approved:
        log.warning(
            kv(
                "paper_download.none_approved",
                path=candidates_file,
                total_candidates=len(candidates),
                hint="Edit the 'status' field to 'approved' for papers you want to download.",
            )
        )
        sys.exit(0)

    log.info(kv("paper_download.approved", count=len(approved)))
    
    # Convert to PaperCandidate objects
    from dataclasses import fields
    paper_objects = []
    
    for c in approved:
        # Only pass fields that exist in PaperCandidate
        valid_fields = {f.name for f in fields(PaperCandidate)}
        filtered_data = {k: v for k, v in c.items() if k in valid_fields}
        
        try:
            paper = PaperCandidate(**filtered_data)
            paper_objects.append(paper)
        except Exception as e:
            log.error(
                kv(
                    "paper_download.load_failed",
                    title=c.get('title', 'Unknown'),
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )

    # Download papers
    dummy_config = {'sources': [], 'max_papers': 0}
    fetcher = PRISMAPaperFetcher({}, dummy_config)

    included = fetcher.inclusion_stage(paper_objects)

    log.info(kv("paper_download.complete", downloaded=len(included), directory="papers/"))

    # Update candidates file with download status
    for candidate in candidates:
        for paper in included:
            if candidate.get('title') == paper.title:
                candidate['status'] = 'included'
                candidate['pdf_path'] = paper.pdf_path

    with open(candidates_file, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)

    log.info(kv("paper_download.candidates_updated", path=candidates_file))


def prisma_report_command():
    """Generate PRISMA report from candidates file."""
    log.info(kv("prisma_report.start"))

    candidates_file = "paper_candidates.json"

    if not Path(candidates_file).exists():
        log.error(
            kv(
                "prisma_report.candidates_missing",
                path=candidates_file,
                hint="Run --search-papers first to generate candidates.",
            )
        )
        sys.exit(1)
    
    # Load candidates
    with open(candidates_file, 'r', encoding='utf-8') as f:
        data = json.load(f)
    
    metadata = data.get('search_metadata', {})
    
    # Reconstruct report from metadata
    report = {
        "identification": {
            "total_records": metadata.get('total_identified', 0),
            "by_source": {},
            "search_date": metadata.get('search_date', ''),
            "queries": metadata.get('queries_used', [])
        },
        "screening": {
            "duplicates_removed": metadata.get('duplicates_removed', 0),
            "records_screened": metadata.get('screened', 0),
            "excluded_abstract": 0
        },
        "eligibility": {
            "full_text_assessed": metadata.get('screened', 0),
            "excluded_full_text": 0
        },
        "included": {
            "total_included": metadata.get('eligible', 0)
        }
    }
    
    # Count exclusions
    candidates = data.get('candidates', [])
    for c in candidates:
        if c.get('status') == 'excluded':
            if c.get('exclusion_stage') == 'screening':
                report['screening']['excluded_abstract'] += 1
            else:
                report['eligibility']['excluded_full_text'] += 1
    
    # Save report
    Path("artifacts").mkdir(exist_ok=True)
    with open("artifacts/prisma_report.json", 'w', encoding='utf-8') as f:
        json.dump(report, f, indent=2)
    
    log.info(kv("prisma_report.saved", path="artifacts/prisma_report.json"))

    # Generate flow diagram (simplified version without full fetcher)
    from src.paper_fetcher import PRISMAPaperFetcher
    fetcher = PRISMAPaperFetcher({}, {})
    fetcher.generate_prisma_flow_diagram(report)

    log.info(kv("prisma_report.complete"))


def _preflight_llm() -> bool:
    """Probe the configured LLM API. Returns True when it is reachable."""
    from src.llm_client import LLMClient

    attempts = int(os.getenv("LLM_PREFLIGHT_ATTEMPTS", "3"))

    try:
        client = LLMClient()
    except Exception as exc:
        log.error(kv("llm.preflight_failed", error_type=type(exc).__name__, error=str(exc)))
        return False

    ok, detail = client.preflight(attempts=attempts)
    if ok:
        return True

    log.error(
        kv(
            "llm.preflight_abort",
            hint=(
                "The provider did not answer a minimal probe request. "
                "Check LLM_API_BASE / LLM_API_KEY / LLM_MODEL, your network, "
                "and the provider's quota or rate limit."
            ),
            detail=detail[:500],
            attempts=attempts,
        )
    )
    return False


def main():
    """Main entry point."""
    import argparse
    from src.llm_client import verify_llm_config_or_exit

    parser = argparse.ArgumentParser(
        description="SurGen: Automated survey generation with LangGraph"
    )

    # Action flags (mutually exclusive with pipeline run)
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "--search-papers",
        action="store_true",
        help="Search for papers using PRISMA methodology and save candidates to paper_candidates.json",
    )
    action_group.add_argument(
        "--download-papers",
        action="store_true",
        help="Download approved papers from paper_candidates.json to papers/",
    )
    action_group.add_argument(
        "--prisma-report",
        action="store_true",
        help="Generate PRISMA flow diagram report from paper_candidates.json",
    )
    parser.add_argument(
        "--approve-all",
        action="store_true",
        help=(
            "With --download-papers, treat every unscreened candidate as approved. "
            "Only use when you accept the PRISMA screening trade-off."
        ),
    )

    # Main pipeline arguments
    parser.add_argument(
        "--papers",
        type=str,
        default="papers",
        help="Directory containing PDF papers (default: papers)",
    )
    parser.add_argument(
        "--max-repair",
        type=int,
        default=3,
        help="Maximum repair iterations (default: 3)",
    )
    parser.add_argument(
        "--min-papers",
        type=int,
        default=int(os.getenv("SURGEN_MIN_PAPERS", "12")),
        help="Warn when the corpus has fewer than this many papers (default: 12).",
    )
    parser.add_argument(
        "--thread-id",
        type=str,
        default="default",
        help="Thread ID for checkpointing (default: default)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from last checkpoint (requires same --thread-id)",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Clear all artifacts before running (forces fresh run)",
    )
    parser.add_argument(
        "--clusters",
        type=str,
        default="auto",
        help="Number of clusters (default: auto-detect, or specify integer)",
    )
    parser.add_argument(
        "--format",
        type=str,
        default="markdown",
        choices=["markdown"],
        help="Output format (markdown only in DB-first mode).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Fail closed when verification fails: keep a previously delivered "
            "output/survey.md, write output/survey.unverified.md, and exit 2."
        ),
    )

    args = parser.parse_args()

    # --- Logging setup (before anything else so every step is captured) ---
    from src.logging_config import set_run, setup_logging

    run_id = set_run(thread_id=args.thread_id)
    log_path = setup_logging(run_id=run_id, thread_id=args.thread_id)
    log.info(kv("cli.start", command=" ".join(sys.argv), thread_id=args.thread_id))
    log.info(kv("log.file", path=str(log_path)))
    log.info(
        kv(
            "cli.args",
            papers=args.papers,
            max_repair=args.max_repair,
            thread_id=args.thread_id,
            resume=args.resume,
            clean=args.clean,
            clusters=args.clusters,
            output_format=args.format,
            strict=args.strict,
            min_papers=args.min_papers,
        )
    )

    # --- Action-only commands (no pipeline run) ---
    if args.search_papers:
        verify_llm_config_or_exit()
        search_papers_command(auto_download=False)
        return

    if args.download_papers:
        download_papers_command(auto_approve=args.approve_all)
        return

    if args.prisma_report:
        prisma_report_command()
        return

    # --- Main pipeline ---
    verify_llm_config_or_exit()

    # Probe the provider before the pipeline starts so a dead endpoint,
    # wrong model id or exhausted quota surfaces in seconds rather than
    # after hours of retries.
    if not _preflight_llm():
        sys.exit(1)

    # Parse clusters argument
    if args.clusters.lower() == 'auto':
        os.environ['CLUSTER_COUNT'] = 'auto'
    else:
        try:
            os.environ['CLUSTER_COUNT'] = str(int(args.clusters))
        except ValueError:
            log.error(
                kv("cli.invalid_argument", flag="--clusters", value=args.clusters,
                   expected="auto|<int>")
            )
            sys.exit(1)

    if args.clean:
        clear_artifacts()

    try:
        final_state = run_pipeline(
            papers_dir=args.papers,
            max_repair=args.max_repair,
            thread_id=args.thread_id,
            resume=args.resume,
            output_format=args.format,
            strict_delivery=args.strict,
            min_papers=args.min_papers,
        )
    except Exception as e:
        log.exception(
            kv("pipeline.crashed", error_type=type(e).__name__, error=str(e))
        )
        import traceback
        traceback.print_exc()
        sys.exit(1)

    delivery_status = str((final_state or {}).get("delivery_status") or "")
    if args.strict and delivery_status != "verified":
        log.error(kv("delivery.failed_closed", status=delivery_status or "unknown"))
        sys.exit(2)


if __name__ == "__main__":
    main()
