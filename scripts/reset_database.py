#!/usr/bin/env python3
"""Drop every SurGen table and rebuild the schema from ``db/schema.sql``.

This is destructive: all runs, papers, artifacts and cached processing results
are deleted. Use it when the schema changes in a way that cannot be migrated,
or to start from a clean database.

Usage:
    python scripts/reset_database.py --yes
    python scripts/reset_database.py --yes --schema db/schema.sql

Requires ``SURGEN_DB_DSN`` (read from ``.env`` or the environment).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

import os  # noqa: E402

# Drop order is irrelevant thanks to CASCADE, but listing the views first keeps
# the intent readable.
VIEWS = ("v_run_overview", "v_run_llm_stats", "v_claim_grounding")

TABLES = (
    # v2 tables
    "paper_processing_cache",
    "paper_embeddings",
    "paper_files",
    "theme_papers",
    "citations",
    "claim_evidence",
    "claims",
    "sections",
    "verification_runs",
    "rubric_scores",
    "repair_iterations",
    "run_nodes",
    "run_errors",
    "llm_calls",
    "artifacts",
    "metrics",
    "benchmark_thresholds",
    "paper_candidates",
    "paper_aliases",
    "papers",
    "runs",
    "themes",
    "schema_migrations",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="confirm that all existing data should be deleted",
    )
    parser.add_argument(
        "--schema",
        default="db/schema.sql",
        help="schema file to apply after the reset (default: db/schema.sql)",
    )
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")

    dsn = os.getenv("SURGEN_DB_DSN", "")
    if not dsn:
        print("SURGEN_DB_DSN is not set (checked .env and environment).")
        return 1

    if not args.yes:
        print("Refusing to drop data without --yes.")
        print("This deletes every run, paper, artifact and cache entry.")
        print("Re-run with:  python scripts/reset_database.py --yes")
        return 2

    try:
        import psycopg
    except Exception:
        print("psycopg is not installed. Install psycopg[binary].")
        return 1

    schema_path = Path(args.schema)
    if not schema_path.is_absolute():
        # Resolve against the current directory first (so --schema works as
        # written), then fall back to the repo root: the default is meant to be
        # found even when the script is invoked from elsewhere.
        repo_relative = ROOT / schema_path
        if not schema_path.exists() and repo_relative.exists():
            schema_path = repo_relative
    if not schema_path.exists():
        print(f"Schema file not found: {schema_path}")
        return 1
    sql = schema_path.read_text(encoding="utf-8")

    # Keep the hard-coded list readable, but never miss a table that the schema
    # adds later: union it with everything declared in the SQL file.
    schema_tables = set(
        re.findall(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.IGNORECASE)
    )
    schema_views = set(
        re.findall(r"CREATE\s+OR\s+REPLACE\s+VIEW\s+([A-Za-z_][A-Za-z0-9_]*)", sql, re.IGNORECASE)
    )
    drop_tables = list(dict.fromkeys([*TABLES, *sorted(schema_tables)]))
    drop_views = list(dict.fromkeys([*VIEWS, *sorted(schema_views)]))

    print(f"Connecting to: {_safe(dsn)}")
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            before = _table_counts(cur)
            cur.execute("SET client_min_messages TO WARNING")
            for view in drop_views:
                cur.execute(f"DROP VIEW IF EXISTS {view} CASCADE")
            for table in drop_tables:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            print(f"Dropped {len(drop_tables)} tables and {len(drop_views)} views.")

        # Extensions live in the schema too; applying sql recreates them.
        # Without pgvector, fall back to DOUBLE PRECISION[] embeddings.
        with conn.cursor() as cur:
            try:
                cur.execute(sql)
            except Exception as exc:
                if "extension \"vector\" is not available" not in str(exc):
                    raise
                from src.storage.postgres_store import PostgresStore

                print("pgvector unavailable: using DOUBLE PRECISION[] embeddings.")
                cur.execute(PostgresStore._build_non_vector_schema(sql))

        with conn.cursor() as cur:
            import hashlib

            cur.execute(
                """
                INSERT INTO schema_migrations (version, name, checksum)
                VALUES (2, %s, %s)
                ON CONFLICT (version) DO UPDATE SET checksum = EXCLUDED.checksum
                """,
                (schema_path.name, hashlib.sha256(sql.encode("utf-8")).hexdigest()),
            )
            after = _table_counts(cur)
            leftovers = sorted(set(after) - set(drop_tables))
            if leftovers:
                print("Other tables in this database (untouched):")
                for name in leftovers:
                    print(f"  - {name}")

    print()
    print(f"{'table':<28}{'before':>10}{'after':>10}")
    print("-" * 48)
    for table in drop_tables:
        print(f"{table:<28}{before.get(table, 0):>10}{after.get(table, 0):>10}")
    print("-" * 48)
    print(f"Schema applied from: {schema_path}")
    print("Database is empty and ready for a fresh run.")
    return 0


def _safe(dsn: str) -> str:
    """Hide the password in DSN output."""
    if "@" not in dsn:
        return dsn
    head, tail = dsn.rsplit("@", 1)
    if "//" in head and ":" in head.split("//", 1)[1]:
        prefix, _creds = head.split("//", 1)
        user = _creds.split(":", 1)[0]
        return f"{prefix}//{user}:***@{tail}"
    return dsn


def _table_counts(cur) -> dict[str, int]:
    cur.execute(
        """
        SELECT relname
        FROM pg_stat_user_tables
        WHERE schemaname = current_schema()
        """
    )
    names = [row[0] for row in cur.fetchall()]
    counts: dict[str, int] = {}
    for name in names:
        try:
            cur.execute(f'SELECT COUNT(*) FROM "{name}"')
            counts[name] = int(cur.fetchone()[0])
        except Exception:
            counts[name] = 0
    return counts


if __name__ == "__main__":
    raise SystemExit(main())
