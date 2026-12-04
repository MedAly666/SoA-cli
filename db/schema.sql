-- SurGen PostgreSQL schema (v2, theme-scoped)
--
-- Design notes
-- ------------
-- * A *theme* owns a corpus. The same paper can belong to several themes, but
--   its citation label (``P001``) is allocated **per theme**, so every survey
--   starts at P001 instead of continuing a global counter.
-- * ``papers`` holds identity only (DOI, title, hash). ``theme_papers`` holds
--   the per-theme membership *and* the citation label.
-- * ``citations`` / ``claim_evidence`` point at ``theme_papers`` rather than at
--   a paper, so renumbering one theme can never re-point another theme's rows.
-- * Expensive per-paper work (reader/extractor/critic, embeddings) is keyed by
--   paper identity, so a paper shared by two themes is processed once.
--
-- Apply with:  python scripts/reset_database.py      (destructive, full reset)
--              python -m scripts.init_database       (create missing objects)
--
-- Requires: PostgreSQL 13+, extensions ``pgcrypto`` (gen_random_uuid) and,
-- optionally, ``pgvector`` (ANN embeddings; falls back to DOUBLE PRECISION[]).

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- Migration bookkeeping
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- Themes: one corpus + one thematic contract
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS themes (
    theme_id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug               TEXT NOT NULL UNIQUE,
    title              TEXT NOT NULL DEFAULT '',
    description        TEXT NOT NULL DEFAULT '',
    theme_input        JSONB NOT NULL DEFAULT '{}'::jsonb,
    thematic_contract  JSONB NOT NULL DEFAULT '{}'::jsonb,
    contract_version   INTEGER NOT NULL DEFAULT 1 CHECK (contract_version > 0),
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_themes_active ON themes(is_active) WHERE is_active;

-- ---------------------------------------------------------------------------
-- Runs: one execution of the pipeline against a theme
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS runs (
    run_id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    theme_id             UUID NOT NULL REFERENCES themes(theme_id) ON DELETE CASCADE,
    thread_id            TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'running'
                         CHECK (status IN ('running', 'completed', 'failed', 'aborted')),
    topic                TEXT NOT NULL DEFAULT '',
    papers_dir           TEXT NOT NULL DEFAULT 'papers',
    pipeline_stage       TEXT,
    started_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at          TIMESTAMPTZ,
    wall_clock_seconds   DOUBLE PRECISION,
    exit_code            INTEGER,
    verification_passed  BOOLEAN,
    repair_iterations    INTEGER,
    repair_max_iterations INTEGER,
    error_count          INTEGER NOT NULL DEFAULT 0,
    papers_total         INTEGER NOT NULL DEFAULT 0,
    papers_processed     INTEGER NOT NULL DEFAULT 0,
    config               JSONB NOT NULL DEFAULT '{}'::jsonb,
    schema_version       INTEGER NOT NULL DEFAULT 2,
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX IF NOT EXISTS idx_runs_started  ON runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_theme    ON runs(theme_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_thread   ON runs(thread_id);
CREATE INDEX IF NOT EXISTS idx_runs_running  ON runs(status) WHERE status = 'running';

-- ---------------------------------------------------------------------------
-- Papers: global identity, no citation label
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS papers (
    paper_pk          BIGSERIAL PRIMARY KEY,
    source_paper_id   TEXT NOT NULL UNIQUE,
    doi               TEXT,
    title             TEXT NOT NULL DEFAULT '',
    year              INTEGER CHECK (year BETWEEN 1900 AND 2100),
    venue             TEXT NOT NULL DEFAULT '',
    authors           JSONB NOT NULL DEFAULT '[]'::jsonb,
    abstract          TEXT,
    metadata          JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen_run_id UUID REFERENCES runs(run_id) ON DELETE SET NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_papers_year ON papers(year);
CREATE INDEX IF NOT EXISTS idx_papers_doi  ON papers(lower(doi)) WHERE doi IS NOT NULL;

-- Aliases resolve text -> paper. Uniqueness is per paper, never global: two
-- works may share an abbreviation, and the ambiguity is recorded, not merged.
CREATE TABLE IF NOT EXISTS paper_aliases (
    alias_id    BIGSERIAL PRIMARY KEY,
    paper_pk    BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    alias       TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'auto'
                CHECK (source IN ('auto', 'filename', 'title', 'manual')),
    priority    INTEGER NOT NULL DEFAULT 100,
    is_ambiguous BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (paper_pk, alias)
);

CREATE INDEX IF NOT EXISTS idx_paper_aliases_alias ON paper_aliases(alias);

-- Physical files: one row per (paper, pdf hash). Cache keys hang off this.
CREATE TABLE IF NOT EXISTS paper_files (
    paper_file_id BIGSERIAL PRIMARY KEY,
    paper_pk      BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    pdf_hash      TEXT NOT NULL,
    pdf_path      TEXT NOT NULL DEFAULT '',
    size_bytes    BIGINT,
    page_count    INTEGER,
    is_current    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (paper_pk, pdf_hash)
);

CREATE INDEX IF NOT EXISTS idx_paper_files_hash ON paper_files(pdf_hash);

-- The join that carries the per-theme citation label.
CREATE TABLE IF NOT EXISTS theme_papers (
    theme_paper_id     BIGSERIAL PRIMARY KEY,
    theme_id           UUID NOT NULL REFERENCES themes(theme_id) ON DELETE CASCADE,
    paper_pk           BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    canonical_paper_id TEXT NOT NULL
                       CHECK (canonical_paper_id ~ '^P[0-9]{3,}$'),
    role               TEXT NOT NULL DEFAULT 'core'
                       CHECK (role IN ('core', 'related', 'background')),
    added_by_run_id    UUID REFERENCES runs(run_id) ON DELETE SET NULL,
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (theme_id, canonical_paper_id),
    UNIQUE (theme_id, paper_pk)
);

CREATE INDEX IF NOT EXISTS idx_theme_papers_paper ON theme_papers(paper_pk);
CREATE INDEX IF NOT EXISTS idx_theme_papers_label ON theme_papers(theme_id, canonical_paper_id);

-- ---------------------------------------------------------------------------
-- Embeddings + per-paper processing cache (global, reused across themes)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS paper_embeddings (
    embedding_id    BIGSERIAL PRIMARY KEY,
    paper_pk        BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    model_name      TEXT NOT NULL,
    model_revision  TEXT NOT NULL DEFAULT '',
    embedding_dim   SMALLINT NOT NULL DEFAULT 384 CHECK (embedding_dim = 384),
    distance_metric TEXT NOT NULL DEFAULT 'cosine'
                    CHECK (distance_metric IN ('cosine', 'l2', 'ip')),
    embedding       VECTOR(384) NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (paper_pk, model_name)
);

CREATE INDEX IF NOT EXISTS idx_paper_embeddings_model ON paper_embeddings(model_name);
CREATE INDEX IF NOT EXISTS idx_paper_embeddings_ann
    ON paper_embeddings USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);

CREATE TABLE IF NOT EXISTS paper_processing_cache (
    cache_id            BIGSERIAL PRIMARY KEY,
    paper_pk            BIGINT NOT NULL REFERENCES papers(paper_pk) ON DELETE CASCADE,
    -- Hash of the *stage input*: the PDF SHA256 for ``reader``, the serialized
    -- content hash for ``extractor`` / ``critic``. Deliberately not shared with
    -- ``paper_files``: only the reader sees a PDF file.
    input_hash          TEXT NOT NULL,
    stage               TEXT NOT NULL
                        CHECK (stage IN ('reader', 'extractor', 'critic')),
    output_json         JSONB NOT NULL,
    processing_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    model               TEXT NOT NULL DEFAULT '',
    prompt_chars        INTEGER,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (paper_pk, input_hash, stage)
);

CREATE INDEX IF NOT EXISTS idx_paper_cache_lookup ON paper_processing_cache(paper_pk, stage);

-- ---------------------------------------------------------------------------
-- Survey output
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS sections (
    section_id        BIGSERIAL PRIMARY KEY,
    run_id            UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    parent_section_id BIGINT REFERENCES sections(section_id) ON DELETE SET NULL,
    heading           TEXT NOT NULL,
    level             SMALLINT NOT NULL CHECK (level BETWEEN 1 AND 6),
    section_order     INTEGER NOT NULL,
    content_md        TEXT NOT NULL DEFAULT '',
    char_count        INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, section_order)
);

CREATE INDEX IF NOT EXISTS idx_sections_run ON sections(run_id, section_order);

CREATE TABLE IF NOT EXISTS citations (
    citation_id        BIGSERIAL PRIMARY KEY,
    run_id             UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    section_id         BIGINT NOT NULL REFERENCES sections(section_id) ON DELETE CASCADE,
    theme_paper_id     BIGINT NOT NULL REFERENCES theme_papers(theme_paper_id) ON DELETE CASCADE,
    sentence_index     INTEGER,
    char_offset        INTEGER NOT NULL DEFAULT 0,
    raw_citation_text  TEXT NOT NULL DEFAULT '',
    is_valid           BOOLEAN NOT NULL DEFAULT TRUE,
    invalid_reason     TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, section_id, char_offset, theme_paper_id)
);

CREATE INDEX IF NOT EXISTS idx_citations_run   ON citations(run_id);
CREATE INDEX IF NOT EXISTS idx_citations_sec   ON citations(section_id);
CREATE INDEX IF NOT EXISTS idx_citations_paper ON citations(theme_paper_id);

CREATE TABLE IF NOT EXISTS claims (
    claim_id       BIGSERIAL PRIMARY KEY,
    run_id         UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    section_id     BIGINT REFERENCES sections(section_id) ON DELETE SET NULL,
    sentence_index INTEGER,
    char_offset    INTEGER NOT NULL DEFAULT 0,
    claim_text     TEXT NOT NULL,
    has_citation   BOOLEAN NOT NULL DEFAULT FALSE,
    source         TEXT NOT NULL DEFAULT 'splitter'
                   CHECK (source IN ('splitter', 'verifier', 'writer')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_claims_run    ON claims(run_id);
CREATE INDEX IF NOT EXISTS idx_claims_sec    ON claims(section_id);
CREATE INDEX IF NOT EXISTS idx_claims_source ON claims(run_id, source);
CREATE INDEX IF NOT EXISTS idx_claims_text   ON claims(run_id, md5(claim_text));

-- Claim -> paper link *with the evidence that justifies it*. The old schema
-- stored a hardcoded confidence of 1.0 and had nowhere to put the quote.
CREATE TABLE IF NOT EXISTS claim_evidence (
    claim_evidence_id  BIGSERIAL PRIMARY KEY,
    claim_id           BIGINT NOT NULL REFERENCES claims(claim_id) ON DELETE CASCADE,
    theme_paper_id     BIGINT NOT NULL REFERENCES theme_papers(theme_paper_id) ON DELETE CASCADE,
    verdict            TEXT NOT NULL DEFAULT 'unverified'
                       CHECK (verdict IN ('supported', 'partially_supported',
                                          'unsupported', 'unverified')),
    confidence_label   TEXT CHECK (confidence_label IN ('high', 'medium', 'low')),
    confidence_score   DOUBLE PRECISION,
    evidence_quote     TEXT,
    evidence_page      INTEGER,
    evidence_section   TEXT,
    justification      TEXT,
    verifier_model     TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (claim_id, theme_paper_id)
);

CREATE INDEX IF NOT EXISTS idx_claim_evidence_claim ON claim_evidence(claim_id);
CREATE INDEX IF NOT EXISTS idx_claim_evidence_paper ON claim_evidence(theme_paper_id);
CREATE INDEX IF NOT EXISTS idx_claim_evidence_verdict ON claim_evidence(verdict);

-- ---------------------------------------------------------------------------
-- Quality signals (are facts, not JSON blobs)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS verification_runs (
    verification_id         BIGSERIAL PRIMARY KEY,
    run_id                  UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    attempt                 INTEGER NOT NULL DEFAULT 1,
    status                  TEXT NOT NULL DEFAULT 'completed',
    total_claims_checked    INTEGER NOT NULL DEFAULT 0,
    grounding_claims_checked INTEGER NOT NULL DEFAULT 0,
    total_violations        INTEGER NOT NULL DEFAULT 0,
    hallucination_rate      DOUBLE PRECISION,
    repair_triggered        BOOLEAN NOT NULL DEFAULT FALSE,
    layers_executed         JSONB NOT NULL DEFAULT '[]'::jsonb,
    grounding_llm_failures  INTEGER NOT NULL DEFAULT 0,
    low_confidence          INTEGER NOT NULL DEFAULT 0,
    error                   TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, attempt)
);

CREATE INDEX IF NOT EXISTS idx_verification_run ON verification_runs(run_id);

CREATE TABLE IF NOT EXISTS rubric_scores (
    rubric_score_id BIGSERIAL PRIMARY KEY,
    run_id          UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    criterion       TEXT NOT NULL,
    score           DOUBLE PRECISION NOT NULL,
    max_score       DOUBLE PRECISION NOT NULL DEFAULT 5,
    failing         BOOLEAN NOT NULL DEFAULT FALSE,
    method          TEXT NOT NULL DEFAULT 'llm',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, criterion)
);

CREATE INDEX IF NOT EXISTS idx_rubric_run ON rubric_scores(run_id);

CREATE TABLE IF NOT EXISTS repair_iterations (
    repair_iteration_id BIGSERIAL PRIMARY KEY,
    run_id              UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    iteration           INTEGER NOT NULL,
    trigger             TEXT NOT NULL DEFAULT 'verifier'
                        CHECK (trigger IN ('verifier', 'reflector')),
    violations_before   INTEGER,
    violations_after    INTEGER,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, trigger, iteration)
);

-- ---------------------------------------------------------------------------
-- Execution telemetry
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS run_nodes (
    node_run_id   BIGSERIAL PRIMARY KEY,
    run_id        UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_name     TEXT NOT NULL,
    attempt       INTEGER NOT NULL DEFAULT 1,
    status        TEXT NOT NULL DEFAULT 'completed'
                  CHECK (status IN ('completed', 'failed', 'fallback')),
    started_at    TIMESTAMPTZ,
    finished_at   TIMESTAMPTZ,
    duration_ms   INTEGER,
    error_type    TEXT,
    error_message TEXT,
    metadata      JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (run_id, node_name, attempt)
);

CREATE INDEX IF NOT EXISTS idx_run_nodes_run  ON run_nodes(run_id);
CREATE INDEX IF NOT EXISTS idx_run_nodes_slow ON run_nodes(run_id, duration_ms DESC);

CREATE TABLE IF NOT EXISTS run_errors (
    error_id   BIGSERIAL PRIMARY KEY,
    run_id     UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_name  TEXT NOT NULL DEFAULT 'unknown',
    severity   TEXT NOT NULL DEFAULT 'error'
               CHECK (severity IN ('warning', 'error', 'critical')),
    message    TEXT NOT NULL,
    detail     JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_run_errors_run  ON run_errors(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_run_errors_node ON run_errors(run_id, node_name);

CREATE TABLE IF NOT EXISTS llm_calls (
    llm_call_id    BIGSERIAL PRIMARY KEY,
    run_id         UUID REFERENCES runs(run_id) ON DELETE CASCADE,
    node_name      TEXT NOT NULL DEFAULT '-',
    purpose        TEXT NOT NULL DEFAULT '',
    api_style      TEXT NOT NULL DEFAULT '',
    model          TEXT NOT NULL DEFAULT '',
    prompt_chars   INTEGER NOT NULL DEFAULT 0,
    response_chars INTEGER NOT NULL DEFAULT 0,
    latency_ms     INTEGER,
    http_attempt   INTEGER,
    outer_attempt  INTEGER,
    outcome        TEXT NOT NULL DEFAULT 'success'
                   CHECK (outcome IN ('success', 'failure', 'retry_exhausted', 'parse_error')),
    error_message  TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_calls_run  ON llm_calls(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_llm_calls_node ON llm_calls(run_id, node_name);
CREATE INDEX IF NOT EXISTS idx_llm_calls_model ON llm_calls(model);

-- ---------------------------------------------------------------------------
-- Artifacts / metrics / thresholds
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id      BIGSERIAL PRIMARY KEY,
    run_id           UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    logical_name     TEXT NOT NULL,
    artifact_type    TEXT NOT NULL,
    stage_name       TEXT NOT NULL DEFAULT '',
    is_final_output  BOOLEAN NOT NULL DEFAULT FALSE,
    local_path       TEXT NOT NULL DEFAULT '',
    blob_uri         TEXT,
    checksum_sha256  TEXT,
    content_bytes    BIGINT NOT NULL DEFAULT 0,
    content_encoding TEXT NOT NULL DEFAULT 'utf8'
                     CHECK (content_encoding IN ('utf8', 'gzip', 'zstd')),
    content          TEXT,
    metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, logical_name)
);

CREATE INDEX IF NOT EXISTS idx_artifacts_run_stage ON artifacts(run_id, stage_name);
CREATE INDEX IF NOT EXISTS idx_artifacts_run_final ON artifacts(run_id, is_final_output);
CREATE INDEX IF NOT EXISTS idx_artifacts_size      ON artifacts(run_id, content_bytes DESC);

CREATE TABLE IF NOT EXISTS metrics (
    metric_id    BIGSERIAL PRIMARY KEY,
    run_id       UUID NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_name    TEXT NOT NULL DEFAULT 'pipeline',
    metric_name  TEXT NOT NULL,
    metric_value DOUBLE PRECISION,
    metric_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, node_name, metric_name)
);

CREATE INDEX IF NOT EXISTS idx_metrics_run  ON metrics(run_id);
CREATE INDEX IF NOT EXISTS idx_metrics_name ON metrics(metric_name);

CREATE TABLE IF NOT EXISTS benchmark_thresholds (
    threshold_id BIGSERIAL PRIMARY KEY,
    profile      TEXT NOT NULL DEFAULT 'default',
    metric_name  TEXT NOT NULL,
    min_value    DOUBLE PRECISION,
    max_value    DOUBLE PRECISION,
    is_active    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (profile, metric_name)
);

-- Only thresholds the pipeline can actually produce.
INSERT INTO benchmark_thresholds (profile, metric_name, min_value, max_value)
VALUES
    ('default', 'hallucination_rate',     NULL, 0.15),
    ('default', 'publication_readiness',  3.5,  NULL),
    ('default', 'evidence_citation_integrity', 3.5, NULL)
ON CONFLICT (profile, metric_name) DO NOTHING;

-- ---------------------------------------------------------------------------
-- PRISMA search candidates (per theme, not per run)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS paper_candidates (
    candidate_id BIGSERIAL PRIMARY KEY,
    theme_id     UUID NOT NULL REFERENCES themes(theme_id) ON DELETE CASCADE,
    search_id    UUID,
    title        TEXT NOT NULL DEFAULT '',
    doi          TEXT,
    venue        TEXT NOT NULL DEFAULT '',
    year         INTEGER CHECK (year BETWEEN 1900 AND 2100),
    pdf_url      TEXT,
    decision     TEXT NOT NULL DEFAULT 'pending'
                 CHECK (decision IN ('pending', 'approved', 'rejected')),
    decided_at   TIMESTAMPTZ,
    reason       TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_candidates_theme  ON paper_candidates(theme_id, decision);
CREATE INDEX IF NOT EXISTS idx_candidates_search ON paper_candidates(search_id);

-- ---------------------------------------------------------------------------
-- Convenience views
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW v_run_overview AS
SELECT
    r.run_id,
    r.theme_id,
    t.slug            AS theme_slug,
    t.title           AS theme_title,
    r.thread_id,
    r.status,
    r.started_at,
    r.finished_at,
    r.wall_clock_seconds,
    r.verification_passed,
    r.error_count,
    r.papers_processed,
    r.papers_total,
    r.repair_iterations,
    (SELECT COUNT(*) FROM sections s WHERE s.run_id = r.run_id) AS section_count,
    (SELECT COUNT(*) FROM claims c WHERE c.run_id = r.run_id)   AS claim_count
FROM runs r
JOIN themes t ON t.theme_id = r.theme_id;

CREATE OR REPLACE VIEW v_run_llm_stats AS
SELECT
    run_id,
    model,
    COUNT(*)                                              AS calls,
    SUM(prompt_chars)                                     AS prompt_chars,
    SUM(response_chars)                                   AS response_chars,
    SUM(CASE WHEN outcome = 'success' THEN 0 ELSE 1 END)  AS failures,
    ROUND(AVG(latency_ms)::numeric, 1)                    AS avg_latency_ms,
    ROUND(SUM(latency_ms)::numeric / 1000.0, 2)           AS total_seconds
FROM llm_calls
WHERE run_id IS NOT NULL
GROUP BY run_id, model;

CREATE OR REPLACE VIEW v_claim_grounding AS
SELECT
    c.run_id,
    c.claim_id,
    c.source,
    c.claim_text,
    s.heading                        AS section_heading,
    tp.canonical_paper_id,
    ce.verdict,
    ce.confidence_label,
    ce.evidence_page,
    ce.justification
FROM claims c
LEFT JOIN sections s        ON s.section_id = c.section_id
LEFT JOIN claim_evidence ce ON ce.claim_id = c.claim_id
LEFT JOIN theme_papers tp   ON tp.theme_paper_id = ce.theme_paper_id;
