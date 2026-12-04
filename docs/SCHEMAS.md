# Schemas

## LangGraph State

Defined in `src/graph/state.py` (`SOAState`).

### Key Inputs

- `thematic_contract`
- `paper_paths`
- `max_repair_iterations`

### Aggregating Maps

- `reader_outputs`
- `extracted_facts`
- `critic_assessments`
- `errors` (append behavior)

### Core Single-Value Fields

- `raw_clusters`, `clusters`, `synthesis`, `soa_draft`
- `citation_map`, `db_run_id`, `citation_graph`
- `verification_results`, `verification_passed`, `hallucination_report`
- `repair_iteration`
- timing fields: `pipeline_start_time`, `stage_durations`, `total_wall_clock_seconds`

## PostgreSQL Schema

Defined in `db/schema.sql`.

Main tables:
- themes: `themes`, `theme_papers`, `paper_candidates`
- runs: `runs`, `run_nodes`, `run_errors`, `llm_calls`
- corpus: `papers`, `paper_aliases`, `paper_files`, `paper_embeddings`
- output: `sections`, `citations`, `claims`, `claim_evidence`
- quality: `verification_runs`, `rubric_scores`, `repair_iterations`
- storage: `artifacts`, `metrics`, `paper_processing_cache`
- `benchmark_thresholds`, `schema_migrations`

Views: `v_run_overview`, `v_run_llm_stats`, `v_claim_grounding`.

Notes:
- Citation labels (`P001`, `P002`, ...) live on `theme_papers`, not on `papers`, so each theme numbers its own corpus from `P001`.
- `vector` extension (`pgvector`) is used when available; runtime falls back to `DOUBLE PRECISION[]` if the extension is missing.
- Persistence is required at runtime and controlled by `SURGEN_DB_DSN`.
- `python scripts/reset_database.py --yes` rebuilds everything from `db/schema.sql` (destructive).
