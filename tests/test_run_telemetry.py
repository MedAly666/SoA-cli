"""Run finalization + telemetry persistence.

Before schema v2, ``finalize_run`` was only called by a verification script, so
every real run stayed ``status='running'`` with ``finished_at`` NULL. This test
covers the pipeline-side wiring: run stats, node timings, errors, LLM call
sink, and finalization.

Skips itself when ``SURGEN_DB_DSN`` is not configured.
"""
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

if not os.getenv("SURGEN_DB_DSN"):
    print("SKIP: SURGEN_DB_DSN not set")
    sys.exit(0)

import psycopg  # noqa: E402

from src.storage.postgres_store import PostgresStore  # noqa: E402
import surgen  # noqa: E402


def main() -> None:
    store = PostgresStore()
    if not store.enabled:
        print("SKIP: PostgresStore disabled")
        sys.exit(0)

    slug = f"telemetry-test-{uuid.uuid4().hex[:8]}"
    theme_id = store.ensure_theme(slug)
    run_id = store.ensure_run(topic=slug, theme_id=theme_id)

    try:
        final_state = {
            "db_run_id": run_id,
            "db_theme_id": theme_id,
            "pipeline_stage": "final_output_complete",
            "stage_durations": {"reader": 12.5, "writer": 3.25},
            "total_wall_clock_seconds": 21.5,
            "verification_passed": True,
            "repair_iteration": 1,
            "max_repair_iterations": 3,
            "total_papers": 4,
            "processed_papers": 4,
            "errors": [
                {"node": "reader", "error": "synthetic failure"},
                {"node": "critic", "error": "another"},
            ],
        }

        surgen._persist_run_telemetry(store, final_state, thread_id="telemetry-test")

        # LLM sink wiring.
        surgen._install_db_llm_sink(store, run_id)
        from src.llm_client import _emit_call

        _emit_call(
            SimpleNamespace(style="openai", model="sink-test"),
            "tester",
            100,
            200,
            time.time(),
            1,
            "success",
        )
        surgen._install_db_llm_sink(None, "")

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
                    "SELECT thread_id FROM runs WHERE run_id = %s::uuid", (run_id,)
                ) == "telemetry-test"
                assert scalar(
                    "SELECT error_count FROM runs WHERE run_id = %s::uuid", (run_id,)
                ) == 2
                assert scalar(
                    "SELECT verification_passed FROM runs WHERE run_id = %s::uuid",
                    (run_id,),
                ) is True
                assert scalar(
                    "SELECT COUNT(*) FROM run_nodes WHERE run_id = %s::uuid", (run_id,)
                ) == 2
                assert scalar(
                    "SELECT duration_ms FROM run_nodes "
                    "WHERE run_id = %s::uuid AND node_name = 'reader'",
                    (run_id,),
                ) == 12500
                assert scalar(
                    "SELECT COUNT(*) FROM run_errors WHERE run_id = %s::uuid", (run_id,)
                ) == 2
                assert scalar(
                    "SELECT COUNT(*) FROM llm_calls WHERE run_id = %s::uuid", (run_id,)
                ) == 1
                assert scalar(
                    "SELECT model FROM llm_calls WHERE run_id = %s::uuid", (run_id,)
                ) == "sink-test"

        # A second finalize must be a no-op, not an error.
        store.finalize_run(run_id, "completed")

        print("run finalization + telemetry: OK")
    finally:
        with psycopg.connect(store.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM themes WHERE slug = %s", (slug,))


if __name__ == "__main__":
    main()
