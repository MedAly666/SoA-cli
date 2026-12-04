# Database Integration - Complete Setup Guide

## Overview

All database tables are now fully integrated into the SurGen pipeline. This guide shows how to set up, verify, and use the complete database system.

## Quick Setup

### 1. Install Dependencies

```bash
# Install psycopg (PostgreSQL adapter)
pip install "psycopg[binary]"

# Optional: Install pgvector for embeddings
# On Ubuntu/Debian:
sudo apt-get install postgresql-17-pgvector

# On macOS:
brew install pgvector
```

### 2. Configure Database

```bash
# .env file should have:
SURGEN_DB_DSN=postgresql:///surgen?host=/var/run/postgresql
```

### 3. Initialize Schema

```bash
# Apply schema
psql "$SURGEN_DB_DSN" -f db/schema.sql

# Verify tables created
psql "$SURGEN_DB_DSN" -c "\dt"
```

### 4. Verify Integration

```bash
python scripts/verify_database.py
```

## Complete Table Usage

### ✅ runs
**Purpose**: Track each pipeline execution  
**Populated by**: `ensure_run()` at pipeline start  
**Used by**: All nodes to link artifacts/metrics to runs  
**Columns**:
- `run_id` (UUID) - Unique run identifier
- `status` - 'running' | 'completed' | 'failed'
- `topic` - Research theme
- `config` - Pipeline configuration (JSONB)
- `started_at`, `finished_at` - Timestamps

### ✅ papers
**Purpose**: Store paper identity (global, shared across themes)  
**Populated by**: `register_theme_papers()` after extraction  
**Used by**: All stages for paper lookups  
**Columns**:
- `paper_pk` (BIGSERIAL) - Internal primary key
- `source_paper_id` - Original paper ID (PDF filename), globally UNIQUE
- `doi`, `title`, `year`, `venue`, `authors` - Metadata
- `metadata` (JSONB) - Full extracted data
- `first_seen_run_id` - Run that first registered the paper

There is **no** citation label on this table in schema v2.

### ✅ themes
**Purpose**: One corpus + one thematic contract  
**Populated by**: `ensure_theme()` (derived from `thematic_contract.json`)  
**Columns**: `theme_id`, `slug` (UNIQUE), `title`, `description`,
`theme_input` (JSONB), `thematic_contract` (JSONB), `contract_version`,
`is_active`.

### ✅ theme_papers
**Purpose**: Corpus membership **and** the per-theme citation label  
**Populated by**: `register_theme_papers()`  
**Columns**: `theme_paper_id`, `theme_id`, `paper_pk`,
`canonical_paper_id` (`P001`...), `role`, `added_by_run_id`, `is_active`.  
`UNIQUE (theme_id, canonical_paper_id)` and `UNIQUE (theme_id, paper_pk)`.

**Canonical ID stability.** Labels are allocated **per theme, not globally**:
`allocate_canonical_ids(source_ids, theme_id)` reuses a paper's existing label
inside that theme and assigns the next free `P###` to new papers. A paper
already in the theme keeps its label across re-runs; a different theme starts
again at `P001`. `citations.theme_paper_id` and `claim_evidence.theme_paper_id`
point here, so labels are never re-pointed by another theme's run. The
`db.canonical_ids_assigned` log event reports the theme plus reused/allocated
counts.

### ✅ paper_aliases
**Purpose**: Map multiple text forms to the same paper  
**Populated by**: `register_theme_papers()`  
**Used by**: Citation resolution (`PostgresStore._theme_paper_id`)  
**Columns**:
- `paper_pk` - Links to papers table
- `alias` - Alternative paper ID
- `source` - Where alias came from
- `priority` - Lower wins during resolution
- `is_ambiguous` - Set when the same alias maps to more than one paper

`UNIQUE (paper_pk, alias)` — deliberately not global, so two works may share an
abbreviation without overwriting each other.

### ✅ paper_files
**Purpose**: One row per (paper, PDF SHA256)  
**Columns**: `paper_file_id`, `paper_pk`, `pdf_hash`, `pdf_path`,
`size_bytes`, `page_count`, `is_current`.  
`paper_processing_cache.paper_file_id` references this, so the hash is stored
once instead of once per stage.

### ✅ paper_embeddings
**Purpose**: Store vector embeddings for similarity search  
**Populated by**: `vectorize_node` → `save_paper_embeddings()`  
**Used by**: Clustering, similarity search  
**Columns**:
- `paper_pk` - Links to papers table
- `model_name` - Embedding model used
- `embedding` (VECTOR(384)) - Embedding vector
**Requires**: pgvector extension

### ✅ citations
**Purpose**: Track all citations in generated survey  
**Populated by**: `writer_node` → `save_citations()`  
**Used by**: Citation analysis, verification  
**Columns**:
- `run_id` - Links to runs table
- `section_id` - Section that contains the citation
- `theme_paper_id` - Which paper is cited (the theme-scoped label)
- `sentence_index` - Position in section
- `char_offset` - Offset of the marker inside the section text
- `raw_citation_text` - Original citation marker
- `is_valid`, `invalid_reason` - Validation status

`UNIQUE (run_id, section_id, char_offset, theme_paper_id)` makes
`save_citations()` idempotent: re-saving the same survey does not duplicate rows.

### ✅ sections
**Purpose**: Store survey structure  
**Populated by**: `writer_node` → `save_survey_sections()`  
**Used by**: Section analysis, claims linking  
**Columns**:
- `run_id` - Links to runs table
- `parent_section_id` - Parent heading (subsections)
- `heading` - Section title
- `level` - Heading level (1-6)
- `section_order` - Position in survey (`UNIQUE (run_id, section_order)`)
- `content_md` - Section markdown content
- `char_count` - Cached length

### ✅ claims
**Purpose**: Store individual claims from survey  
**Populated by**: `writer_node` → `save_claims_with_evidence()`  
**Used by**: Claim verification, evidence tracking  
**Columns**:
- `run_id` - Links to runs table
- `section_id` - Which section contains claim
- `sentence_index`, `char_offset` - Position inside the section
- `claim_text` - The claim statement
- `has_citation` - Whether claim is cited
- `source` - Who produced the row (`splitter`, `verifier`, `writer`)

### ✅ claim_evidence
**Purpose**: Link claims to supporting papers with the verifier's verdict  
**Populated by**: `verifier_node` → `record_verification()`  
**Used by**: Evidence analysis, grounding reports  
**Columns**:
- `claim_id` - Links to claims table
- `theme_paper_id` - Supporting paper
- `verdict` - `supported`, `partially_supported`, `unsupported`, `unverified`
- `confidence_label` - `high`, `medium`, `low`
- `confidence_score` - Optional numeric score
- `evidence_quote`, `evidence_page`, `evidence_section` - Where the evidence is
- `justification` - Why the verifier chose the verdict
- `verifier_model` - Model that produced the verdict

Earlier versions stored a hardcoded `confidence = 1.0` here, so every row looked
perfect. The verdict columns are the actual signal.

### ✅ artifacts
**Purpose**: Store all intermediate outputs  
**Populated by**: `_persist_db_artifact()` in all nodes  
**Used by**: Resume, debugging, analysis  
**Columns**:
- `run_id` - Links to runs table
- `logical_name` - Artifact identifier
- `artifact_type` - Type of artifact
- `stage_name` - Which node produced it
- `content` - Artifact data (TEXT/JSONB)
- `metadata` (JSONB) - Additional info

### ✅ metrics
**Purpose**: Store quality metrics  
**Populated by**: `record_metric()` in verifier, evaluator nodes  
**Used by**: Quality assessment, benchmarking  
**Columns**:
- `run_id` - Links to runs table
- `metric_name` - Metric identifier
- `metric_value` - Numeric value
- `metric_json` (JSONB) - Detailed breakdown

### ✅ benchmark_thresholds
**Purpose**: Define quality thresholds  
**Populated by**: Schema initialization (default values)  
**Used by**: `get_benchmark_thresholds()` for quality gates  
**Columns**:
- `profile` - Threshold profile name
- `metric_name` - Which metric
- `min_value`, `max_value` - Acceptable range

### ✅ paper_processing_cache
**Purpose**: Cache reader/extractor/critic outputs  
**Populated by**: `save_cached_output()` in reader/extractor/critic nodes  
**Used by**: `get_cached_output()` to skip reprocessing  
**Columns**:
- `paper_pk` - Links to papers table
- `pdf_hash` - SHA256 of PDF file
- `stage` - 'reader' | 'extractor' | 'critic'
- `output_json` (JSONB) - Cached output
- `processing_metadata` (JSONB) - Extraction details

## Pipeline Integration Points

### Theme Builder Node
```python
run_id = store.ensure_run(topic=contract["global_theme"])
```

### Reader Node
```python
# Check cache
cached = store.get_cached_output(paper_pk, pdf_hash, "reader")
if cached:
    return cached

# Process and save
result = process_paper(pdf_path)
store.save_cached_output(paper_pk, pdf_hash, "reader", result)
```

### Extractor Node
```python
# Check cache
cached = store.get_cached_output(paper_pk, content_hash, "extractor")
if cached:
    return cached

# Extract and save
result = extract_facts(paper_data)
store.save_cached_output(paper_pk, content_hash, "extractor", result)
```

### Critic Node
```python
# Check cache
cached = store.get_cached_output(paper_pk, content_hash, "critic")
if cached:
    return cached

# Critique and save
result = critique_paper(paper_data)
store.save_cached_output(paper_pk, content_hash, "critic", result)
```

### Vectorize Node
```python
# Save embeddings
for paper_id, embedding in zip(paper_ids, embeddings):
    store.save_paper_embeddings(paper_id, embedding.tolist())
```

### Writer Node
```python
# Save survey structure
store.save_survey_sections(run_id, markdown_text)
store.save_citations(run_id, markdown_text)
store.save_claims_with_evidence(run_id, markdown_text, extracted_facts)
```

### Final Output Node
```python
store.finalize_run(run_id, status="completed")
```

## Verification Queries

### Check run status
```sql
SELECT run_id, status, topic, started_at, finished_at
FROM runs
ORDER BY started_at DESC
LIMIT 5;
```

### Check cached papers
```sql
SELECT p.source_paper_id, c.stage, c.created_at
FROM paper_processing_cache c
JOIN papers p ON c.paper_pk = p.paper_pk
ORDER BY c.created_at DESC;
```

### Check survey structure
```sql
SELECT s.heading, s.level, COUNT(c.claim_id) as claim_count
FROM sections s
LEFT JOIN claims c ON s.section_id = c.section_id
WHERE s.run_id = 'YOUR_RUN_ID'::uuid
GROUP BY s.section_id, s.heading, s.level
ORDER BY s.section_order;
```

### Check citation coverage
```sql
SELECT
    COUNT(DISTINCT tp.canonical_paper_id) as cited_papers,
    COUNT(*) as total_citations
FROM citations c
JOIN theme_papers tp ON tp.theme_paper_id = c.theme_paper_id
WHERE c.run_id = 'YOUR_RUN_ID'::uuid;
```

### Check embeddings
```sql
SELECT p.source_paper_id, e.model_name, e.created_at
FROM paper_embeddings e
JOIN papers p ON e.paper_pk = p.paper_pk
ORDER BY e.created_at DESC
LIMIT 10;
```

## Troubleshooting

### psycopg not installed
```bash
pip install "psycopg[binary]"
```

### pgvector not available
```bash
# Ubuntu/Debian
sudo apt-get install postgresql-17-pgvector

# Then reconnect to database
psql "$SURGEN_DB_DSN" -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

### Tables not created
```bash
psql "$SURGEN_DB_DSN" -f db/schema.sql
```

### Cache not working
```sql
-- Check cache table exists
SELECT COUNT(*) FROM paper_processing_cache;

-- Clear cache if needed
TRUNCATE paper_processing_cache;
```

## Performance Monitoring

### Cache hit rate
```sql
SELECT 
    stage,
    COUNT(*) as cache_entries,
    COUNT(DISTINCT paper_pk) as unique_papers,
    AVG(EXTRACT(EPOCH FROM (updated_at - created_at))) as avg_age_seconds
FROM paper_processing_cache
GROUP BY stage;
```

### Processing time by stage
```sql
SELECT 
    stage_name,
    COUNT(*) as artifact_count,
    AVG(LENGTH(content)) as avg_size_bytes
FROM artifacts
WHERE run_id = 'YOUR_RUN_ID'::uuid
GROUP BY stage_name
ORDER BY stage_name;
```

### Citation density
```sql
SELECT
    s.heading,
    COUNT(DISTINCT c.theme_paper_id) as unique_citations,
    COUNT(c.citation_id) as total_citations
FROM sections s
LEFT JOIN citations c ON c.section_id = s.section_id
WHERE s.run_id = 'YOUR_RUN_ID'::uuid
GROUP BY s.heading, s.section_order
ORDER BY s.section_order;
```

## Next Steps

1. Install psycopg: `pip install "psycopg[binary]"`
2. Run verification: `python scripts/verify_database.py`
3. Run pipeline: `python surgen.py`
4. Check results: Query database tables

All tables are now fully integrated and will be populated during pipeline execution!
