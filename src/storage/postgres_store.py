from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger('__name__')

try:
    import psycopg
except Exception:  # pragma: no cover
    psycopg = None  # type: ignore

SCHEMA_VERSION = 2

# Columns that may be updated through ``update_run_stats``.
_RUN_UPDATABLE = {
    "thread_id",
    "status",
    "topic",
    "papers_dir",
    "pipeline_stage",
    "finished_at",
    "wall_clock_seconds",
    "exit_code",
    "verification_passed",
    "repair_iterations",
    "repair_max_iterations",
    "error_count",
    "papers_total",
    "papers_processed",
    "config",
}


@dataclass
class CitationMapEntry:
    canonical_id: str
    source_paper_id: str
    title: str
    year: int | None


def _schema_hint(error: str) -> str:
    """Pick a remediation hint that matches the actual failure.

    A refused connection is not an outdated schema, and suggesting
    ``reset_database.py`` (which drops every table) for a network problem is actively
    harmful advice.
    """
    lowered = (error or "").lower()
    if any(
        token in lowered
        for token in (
            "connection",
            "could not connect",
            "authentication",
            "password",
            "refused",
            "timeout",
            "timed out",
            "no such host",
            "server closed",
        )
    ):
        return (
            "Could not reach the database. Check SURGEN_DB_DSN and that "
            "PostgreSQL is running and accessible."
        )
    return (
        "The database schema is out of date. Run "
        "`python scripts/reset_database.py --yes` to rebuild it."
    )


class PostgresStore:
    """PostgreSQL persistence for SurGen.

    Schema v2 is theme-scoped: a ``theme`` owns a corpus and the citation
    labels (``P001``...) are allocated per theme. Paper identity (DOI, hash,
    cache) stays global, so a paper shared by two themes is processed once.
    """

    def __init__(self, dsn: str | None = None) -> None:
        self.dsn = dsn or os.getenv("SURGEN_DB_DSN", "")
        self.enabled = bool(self.dsn and psycopg is not None)
        self._paper_embeddings_available: bool | None = None

    # ------------------------------------------------------------------ core

    def _connect(self):
        if not self.enabled:
            raise RuntimeError("PostgresStore is disabled. Set SURGEN_DB_DSN and install psycopg.")
        if psycopg is None:
            raise RuntimeError("psycopg is unavailable; install psycopg[binary]")
        return psycopg.connect(self.dsn)

    def init_schema(self, schema_path: Path | None = None) -> None:
        if not self.enabled:
            return
        schema_path = schema_path or Path("db/schema.sql")
        sql = schema_path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql)
                    cur.execute(
                        """
                        INSERT INTO schema_migrations (version, name, checksum)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (version) DO UPDATE SET
                            name = EXCLUDED.name,
                            checksum = EXCLUDED.checksum
                        """,
                        (SCHEMA_VERSION, schema_path.name, checksum),
                    )
                conn.commit()
            return
        except Exception as exc:
            exc_str = str(exc)
            if "extension \"vector\" is not available" in exc_str:
                fallback_sql = self._build_non_vector_schema(sql)
                with self._connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute(fallback_sql)
                    conn.commit()
                log.warning(kv("db.pgvector_missing", fallback="double precision[]"))
                return
            log.warning(
                kv(
                    "db.schema_init_failed",
                    error=exc_str[:300],
                    warning="could not initialize schema",
                    hint=(
                        _schema_hint(exc_str) + " Continuing without PostgreSQL persistence."
                    ),
                )
            )
            self.enabled = False

    @staticmethod
    def _build_non_vector_schema(sql: str) -> str:
        """Rewrite pgvector-specific DDL for environments without pgvector."""
        sql = re.sub(r"(?mi)^\s*CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+vector\s*;\s*$", "", sql)
        sql = re.sub(
            r"(?mi)^\s*embedding\s+VECTOR\s*\(\s*384\s*\)\s+NOT\s+NULL\s*,\s*$",
            "    embedding       DOUBLE PRECISION[] NOT NULL,",
            sql,
        )
        sql = re.sub(
            r"(?mis)^\s*CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_paper_embeddings_ann\b.*?;",
            "",
            sql,
        )
        return sql

    def _ensure_paper_embeddings_fallback_table(self, conn) -> None:
        """Ensure paper_embeddings exists with array storage fallback."""
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_embeddings (
                    embedding_id BIGSERIAL PRIMARY KEY,
                    paper_pk BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
                    model_name TEXT NOT NULL,
                    model_revision TEXT NOT NULL DEFAULT '',
                    embedding_dim SMALLINT NOT NULL DEFAULT 384,
                    distance_metric TEXT NOT NULL DEFAULT 'cosine',
                    embedding DOUBLE PRECISION[] NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (paper_pk, model_name)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_paper_embeddings_model "
                "ON paper_embeddings(model_name)"
            )

    # ----------------------------------------------------------------- themes

    @staticmethod
    def _slugify(value: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
        return slug[:80] or "default"

    def ensure_theme(
        self,
        title: str,
        description: str = "",
        theme_input: dict[str, Any] | None = None,
        thematic_contract: dict[str, Any] | None = None,
    ) -> str:
        """Get or create a theme and return ``theme_id`` ('' when disabled)."""
        if not self.enabled:
            return ""
        slug = self._slugify(title)
        payload_in = json.dumps(theme_input or {}, ensure_ascii=False)
        payload_contract = json.dumps(thematic_contract or {}, ensure_ascii=False)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO themes (slug, title, description, theme_input, thematic_contract)
                        VALUES (%s, %s, %s, %s::jsonb, %s::jsonb)
                        ON CONFLICT (slug) DO UPDATE SET
                            title = CASE
                                WHEN EXCLUDED.title <> '' THEN EXCLUDED.title
                                ELSE themes.title END,
                            description = CASE
                                WHEN EXCLUDED.description <> '' THEN EXCLUDED.description
                                ELSE themes.description END,
                            theme_input = CASE
                                WHEN EXCLUDED.theme_input <> '{}'::jsonb THEN EXCLUDED.theme_input
                                ELSE themes.theme_input END,
                            thematic_contract = CASE
                                WHEN EXCLUDED.thematic_contract <> '{}'::jsonb
                                THEN EXCLUDED.thematic_contract
                                ELSE themes.thematic_contract END,
                            updated_at = NOW()
                        RETURNING theme_id
                        """,
                        (slug, title or slug, description, payload_in, payload_contract),
                    )
                    theme_id = str(cur.fetchone()[0])
                conn.commit()
            return theme_id
        except Exception as exc:
            log.warning(kv("db.theme_upsert_failed", slug=slug, error=str(exc)[:300]))
            return ""

    def get_theme_id_for_run(self, run_id: str) -> str:
        if not self.enabled or not run_id:
            return ""
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT theme_id FROM runs WHERE run_id = %s::uuid", (run_id,))
                    row = cur.fetchone()
            return str(row[0]) if row else ""
        except Exception as exc:
            log.warning(kv("db.theme_lookup_failed", run_id=run_id, error=str(exc)[:200]))
            return ""

    # ------------------------------------------------------------------- runs

    def ensure_run(self, topic: str = "", theme_id: str | None = None) -> str:
        """Create a run row and return its id ('' when disabled)."""
        if not self.enabled:
            return ""
        if not theme_id:
            theme_id = self.ensure_theme(topic or "default")
        if not theme_id:
            return ""
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO runs (theme_id, topic, papers_dir, config)
                        VALUES (%s::uuid, %s, %s, %s::jsonb)
                        RETURNING run_id
                        """,
                        (
                            theme_id,
                            topic or "",
                            os.getenv("SURGEN_PAPERS_DIR", "papers"),
                            json.dumps({"schema_version": SCHEMA_VERSION}),
                        ),
                    )
                    run_id = str(cur.fetchone()[0])
                conn.commit()
            return run_id
        except Exception as exc:
            log.warning(kv("db.run_create_failed", error=str(exc)[:300]))
            return ""

    def finalize_run(self, run_id: str, status: str = "completed") -> None:
        if not self.enabled or not run_id:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE runs
                        SET status = %s,
                            finished_at = NOW(),
                            wall_clock_seconds = COALESCE(
                                wall_clock_seconds,
                                EXTRACT(EPOCH FROM (NOW() - started_at))
                            )
                        WHERE run_id = %s::uuid
                        """,
                        (status, run_id),
                    )
                conn.commit()
        except Exception as exc:
            log.warning(kv("db.run_finalize_failed", run_id=run_id, error=str(exc)[:300]))

    def update_run_stats(self, run_id: str, **fields: Any) -> None:
        """Update whitelisted run columns (config is JSON-encoded)."""
        if not self.enabled or not run_id:
            return
        updates = {k: v for k, v in fields.items() if k in _RUN_UPDATABLE}
        if not updates:
            return
        assignments = []
        values: list[Any] = []
        for key, value in updates.items():
            if key == "config":
                assignments.append("config = %s::jsonb")
                values.append(json.dumps(value or {}, ensure_ascii=False))
            elif key == "finished_at":
                assignments.append("finished_at = %s::timestamptz")
                values.append(value)
            else:
                assignments.append(f"{key} = %s")
                values.append(value)
        values.append(run_id)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE runs SET {', '.join(assignments)} WHERE run_id = %s::uuid",
                        tuple(values),
                    )
                conn.commit()
        except Exception as exc:
            log.warning(kv("db.run_update_failed", run_id=run_id, error=str(exc)[:300]))

    # ---------------------------------------------------------------- papers

    @staticmethod
    def _safe_year(value: Any) -> int | None:
        if value is None:
            return None
        try:
            year = int(str(value)[:4])
        except Exception:
            return None
        return year if 1900 <= year <= 2100 else None

    def get_or_create_paper_pk(
        self,
        source_paper_id: str,
        pdf_path: str | None = None,
        run_id: str | None = None,
    ) -> int | None:
        """Get or create a paper by source id. Returns ``paper_pk``."""
        if not self.enabled:
            return None
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT paper_pk FROM papers WHERE source_paper_id = %s",
                        (source_paper_id,),
                    )
                    row = cur.fetchone()
                    if row:
                        return int(row[0])

                    cur.execute(
                        """
                        INSERT INTO papers (source_paper_id, title, metadata, first_seen_run_id)
                        VALUES (%s, %s, %s::jsonb, %s::uuid)
                        RETURNING paper_pk
                        """,
                        (
                            source_paper_id,
                            source_paper_id,
                            json.dumps({"pdf_path": pdf_path or ""}),
                            run_id or None,
                        ),
                    )
                    paper_pk = int(cur.fetchone()[0])
                conn.commit()
            return paper_pk
        except Exception as exc:
            log.warning(
                kv("db.paper_get_or_create_failed", paper=source_paper_id, error=str(exc)[:300])
            )
            return None

    def get_or_create_paper_file(
        self,
        paper_pk: int,
        pdf_hash: str,
        pdf_path: str = "",
        size_bytes: int | None = None,
        page_count: int | None = None,
    ) -> int | None:
        """Get or create a (paper, pdf_hash) row. Returns ``paper_file_id``."""
        if not self.enabled or not paper_pk or not pdf_hash:
            return None
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO paper_files (paper_pk, pdf_hash, pdf_path, size_bytes, page_count)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (paper_pk, pdf_hash) DO UPDATE SET
                        pdf_path = CASE
                            WHEN EXCLUDED.pdf_path <> '' THEN EXCLUDED.pdf_path
                            ELSE paper_files.pdf_path END,
                        size_bytes = COALESCE(EXCLUDED.size_bytes, paper_files.size_bytes),
                        page_count = COALESCE(EXCLUDED.page_count, paper_files.page_count)
                    RETURNING paper_file_id
                    """,
                    (paper_pk, pdf_hash, pdf_path, size_bytes, page_count),
                )
                paper_file_id = int(cur.fetchone()[0])
            conn.commit()
        return paper_file_id

    def allocate_canonical_ids(
        self,
        source_ids: list[str],
        theme_id: str | None = None,
    ) -> dict[str, str]:
        """Assign stable ``P001``... labels **within one theme**.

        A paper already in the theme keeps its label; new papers take the next
        unused number. Different themes each start at P001.
        """
        ordered = list(dict.fromkeys(str(sid) for sid in source_ids))
        if not self.enabled:
            return {sid: f"P{i:03d}" for i, sid in enumerate(ordered, 1)}

        if not theme_id:
            theme_id = self.ensure_theme("default")
        if not theme_id:
            return {sid: f"P{i:03d}" for i, sid in enumerate(ordered, 1)}

        existing: dict[str, str] = {}
        used: set[str] = set()
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT p.source_paper_id, tp.canonical_paper_id
                        FROM theme_papers tp
                        JOIN papers p ON p.paper_pk = tp.paper_pk
                        WHERE tp.theme_id = %s::uuid AND p.source_paper_id = ANY(%s)
                        """,
                        (theme_id, ordered),
                    )
                    existing = {row[0]: row[1] for row in cur.fetchall()}

                    cur.execute(
                        "SELECT canonical_paper_id FROM theme_papers WHERE theme_id = %s::uuid",
                        (theme_id,),
                    )
                    used = {row[0] for row in cur.fetchall()}
                conn.commit()
        except Exception as exc:
            log.warning(
                kv(
                    "db.canonical_id_lookup_failed",
                    error=str(exc)[:300],
                    fallback="positional",
                    hint="Canonical IDs fall back to run-order numbering.",
                )
            )

        mapping: dict[str, str] = {}
        next_num = 1
        reused = 0
        for source_id in ordered:
            canonical_id = existing.get(source_id)
            if canonical_id:
                reused += 1
            else:
                while f"P{next_num:03d}" in used:
                    next_num += 1
                canonical_id = f"P{next_num:03d}"
                used.add(canonical_id)
                next_num += 1
            mapping[source_id] = canonical_id

        log.info(
            kv(
                "db.canonical_ids_assigned",
                theme_id=theme_id,
                papers=len(mapping),
                reused=reused,
                allocated=len(mapping) - reused,
                ids=",".join(list(mapping.values())[:20]),
            )
        )
        return mapping

    def register_theme_papers(
        self,
        theme_id: str,
        entries: list[CitationMapEntry],
        payloads: dict[str, dict] | None = None,
        run_id: str | None = None,
    ) -> dict[str, str]:
        """Upsert papers, aliases and theme membership. Returns source -> label."""
        if not self.enabled or not theme_id or not entries:
            return {}
        payloads = payloads or {}
        mapping: dict[str, str] = {}
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    for entry in entries:
                        pdata = payloads.get(entry.source_paper_id) or {}
                        authors = pdata.get("authors")
                        if not isinstance(authors, list):
                            authors = []
                        venue = str(pdata.get("venue") or pdata.get("journal") or "")
                        doi = pdata.get("doi")
                        doi = str(doi).strip() if doi else None

                        cur.execute(
                            """
                            INSERT INTO papers (
                                source_paper_id, doi, title, year, venue, authors,
                                metadata, first_seen_run_id
                            )
                            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::uuid)
                            ON CONFLICT (source_paper_id) DO UPDATE SET
                                doi = COALESCE(EXCLUDED.doi, papers.doi),
                                title = CASE
                                    WHEN EXCLUDED.title <> '' THEN EXCLUDED.title
                                    ELSE papers.title END,
                                year = COALESCE(EXCLUDED.year, papers.year),
                                venue = CASE
                                    WHEN EXCLUDED.venue <> '' THEN EXCLUDED.venue
                                    ELSE papers.venue END,
                                authors = CASE
                                    WHEN EXCLUDED.authors <> '[]'::jsonb THEN EXCLUDED.authors
                                    ELSE papers.authors END,
                                metadata = EXCLUDED.metadata,
                                updated_at = NOW()
                            RETURNING paper_pk
                            """,
                            (
                                entry.source_paper_id,
                                doi,
                                entry.title or entry.source_paper_id,
                                entry.year,
                                venue,
                                json.dumps(authors, ensure_ascii=False),
                                json.dumps(pdata, ensure_ascii=False),
                                run_id or None,
                            ),
                        )
                        paper_pk = int(cur.fetchone()[0])

                        cur.execute(
                            """
                            INSERT INTO theme_papers (
                                theme_id, paper_pk, canonical_paper_id, added_by_run_id
                            )
                            VALUES (%s::uuid, %s, %s, %s::uuid)
                            ON CONFLICT (theme_id, paper_pk) DO UPDATE SET
                                canonical_paper_id = theme_papers.canonical_paper_id
                            RETURNING canonical_paper_id
                            """,
                            (theme_id, paper_pk, entry.canonical_id, run_id or None),
                        )
                        label = str(cur.fetchone()[0])
                        mapping[entry.source_paper_id] = label

                        # Aliases are unique *per paper*; ambiguity is recorded
                        # instead of being resolved by overwriting another paper.
                        for alias, priority in (
                            (entry.canonical_id, 10),
                            (entry.source_paper_id, 50),
                        ):
                            if not alias:
                                continue
                            cur.execute(
                                """
                                INSERT INTO paper_aliases (paper_pk, alias, source, priority)
                                VALUES (%s, %s, 'auto', %s)
                                ON CONFLICT (paper_pk, alias) DO NOTHING
                                """,
                                (paper_pk, alias, priority),
                            )
                            cur.execute(
                                """
                                UPDATE paper_aliases pa
                                SET is_ambiguous = EXISTS (
                                    SELECT 1 FROM paper_aliases x
                                    WHERE x.alias = pa.alias AND x.paper_pk <> pa.paper_pk
                                )
                                WHERE pa.alias = %s
                                """,
                                (alias,),
                            )
                conn.commit()
            log.info(kv("db.papers_synced", theme_id=theme_id, count=len(mapping)))
        except Exception as exc:
            log.warning(kv("db.papers_sync_failed", error=str(exc)[:300]))
        return mapping

    def sync_papers_and_aliases(
        self,
        extracted_dir: Path,
        theme_id: str | None = None,
        run_id: str | None = None,
    ) -> list[CitationMapEntry]:
        """Upsert extracted papers from a directory of JSON files."""
        payloads: dict[str, dict] = {}
        for fp in sorted(extracted_dir.glob("*.json")):
            try:
                obj = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                obj = {}
            source_id = str(obj.get("paper_id") or fp.stem)
            payloads[source_id] = obj

        canonical_map = self.allocate_canonical_ids(list(payloads), theme_id=theme_id)
        entries: list[CitationMapEntry] = []
        for source_id, obj in payloads.items():
            entries.append(
                CitationMapEntry(
                    canonical_id=canonical_map.get(source_id, source_id),
                    source_paper_id=source_id,
                    title=str(obj.get("title") or source_id),
                    year=self._safe_year(obj.get("year")),
                )
            )
        if theme_id:
            self.register_theme_papers(theme_id, entries, payloads, run_id=run_id)
        return entries

    def save_citation_map(self, entries: list[CitationMapEntry], path: Path | None = None) -> dict[str, Any]:
        payload = {
            "version": 2,
            "generated_by": "postgres_store",
            "entries": [
                {
                    "canonical_id": e.canonical_id,
                    "source_paper_id": e.source_paper_id,
                    "title": e.title,
                    "year": e.year,
                }
                for e in entries
            ],
            "canonical_to_source": {e.canonical_id: e.source_paper_id for e in entries},
            "source_to_canonical": {e.source_paper_id: e.canonical_id for e in entries},
        }
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return payload

    def load_citation_map(self, theme_id: str | None = None) -> dict[str, str]:
        """Return label -> source id, optionally limited to one theme."""
        if not self.enabled:
            return {}
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if theme_id:
                        cur.execute(
                            """
                            SELECT tp.canonical_paper_id, p.source_paper_id
                            FROM theme_papers tp
                            JOIN papers p ON p.paper_pk = tp.paper_pk
                            WHERE tp.theme_id = %s::uuid
                            """,
                            (theme_id,),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT tp.canonical_paper_id, p.source_paper_id
                            FROM theme_papers tp
                            JOIN papers p ON p.paper_pk = tp.paper_pk
                            """
                        )
                    rows = cur.fetchall()
            return {str(r[0]): str(r[1]) for r in rows}
        except Exception as exc:
            log.warning(kv("db.citation_map_load_failed", error=str(exc)[:200]))
            return {}

    def _theme_paper_id(self, cur, theme_id: str, reference: str) -> int | None:
        """Resolve a label/source-id/alias to ``theme_paper_id`` within a theme."""
        cur.execute(
            """
            SELECT theme_paper_id FROM theme_papers
            WHERE theme_id = %s::uuid AND canonical_paper_id = %s
            """,
            (theme_id, reference),
        )
        row = cur.fetchone()
        if row:
            return int(row[0])
        cur.execute(
            """
            SELECT tp.theme_paper_id
            FROM theme_papers tp
            JOIN paper_aliases pa ON pa.paper_pk = tp.paper_pk
            WHERE tp.theme_id = %s::uuid AND pa.alias = %s
            ORDER BY pa.priority ASC, pa.alias_id ASC
            LIMIT 1
            """,
            (theme_id, reference),
        )
        row = cur.fetchone()
        return int(row[0]) if row else None

    # ------------------------------------------------------------- artifacts

    def record_artifact(
        self,
        run_id: str,
        logical_name: str,
        artifact_type: str,
        local_path: str,
        content: str = "",
        *,
        stage_name: str = "",
        content_format: str = "text",
        is_final_output: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not self.enabled or not run_id:
            return
        merged_metadata = dict(metadata or {})
        if content_format:
            merged_metadata.setdefault("content_format", content_format)
        text = content if isinstance(content, str) else str(content)
        checksum = hashlib.sha256(text.encode("utf-8")).hexdigest()
        merged_metadata.setdefault("checksum_sha256", checksum)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO artifacts (
                        run_id, logical_name, artifact_type, local_path, content,
                        metadata, stage_name, is_final_output, checksum_sha256,
                        content_bytes, content_encoding
                    )
                    VALUES (%s::uuid, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, 'utf8')
                    ON CONFLICT (run_id, logical_name) DO UPDATE SET
                        artifact_type = EXCLUDED.artifact_type,
                        local_path = EXCLUDED.local_path,
                        content = EXCLUDED.content,
                        metadata = EXCLUDED.metadata,
                        stage_name = EXCLUDED.stage_name,
                        is_final_output = EXCLUDED.is_final_output,
                        checksum_sha256 = EXCLUDED.checksum_sha256,
                        content_bytes = EXCLUDED.content_bytes
                    """,
                    (
                        run_id,
                        logical_name,
                        artifact_type,
                        local_path,
                        text,
                        json.dumps(merged_metadata, ensure_ascii=False),
                        stage_name,
                        is_final_output,
                        checksum,
                        len(text.encode("utf-8")),
                    ),
                )
            conn.commit()

    def load_json_artifacts(self, run_id: str, logical_name_prefix: str = "") -> dict[str, Any]:
        """Load JSON artifacts for a run as {logical_name: parsed_json_or_raw_text}."""
        if not self.enabled or not run_id:
            return {}
        with self._connect() as conn:
            with conn.cursor() as cur:
                if logical_name_prefix:
                    cur.execute(
                        """
                        SELECT logical_name, content
                        FROM artifacts
                        WHERE run_id = %s::uuid AND logical_name LIKE %s
                        ORDER BY created_at ASC
                        """,
                        (run_id, f"{logical_name_prefix}%"),
                    )
                else:
                    cur.execute(
                        """
                        SELECT logical_name, content
                        FROM artifacts
                        WHERE run_id = %s::uuid
                        ORDER BY created_at ASC
                        """,
                        (run_id,),
                    )
                rows = [(str(r[0]), str(r[1] or "")) for r in cur.fetchall()]

        result: dict[str, Any] = {}
        for logical_name, content in rows:
            try:
                result[logical_name] = json.loads(content)
            except Exception:
                result[logical_name] = content
        return result

    def record_metric(
        self,
        run_id: str,
        metric_name: str,
        metric_value: float | None,
        metric_json: dict[str, Any] | None = None,
        node_name: str = "pipeline",
    ) -> None:
        if not self.enabled or not run_id:
            return
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO metrics (run_id, node_name, metric_name, metric_value, metric_json)
                    VALUES (%s::uuid, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (run_id, node_name, metric_name) DO UPDATE SET
                        metric_value = EXCLUDED.metric_value,
                        metric_json = EXCLUDED.metric_json
                    """,
                    (
                        run_id,
                        node_name,
                        metric_name,
                        metric_value,
                        json.dumps(metric_json or {}, ensure_ascii=False),
                    ),
                )
            conn.commit()

    # ------------------------------------------------------- processing cache

    def get_cached_output(
        self, paper_pk: int, input_hash: str, stage: str
    ) -> dict[str, Any] | None:
        """Return cached stage output for ``(paper, stage input hash)``."""
        if not self.enabled:
            return None
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT output_json, processing_metadata
                        FROM paper_processing_cache
                        WHERE paper_pk = %s AND input_hash = %s AND stage = %s
                        LIMIT 1
                        """,
                        (paper_pk, input_hash, stage),
                    )
                    row = cur.fetchone()
            if not row:
                return None
            result = dict(row[0]) if isinstance(row[0], dict) else {}
            result["_cache_metadata"] = row[1]
            return result
        except Exception as exc:
            log.warning(kv("db.cache_read_failed", stage=stage, error=str(exc)[:200]))
            return None

    def save_cached_output(
        self,
        paper_pk: int,
        input_hash: str,
        stage: str,
        output: dict[str, Any],
        processing_metadata: dict[str, Any] | None = None,
        model: str = "",
    ) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO paper_processing_cache (
                            paper_pk, input_hash, stage, output_json,
                            processing_metadata, model
                        )
                        VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s)
                        ON CONFLICT (paper_pk, input_hash, stage) DO UPDATE SET
                            output_json = EXCLUDED.output_json,
                            processing_metadata = EXCLUDED.processing_metadata,
                            model = EXCLUDED.model,
                            updated_at = NOW()
                        """,
                        (
                            paper_pk,
                            input_hash,
                            stage,
                            json.dumps(output, ensure_ascii=False),
                            json.dumps(processing_metadata or {}, ensure_ascii=False),
                            model,
                        ),
                    )
                conn.commit()
        except Exception as exc:
            log.warning(kv("db.cache_write_failed", stage=stage, error=str(exc)[:200]))

    def get_cache_stats(self) -> dict[str, Any]:
        if not self.enabled:
            return {}
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT stage, COUNT(*), COUNT(DISTINCT paper_pk)
                    FROM paper_processing_cache
                    GROUP BY stage
                    """
                )
                rows = cur.fetchall()
        return {
            str(row[0]): {
                "total_cached": int(row[1]),
                "unique_papers": int(row[2]),
            }
            for row in rows
        }

    def invalidate_cache_for_paper(self, paper_pk: int, stage: str | None = None) -> int:
        if not self.enabled:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                if stage:
                    cur.execute(
                        """
                        DELETE FROM paper_processing_cache
                        WHERE paper_pk = %s AND stage = %s
                        """,
                        (paper_pk, stage),
                    )
                else:
                    cur.execute(
                        """
                        DELETE FROM paper_processing_cache WHERE paper_pk = %s
                        """,
                        (paper_pk,),
                    )
                deleted = cur.rowcount
            conn.commit()
        return deleted

    # -------------------------------------------------------------- embeddings

    def save_paper_embeddings(
        self,
        paper_id: str,
        embeddings: list[float],
        model_name: str = "all-MiniLM-L6-v2",
        model_revision: str = "",
    ) -> None:
        """Store one 384-d embedding for a paper."""
        if not self.enabled:
            return
        if self._paper_embeddings_available is False:
            return
        if len(embeddings) != 384:
            log.warning(
                kv(
                    "db.embedding_dim_mismatch",
                    paper=paper_id,
                    expected=384,
                    got=len(embeddings),
                    hint="paper_embeddings is fixed at 384 dimensions.",
                )
            )
            return

        paper_pk = self.get_or_create_paper_pk(paper_id)
        if not paper_pk:
            return

        with self._connect() as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        """
                        INSERT INTO paper_embeddings (
                            paper_pk, model_name, model_revision, embedding_dim, embedding
                        )
                        VALUES (%s, %s, %s, 384, %s::vector)
                        ON CONFLICT (paper_pk, model_name) DO UPDATE SET
                            embedding = EXCLUDED.embedding,
                            model_revision = EXCLUDED.model_revision
                        """,
                        (paper_pk, model_name, model_revision, embeddings),
                    )
                    self._paper_embeddings_available = True
                except Exception as exc:
                    msg = str(exc)
                    if (
                        'type "vector" does not exist' in msg
                        or 'relation "paper_embeddings" does not exist' in msg
                        or "cannot cast type" in msg
                    ):
                        conn.rollback()
                        self._ensure_paper_embeddings_fallback_table(conn)
                        with conn.cursor() as cur2:
                            cur2.execute(
                                """
                                INSERT INTO paper_embeddings (
                                    paper_pk, model_name, model_revision, embedding_dim, embedding
                                )
                                VALUES (%s, %s, %s, 384, %s::double precision[])
                                ON CONFLICT (paper_pk, model_name) DO UPDATE SET
                                    embedding = EXCLUDED.embedding
                                """,
                                (paper_pk, model_name, model_revision, embeddings),
                            )
                        self._paper_embeddings_available = True
                    else:
                        raise
            conn.commit()

    # ------------------------------------------------------------ survey text

    @staticmethod
    def _parse_markdown_sections(markdown_text: str) -> list[dict]:
        """Split markdown into sections with order, level and parent links."""
        sections: list[dict] = []
        current: dict | None = None
        offset = 0
        stack: list[tuple[int, int]] = []  # (level, index into sections)

        for line in markdown_text.split("\n"):
            match = re.match(r"^(#{1,6})\s+(.+)$", line)
            if match:
                if current is not None:
                    current["content"] = current["content"].rstrip("\n")
                    sections.append(current)
                level = len(match.group(1))
                while stack and stack[-1][0] >= level:
                    stack.pop()
                current = {
                    "heading": match.group(2).strip(),
                    "level": level,
                    "content": "",
                    "char_start": offset,
                    "parent_index": stack[-1][1] if stack else None,
                }
                stack.append((level, len(sections)))
            elif current is not None:
                current["content"] += line + "\n"
            offset += len(line) + 1

        if current is not None:
            current["content"] = current["content"].rstrip("\n")
            sections.append(current)
        return sections

    @staticmethod
    def _extract_citations_from_text(text: str) -> list[dict]:
        """Extract ``[@P001]`` markers with their character offset.

        Handles grouped citations such as ``[@P001; @P002]`` (the ``@`` must be
        part of the bracket character class, otherwise the group never closes).
        """
        citations: list[dict] = []
        for match in re.finditer(r"\[([@A-Za-z0-9_:\-.; ]+)\]", text):
            raw_text = match.group(0)
            for paper_match in re.finditer(r"@([A-Za-z0-9_:\-.]+)", match.group(1)):
                citations.append(
                    {
                        "paper_id": paper_match.group(1),
                        "raw_text": raw_text,
                        "offset": match.start(),
                        "sentence_index": text[: match.start()].count("."),
                    }
                )
        return citations

    @staticmethod
    def _extract_claims_from_text(text: str) -> list[dict]:
        """Split into sentences, keeping offsets and cited paper ids."""
        claims: list[dict] = []
        for match in re.finditer(r"[^.!?\n]+[.!?]?", text):
            sentence = match.group(0).strip()
            if len(sentence) < 20:
                continue
            cited = re.findall(r"@([A-Za-z0-9_:\-.]+)", sentence)
            claims.append(
                {
                    "text": sentence,
                    "has_citation": bool(cited),
                    "cited_papers": cited,
                    "offset": match.start(),
                }
            )
        return claims

    def save_survey_sections(self, run_id: str, markdown_text: str) -> None:
        """Persist sections; idempotent on (run_id, section_order)."""
        if not self.enabled or not run_id:
            return
        sections = self._parse_markdown_sections(markdown_text)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    id_by_index: dict[int, int] = {}
                    for order, section in enumerate(sections):
                        parent_index = section.get("parent_index")
                        parent_id = id_by_index.get(parent_index) if parent_index is not None else None
                        cur.execute(
                            """
                            INSERT INTO sections (
                                run_id, parent_section_id, heading, level,
                                section_order, content_md, char_count
                            )
                            VALUES (%s::uuid, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (run_id, section_order) DO UPDATE SET
                                heading = EXCLUDED.heading,
                                level = EXCLUDED.level,
                                content_md = EXCLUDED.content_md,
                                char_count = EXCLUDED.char_count,
                                parent_section_id = EXCLUDED.parent_section_id
                            RETURNING section_id
                            """,
                            (
                                run_id,
                                parent_id,
                                section["heading"],
                                section["level"],
                                order,
                                section["content"],
                                len(section["content"]),
                            ),
                        )
                        id_by_index[order] = int(cur.fetchone()[0])
                conn.commit()
        except Exception as exc:
            log.warning(kv("db.sections_save_failed", run_id=run_id, error=str(exc)[:300]))

    def save_citations(self, run_id: str, markdown_text: str) -> None:
        """Persist citations, resolving each label to this run's theme_papers."""
        if not self.enabled or not run_id:
            return
        theme_id = self.get_theme_id_for_run(run_id)
        if not theme_id:
            return
        sections = self._parse_markdown_sections(markdown_text)
        saved = 0
        unresolved = 0
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT section_order, section_id FROM sections WHERE run_id = %s::uuid",
                        (run_id,),
                    )
                    section_ids = {int(r[0]): int(r[1]) for r in cur.fetchall()}

                    for order, section in enumerate(sections):
                        section_id = section_ids.get(order)
                        if not section_id:
                            continue
                        for citation in self._extract_citations_from_text(section["content"]):
                            theme_paper_id = self._theme_paper_id(
                                cur, theme_id, citation["paper_id"]
                            )
                            if not theme_paper_id:
                                unresolved += 1
                                continue
                            cur.execute(
                                """
                                INSERT INTO citations (
                                    run_id, section_id, theme_paper_id, sentence_index,
                                    char_offset, raw_citation_text
                                )
                                VALUES (%s::uuid, %s, %s, %s, %s, %s)
                                ON CONFLICT (run_id, section_id, char_offset, theme_paper_id)
                                DO NOTHING
                                """,
                                (
                                    run_id,
                                    section_id,
                                    theme_paper_id,
                                    citation["sentence_index"],
                                    citation["offset"],
                                    citation["raw_text"],
                                ),
                            )
                            saved += 1
                conn.commit()
            log.info(kv("db.citations_saved", run_id=run_id, count=saved, unresolved=unresolved))
        except Exception as exc:
            log.warning(kv("db.citations_save_failed", run_id=run_id, error=str(exc)[:300]))

    def save_claims_with_evidence(
        self,
        run_id: str,
        markdown_text: str,
        extracted_facts: dict | None = None,
    ) -> None:
        """Persist sentence-level claims and their cited papers."""
        if not self.enabled or not run_id:
            return
        theme_id = self.get_theme_id_for_run(run_id)
        if not theme_id:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM claims WHERE run_id = %s::uuid AND source = 'splitter' LIMIT 1",
                        (run_id,),
                    )
                    if cur.fetchone():
                        conn.commit()
                        return

                    cur.execute(
                        "SELECT section_order, section_id FROM sections WHERE run_id = %s::uuid",
                        (run_id,),
                    )
                    section_ids = {int(r[0]): int(r[1]) for r in cur.fetchall()}

                    saved = 0
                    for order, section in enumerate(self._parse_markdown_sections(markdown_text)):
                        section_id = section_ids.get(order)
                        for claim in self._extract_claims_from_text(section["content"]):
                            cur.execute(
                                """
                                INSERT INTO claims (
                                    run_id, section_id, sentence_index, char_offset,
                                    claim_text, has_citation, source
                                )
                                VALUES (%s::uuid, %s, %s, %s, %s, %s, 'splitter')
                                RETURNING claim_id
                                """,
                                (
                                    run_id,
                                    section_id,
                                    section["content"][: claim["offset"]].count("."),
                                    claim["offset"],
                                    claim["text"],
                                    claim["has_citation"],
                                ),
                            )
                            claim_id = int(cur.fetchone()[0])
                            saved += 1
                            for reference in claim["cited_papers"]:
                                theme_paper_id = self._theme_paper_id(cur, theme_id, reference)
                                if not theme_paper_id:
                                    continue
                                cur.execute(
                                    """
                                    INSERT INTO claim_evidence (
                                        claim_id, theme_paper_id, verdict
                                    )
                                    VALUES (%s, %s, 'unverified')
                                    ON CONFLICT (claim_id, theme_paper_id) DO NOTHING
                                    """,
                                    (claim_id, theme_paper_id),
                                )
                conn.commit()
            log.info(kv("db.claims_saved", run_id=run_id, count=saved))
        except Exception as exc:
            log.warning(kv("db.claims_save_failed", run_id=run_id, error=str(exc)[:300]))

    # ---------------------------------------------------- quality / telemetry

    def record_verification(self, run_id: str, report: dict, attempt: int = 1) -> None:
        """Normalise a verifier report into verification_runs + claim_evidence."""
        if not self.enabled or not run_id or not isinstance(report, dict):
            return
        theme_id = self.get_theme_id_for_run(run_id)
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO verification_runs (
                            run_id, attempt, status, total_claims_checked,
                            grounding_claims_checked, total_violations,
                            hallucination_rate, repair_triggered, layers_executed,
                            grounding_llm_failures, low_confidence, error
                        )
                        VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s,
                                %s::jsonb, %s, %s, %s)
                        ON CONFLICT (run_id, attempt) DO UPDATE SET
                            status = EXCLUDED.status,
                            total_claims_checked = EXCLUDED.total_claims_checked,
                            grounding_claims_checked = EXCLUDED.grounding_claims_checked,
                            total_violations = EXCLUDED.total_violations,
                            hallucination_rate = EXCLUDED.hallucination_rate,
                            repair_triggered = EXCLUDED.repair_triggered,
                            layers_executed = EXCLUDED.layers_executed,
                            grounding_llm_failures = EXCLUDED.grounding_llm_failures,
                            low_confidence = EXCLUDED.low_confidence,
                            error = EXCLUDED.error
                        """,
                        (
                            run_id,
                            attempt,
                            str(report.get("status") or "completed"),
                            int(report.get("total_claims_checked") or 0),
                            int(report.get("grounding_claims_checked") or 0),
                            int(report.get("total_violations") or 0),
                            report.get("hallucination_rate"),
                            bool(report.get("repair_triggered")),
                            json.dumps(report.get("layers_executed") or [], ensure_ascii=False),
                            int(report.get("grounding_llm_failures") or 0),
                            int(report.get("low_confidence") or 0),
                            report.get("error"),
                        ),
                    )

                    if not theme_id:
                        conn.commit()
                        return

                    violations = report.get("violations") or []
                    saved = 0
                    for violation in violations:
                        if not isinstance(violation, dict):
                            continue
                        claim_text = str(violation.get("claim_text") or "").strip()
                        if not claim_text:
                            continue
                        verdict = str(violation.get("verdict") or "unsupported")
                        if verdict not in (
                            "supported",
                            "partially_supported",
                            "unsupported",
                            "unverified",
                        ):
                            verdict = "unverified"
                        confidence = str(violation.get("confidence") or "").lower() or None
                        if confidence not in ("high", "medium", "low"):
                            confidence = None
                        cited = violation.get("cited_ids") or []

                        cur.execute(
                            """
                            SELECT claim_id FROM claims
                            WHERE run_id = %s::uuid AND claim_text = %s
                            LIMIT 1
                            """,
                            (run_id, claim_text),
                        )
                        row = cur.fetchone()
                        if row:
                            claim_id = int(row[0])
                        else:
                            cur.execute(
                                """
                                INSERT INTO claims (
                                    run_id, claim_text, has_citation, source
                                )
                                VALUES (%s::uuid, %s, %s, 'verifier')
                                RETURNING claim_id
                                """,
                                (run_id, claim_text, bool(cited)),
                            )
                            claim_id = int(cur.fetchone()[0])

                        for reference in cited:
                            theme_paper_id = self._theme_paper_id(cur, theme_id, str(reference))
                            if not theme_paper_id:
                                continue
                            cur.execute(
                                """
                                INSERT INTO claim_evidence (
                                    claim_id, theme_paper_id, verdict, confidence_label,
                                    evidence_quote, evidence_page, evidence_section,
                                    justification
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                                ON CONFLICT (claim_id, theme_paper_id) DO UPDATE SET
                                    verdict = EXCLUDED.verdict,
                                    confidence_label = EXCLUDED.confidence_label,
                                    evidence_quote = EXCLUDED.evidence_quote,
                                    evidence_page = EXCLUDED.evidence_page,
                                    evidence_section = EXCLUDED.evidence_section,
                                    justification = EXCLUDED.justification
                                """,
                                (
                                    claim_id,
                                    theme_paper_id,
                                    verdict,
                                    confidence,
                                    violation.get("evidence_quote"),
                                    violation.get("evidence_page"),
                                    violation.get("evidence_section"),
                                    violation.get("justification"),
                                ),
                            )
                            saved += 1
                conn.commit()
            log.info(
                kv(
                    "db.verification_saved",
                    run_id=run_id,
                    violations=len(report.get("violations") or []),
                    evidence_rows=saved,
                )
            )
        except Exception as exc:
            log.warning(kv("db.verification_save_failed", run_id=run_id, error=str(exc)[:300]))

    def record_rubric_scores(self, run_id: str, payload: dict) -> None:
        """Persist rubric criteria from a rubric evaluator payload."""
        if not self.enabled or not run_id or not isinstance(payload, dict):
            return
        scores = payload.get("scores") or {}
        if not isinstance(scores, dict) or not scores:
            return
        failing = set(payload.get("failing") or [])
        method = str(payload.get("method") or "llm")
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    for criterion, score in scores.items():
                        try:
                            value = float(score)
                        except (TypeError, ValueError):
                            continue
                        cur.execute(
                            """
                            INSERT INTO rubric_scores (
                                run_id, criterion, score, failing, method
                            )
                            VALUES (%s::uuid, %s, %s, %s, %s)
                            ON CONFLICT (run_id, criterion) DO UPDATE SET
                                score = EXCLUDED.score,
                                failing = EXCLUDED.failing,
                                method = EXCLUDED.method
                            """,
                            (run_id, str(criterion), value, criterion in failing, method),
                        )
                conn.commit()
        except Exception as exc:
            log.warning(kv("db.rubric_save_failed", run_id=run_id, error=str(exc)[:300]))

    def record_llm_call(self, record: dict) -> None:
        """Persist one LLM call (best effort; never raises)."""
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO llm_calls (
                            run_id, node_name, purpose, api_style, model,
                            prompt_chars, response_chars, latency_ms,
                            http_attempt, outer_attempt, outcome, error_message
                        )
                        VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            record.get("run_id") or None,
                            record.get("node") or "-",
                            record.get("purpose") or "",
                            record.get("api_style") or "",
                            record.get("model") or "",
                            int(record.get("prompt_chars") or 0),
                            int(record.get("response_chars") or 0),
                            record.get("latency_ms"),
                            record.get("http_attempt"),
                            record.get("outer_attempt"),
                            record.get("outcome") or "success",
                            record.get("error_message"),
                        ),
                    )
                conn.commit()
        except Exception as exc:
            log.debug(kv("db.llm_call_save_failed", error=str(exc)[:160]))

    def record_node_timing(
        self,
        run_id: str,
        node_name: str,
        seconds: float,
        status: str = "completed",
        attempt: int = 1,
    ) -> None:
        if not self.enabled or not run_id:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO run_nodes (run_id, node_name, attempt, status, duration_ms)
                        VALUES (%s::uuid, %s, %s, %s, %s)
                        ON CONFLICT (run_id, node_name, attempt) DO UPDATE SET
                            status = EXCLUDED.status,
                            duration_ms = EXCLUDED.duration_ms
                        """,
                        (run_id, node_name, attempt, status, int(float(seconds) * 1000)),
                    )
                conn.commit()
        except Exception as exc:
            log.warning(kv("db.node_timing_failed", node=node_name, error=str(exc)[:200]))

    def record_run_error(
        self,
        run_id: str,
        node_name: str,
        message: str,
        severity: str = "error",
        detail: dict | None = None,
    ) -> None:
        if not self.enabled or not run_id:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO run_errors (run_id, node_name, severity, message, detail)
                        VALUES (%s::uuid, %s, %s, %s, %s::jsonb)
                        """,
                        (
                            run_id,
                            node_name or "unknown",
                            severity,
                            str(message)[:4000],
                            json.dumps(detail or {}, ensure_ascii=False),
                        ),
                    )
                conn.commit()
        except Exception as exc:
            log.debug(kv("db.run_error_save_failed", error=str(exc)[:160]))

    # ---------------------------------------------------------- thresholds

    def get_benchmark_thresholds(self, profile: str = "default") -> dict[str, dict]:
        if not self.enabled:
            return {}
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT metric_name, min_value, max_value
                        FROM benchmark_thresholds
                        WHERE profile = %s AND is_active
                        """,
                        (profile,),
                    )
                    rows = cur.fetchall()
            return {
                str(row[0]): {
                    "min_value": float(row[1]) if row[1] is not None else None,
                    "max_value": float(row[2]) if row[2] is not None else None,
                }
                for row in rows
            }
        except Exception as exc:
            log.warning(kv("db.thresholds_load_failed", error=str(exc)[:200]))
            return {}
