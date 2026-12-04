"""Regression test: canonical citation IDs are stable **per theme**.

Schema v2 moved the citation label off ``papers`` and onto ``theme_papers``.
That means:

* a paper keeps its label when a theme is re-run with a different paper set;
* two papers never share a label inside one theme;
* a *different* theme starts again at ``P001`` (the old global counter made
  theme #2 begin at P057);
* the same paper may hold different labels in two themes while staying one
  row in ``papers``.

The test runs against a throw-away schema and skips itself when
``SURGEN_DB_DSN`` is not configured.
"""
import os
import sys
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

BASE_DSN = os.getenv("SURGEN_DB_DSN", "")
if not BASE_DSN:
    print("SKIP: SURGEN_DB_DSN not set")
    sys.exit(0)

import psycopg  # noqa: E402

SCHEMA = "surgen_canon_test"

# Minimal copy of the v2 DDL (no extensions: the test must not touch them).
DDL = """
CREATE TABLE themes (
    theme_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    theme_input JSONB NOT NULL DEFAULT '{}'::jsonb,
    thematic_contract JSONB NOT NULL DEFAULT '{}'::jsonb,
    contract_version INTEGER NOT NULL DEFAULT 1,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE runs (
    run_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    theme_id UUID NOT NULL REFERENCES themes(theme_id) ON DELETE CASCADE,
    topic TEXT NOT NULL DEFAULT '',
    papers_dir TEXT NOT NULL DEFAULT 'papers',
    config JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE papers (
    paper_pk BIGSERIAL PRIMARY KEY,
    source_paper_id TEXT NOT NULL UNIQUE,
    doi TEXT,
    title TEXT NOT NULL DEFAULT '',
    year INTEGER,
    venue TEXT NOT NULL DEFAULT '',
    authors JSONB NOT NULL DEFAULT '[]'::jsonb,
    abstract TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen_run_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE paper_aliases (
    alias_id BIGSERIAL PRIMARY KEY,
    paper_pk BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto',
    priority INTEGER NOT NULL DEFAULT 100,
    is_ambiguous BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (paper_pk, alias)
);
CREATE TABLE theme_papers (
    theme_paper_id BIGSERIAL PRIMARY KEY,
    theme_id UUID NOT NULL REFERENCES themes(theme_id) ON DELETE CASCADE,
    paper_pk BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    canonical_paper_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'core',
    added_by_run_id UUID,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (theme_id, canonical_paper_id),
    UNIQUE (theme_id, paper_pk)
);
"""

sep = "&" if "?" in BASE_DSN else "?"
TEST_DSN = BASE_DSN + sep + "options=" + quote(f"-c search_path={SCHEMA}")


def cleanup() -> None:
    with psycopg.connect(BASE_DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")


def setup() -> None:
    cleanup()
    with psycopg.connect(BASE_DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            cur.execute(f"SET search_path TO {SCHEMA}")
            cur.execute(DDL)


def make_theme_run(slug: str) -> tuple[str, str]:
    """Create a theme + run directly and return (theme_id, run_id)."""
    from src.storage.postgres_store import PostgresStore

    store = PostgresStore(dsn=TEST_DSN)
    theme_id = store.ensure_theme(slug)
    run_id = store.ensure_run(topic=slug, theme_id=theme_id)
    return theme_id, run_id


def run_citation_map(papers: dict[str, dict], run_id: str):
    """Call the live `_prepare_citation_map` against the test schema."""
    os.environ["SURGEN_DB_DSN"] = TEST_DSN
    os.environ["SURGEN_DB_AUTO_INIT"] = "false"
    try:
        from src.graph import nodes

        return nodes._prepare_citation_map(papers, run_id=run_id)
    finally:
        os.environ["SURGEN_DB_DSN"] = BASE_DSN


def labels(theme_id: str) -> dict[str, str]:
    """source_paper_id -> canonical label for one theme."""
    with psycopg.connect(TEST_DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.source_paper_id, tp.canonical_paper_id
                FROM theme_papers tp
                JOIN papers p ON p.paper_pk = tp.paper_pk
                WHERE tp.theme_id = %s
                ORDER BY tp.canonical_paper_id
                """,
                (theme_id,),
            )
            return {row[0]: row[1] for row in cur.fetchall()}


def paper(pid: str, title: str = "T") -> dict:
    return {"paper_id": pid, "title": title, "year": 2024, "authors": ["A"]}


def main() -> None:
    setup()
    try:
        # ---------------------------------------------------------------- theme A
        theme_a, run_a1 = make_theme_run("theme-a")
        run1 = {"A": paper("A"), "B": paper("B"), "C": paper("C"), "D": paper("D")}
        _c2s, s2c_1, ids_1 = run_citation_map(run1, run_a1)
        print("theme A / run 1:", s2c_1)
        assert ids_1 == ["P001", "P002", "P003", "P004"], ids_1

        # Overlapping rerun: A and B must keep their labels.
        run2 = {"A": paper("A"), "B": paper("B"), "X": paper("X"), "Y": paper("Y")}
        _c2s, s2c_2, ids_2 = run_citation_map(run2, run_a1)
        print("theme A / run 2:", s2c_2)
        assert s2c_2["A"] == s2c_1["A"], f"A moved: {s2c_1} -> {s2c_2}"
        assert s2c_2["B"] == s2c_1["B"], f"B moved: {s2c_1} -> {s2c_2}"

        # New papers must not collide with C/D which are still in the theme.
        used = set(labels(theme_a).values())
        assert len(used) == 6, f"expected 6 labels, got {sorted(used)}"
        assert s2c_2["X"] not in (s2c_1["C"], s2c_1["D"]), s2c_2
        assert s2c_2["Y"] not in (s2c_1["C"], s2c_1["D"]), s2c_2

        # ---------------------------------------------------------------- theme B
        # A completely different corpus must start again at P001.
        theme_b, run_b1 = make_theme_run("theme-b")
        run3 = {"M": paper("M"), "N": paper("N")}
        _c2s, s2c_3, ids_3 = run_citation_map(run3, run_b1)
        print("theme B / run 1:", s2c_3)
        assert ids_3 == ["P001", "P002"], f"theme B did not restart at P001: {ids_3}"

        # Shared paper: same identity, different label per theme.
        run4 = {"M": paper("M"), "N": paper("N"), "A": paper("A")}
        _c2s, s2c_4, ids_4 = run_citation_map(run4, run_b1)
        print("theme B / run 2:", s2c_4)
        assert s2c_4["A"] == "P003", f"A should be P003 in theme B, got {s2c_4['A']}"
        assert s2c_4["A"] != s2c_1["A"], "A should have a different label per theme"

        with psycopg.connect(TEST_DSN) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM papers WHERE source_paper_id = 'A'"
                )
                assert cur.fetchone()[0] == 1, "paper identity must stay global"

        # No label is shared between the two themes? It must be allowed now:
        # both themes own P001/P002 etc. independently.
        a_labels = set(labels(theme_a).values())
        b_labels = set(labels(theme_b).values())
        assert a_labels & b_labels, "expected overlapping labels across themes"

        # --------------------------------------------------------------- rerun
        _c2s, s2c_5, _ids_5 = run_citation_map(run4, run_b1)
        assert s2c_5 == s2c_4, f"rerun changed labels: {s2c_4} -> {s2c_5}"

        print()
        print("per-theme canonical IDs stable, isolated and restarting at P001: OK")
    finally:
        cleanup()


if __name__ == "__main__":
    main()
