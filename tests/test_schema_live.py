"""End-to-end test of the v2 schema against a live PostgreSQL database.

Exercises the store the way the pipeline does: theme -> run -> papers ->
sections -> citations -> claims -> evidence -> telemetry -> finalize. It
creates its own theme and removes it afterwards, so it does not disturb
existing data.

Skips itself when ``SURGEN_DB_DSN`` is not configured.
"""
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

if not os.getenv("SURGEN_DB_DSN"):
    print("SKIP: SURGEN_DB_DSN not set")
    sys.exit(0)

import psycopg  # noqa: E402

from src.storage.postgres_store import CitationMapEntry, PostgresStore  # noqa: E402

MARKDOWN = """# Introduction

Machine learning improves clinical outcomes substantially [@P001].

## Methods

We compared three approaches across datasets [@P002; @P003].
"""

PAPERS = ("live-A", "live-B", "live-C")


def main() -> None:
    store = PostgresStore()
    if not store.enabled:
        print("SKIP: PostgresStore disabled (psycopg missing?)")
        sys.exit(0)

    store.init_schema(ROOT / "db" / "schema.sql")

    slug = f"live-schema-test-{uuid.uuid4().hex[:8]}"
    theme_id = store.ensure_theme(slug, description="automated schema test")
    assert theme_id, "ensure_theme returned no theme_id"
    run_id = store.ensure_run(topic=slug, theme_id=theme_id)
    assert run_id, "ensure_run returned no run_id"

    try:
        # -- papers + per-theme labels -----------------------------------
        mapping = store.allocate_canonical_ids(list(PAPERS), theme_id=theme_id)
        assert mapping == {"live-A": "P001", "live-B": "P002", "live-C": "P003"}, mapping

        payloads = {pid: {"paper_id": pid, "title": pid, "year": 2024} for pid in PAPERS}
        entries = [
            CitationMapEntry(
                canonical_id=mapping[pid], source_paper_id=pid, title=pid, year=2024
            )
            for pid in PAPERS
        ]
        registered = store.register_theme_papers(
            theme_id, entries, payloads, run_id=run_id
        )
        assert registered == mapping, registered

        # Re-allocation must reuse the labels (stability inside the theme).
        again = store.allocate_canonical_ids(list(PAPERS), theme_id=theme_id)
        assert again == mapping, f"labels not stable: {again}"

        # A second theme starts at P001 regardless of the first theme.
        other_theme = store.ensure_theme(slug + "-second")
        other_map = store.allocate_canonical_ids(["live-Z"], theme_id=other_theme)
        assert other_map == {"live-Z": "P001"}, other_map

        # -- survey text --------------------------------------------------
        store.save_survey_sections(run_id, MARKDOWN)
        store.save_citations(run_id, MARKDOWN)
        store.save_claims_with_evidence(run_id, MARKDOWN, payloads)

        # Idempotency: saving twice must not duplicate anything.
        store.save_survey_sections(run_id, MARKDOWN)
        store.save_citations(run_id, MARKDOWN)
        store.save_claims_with_evidence(run_id, MARKDOWN, payloads)

        # -- quality signals ----------------------------------------------
        store.record_verification(
            run_id,
            {
                "status": "completed",
                "total_claims_checked": 2,
                "grounding_claims_checked": 2,
                "total_violations": 1,
                "hallucination_rate": 0.5,
                "violations": [
                    {
                        "claim_text": "We compared three approaches across datasets [@P002; @P003].",
                        "verdict": "unsupported",
                        "confidence": "high",
                        "justification": "evidence does not name three approaches",
                        "cited_ids": ["P002"],
                    }
                ],
            },
        )
        store.record_rubric_scores(
            run_id,
            {
                "scores": {"technical_depth": 4.0, "publication_readiness": 3.0},
                "failing": ["publication_readiness"],
                "method": "llm",
            },
        )
        store.record_artifact(run_id, "test.payload", "json", "", '{"a": 1}', stage_name="test")
        store.record_metric(run_id, "test_metric", 0.5, {"x": 1})
        store.record_llm_call(
            {
                "run_id": run_id,
                "node": "writer",
                "model": "test-model",
                "api_style": "openai",
                "prompt_chars": 10,
                "response_chars": 20,
                "latency_ms": 42,
                "outcome": "success",
            }
        )
        store.record_node_timing(run_id, "writer", 1.25)

        # -- per-stage cache ------------------------------------------------
        # The reader sees a PDF (pdf hash); extractor/critic see content hashes.
        # Those must not each create a paper_files row.
        paper_pk = store.get_or_create_paper_pk(PAPERS[0], "papers/live-A.pdf")
        assert paper_pk
        assert store.get_or_create_paper_file(paper_pk, "pdf-hash-1", "papers/live-A.pdf")
        store.save_cached_output(paper_pk, "pdf-hash-1", "reader", {"stage": "reader"})
        store.save_cached_output(paper_pk, "content-hash-1", "extractor", {"stage": "extractor"})
        store.save_cached_output(paper_pk, "content-hash-2", "critic", {"stage": "critic"})
        store.save_cached_output(paper_pk, "pdf-hash-1", "reader", {"stage": "reader"})

        assert store.get_cached_output(paper_pk, "pdf-hash-1", "reader")["stage"] == "reader"
        assert (
            store.get_cached_output(paper_pk, "content-hash-1", "extractor")["stage"]
            == "extractor"
        )
        assert store.get_cached_output(paper_pk, "missing", "critic") is None
        # get_cache_stats() is global (a live pipeline run may be populating it),
        # so only assert that this paper contributed rows; the exact per-paper
        # count is checked above.
        stats = store.get_cache_stats()
        assert stats["reader"]["total_cached"] >= 1, stats
        assert stats["extractor"]["unique_papers"] >= 1, stats

        store.record_run_error(run_id, "reader", "synthetic failure")
        store.update_run_stats(
            run_id,
            thread_id="schema-test",
            verification_passed=False,
            error_count=1,
            papers_total=3,
            papers_processed=3,
            config={"llm_model": "test-model"},
        )
        store.finalize_run(run_id, "completed")

        # -- assertions ----------------------------------------------------
        with psycopg.connect(store.dsn) as conn:
            with conn.cursor() as cur:
                def scalar(sql, params=()):
                    cur.execute(sql, params)
                    row = cur.fetchone()
                    return row[0] if row else None

                assert scalar(
                    "SELECT status FROM runs WHERE run_id = %s::uuid", (run_id,)
                ) == "completed"
                assert scalar(
                    "SELECT finished_at IS NOT NULL FROM runs WHERE run_id = %s::uuid",
                    (run_id,),
                ) is True
                assert scalar(
                    "SELECT COUNT(*) FROM sections WHERE run_id = %s::uuid", (run_id,)
                ) == 2, "sections duplicated"
                assert scalar(
                    "SELECT COUNT(*) FROM citations WHERE run_id = %s::uuid", (run_id,)
                ) == 3, "citations wrong"
                assert scalar(
                    "SELECT COUNT(*) FROM paper_files WHERE paper_pk = %s", (paper_pk,)
                ) == 1, "content hashes leaked into paper_files"
                assert scalar(
                    "SELECT COUNT(*) FROM paper_processing_cache WHERE paper_pk = %s",
                    (paper_pk,),
                ) == 3, "cache rows not deduplicated"
                assert scalar(
                    "SELECT COUNT(*) FROM claims WHERE run_id = %s::uuid AND source = 'splitter'",
                    (run_id,),
                ) >= 2
                assert scalar(
                    "SELECT verdict FROM claim_evidence ce "
                    "JOIN claims c ON c.claim_id = ce.claim_id "
                    "WHERE c.run_id = %s::uuid AND ce.verdict = 'unsupported'",
                    (run_id,),
                ) == "unsupported", "verifier verdict not persisted"
                assert scalar(
                    "SELECT COUNT(*) FROM rubric_scores WHERE run_id = %s::uuid", (run_id,)
                ) == 2
                assert scalar(
                    "SELECT COUNT(*) FROM llm_calls WHERE run_id = %s::uuid", (run_id,)
                ) == 1
                assert scalar(
                    "SELECT COUNT(*) FROM run_nodes WHERE run_id = %s::uuid", (run_id,)
                ) == 1
                assert scalar(
                    "SELECT COUNT(*) FROM run_errors WHERE run_id = %s::uuid", (run_id,)
                ) == 1
                assert scalar(
                    "SELECT checksum_sha256 FROM artifacts WHERE run_id = %s::uuid",
                    (run_id,),
                ), "artifact checksum not written"
                assert scalar(
                    "SELECT COUNT(*) FROM v_run_overview WHERE run_id = %s::uuid", (run_id,)
                ) == 1

        # Every citation resolves to a theme-owned label.
        # load_citation_map returns {label: source_id}.
        label_map = store.load_citation_map(theme_id)
        assert label_map == {v: k for k, v in mapping.items()}, label_map

        print("schema v2 end-to-end: OK")
    finally:
        with psycopg.connect(store.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM themes WHERE slug LIKE %s", (f"{slug}%",))
                cur.execute(
                    "DELETE FROM papers WHERE source_paper_id = ANY(%s)",
                    (list(PAPERS) + ["live-Z"],),
                )


if __name__ == "__main__":
    main()
