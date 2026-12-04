#!/usr/bin/env python3
"""Initialize PostgreSQL schema for SurGen."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from src.storage.postgres_store import PostgresStore  # noqa: E402


def main() -> int:
    load_dotenv(ROOT / ".env")
    store = PostgresStore()
    if not store.enabled:
        print("PostgresStore disabled. Set SURGEN_DB_DSN and install psycopg.")
        return 1

    store.init_schema(ROOT / "db" / "schema.sql")

    # init_schema() swallows non-pgvector failures and disables persistence, so
    # check the flag instead of trusting the call to have raised.
    if not store.enabled:
        print("[db] schema initialization failed; persistence is disabled.", file=sys.stderr)
        return 1

    print("[db] schema initialized")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
