# AGENTS.md

SurGen generates a survey from a folder of PDFs. `surgen.py` is the only entrypoint; it compiles a LangGraph in `src/graph/builder.py` whose nodes live in `src/graph/nodes.py` (the pipeline monolith). Current runtime is DB-first and markdown-only.

Canonical docs: `README.md`, `docs/QUICKREF.md`, `docs/LANGGRAPH_GUIDE.md`, `docs/IMPLEMENTATION_SUMMARY.md`. Treat the other `docs/*.md` pages as historical.

## Setup and run

- `./setup.sh` creates `.venv` (with `--system-site-packages`, so an already-installed torch is reused) and installs `requirements.txt`; activate with `source activate.sh`. If PyPI is slow, use a mirror: `pip install -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt`.
- Copy `.env.example` to `.env`; set `SURGEN_DB_DSN` and the LLM API settings (`LLM_API_STYLE`, `LLM_API_BASE`, `LLM_API_KEY`, `LLM_MODEL`). LLM calls are HTTP requests from `src/llm_client.py`; there are no CLI subprocesses. Without `SURGEN_DB_DSN`, `run_pipeline` raises immediately.
- Run everything from the repo root. Prompts, `db/schema.sql`, and output paths are CWD-relative; running from another directory fails.
- `python surgen.py [--papers DIR] [--max-repair N] [--thread-id ID] [--resume] [--clean] [--clusters N|auto]`
- `--format` accepts only `markdown`.
- If `papers/` has no PDFs, the run starts PRISMA search and exits. Workflow: `--search-papers` → edit `paper_candidates.json` (`approved`/`rejected`) → `--download-papers` → run.
- Python 3.10+ is required by the syntax (`X | None`); the README's 3.8 claim is stale.

## Verify changes

- There is a standalone regression suite in `tests/` (no pytest dependency). Run everything with `python tests/run_all.py`; each file is also runnable on its own (`python tests/test_json_repair.py`). The suite covers logging, thread-context propagation, the LLM client (including 429 quota hints and stats that survive garbage collection), the run summary, LaTeX-aware JSON repair, third-party output capture, and per-theme canonical citation IDs. The database tests (`test_canonical_ids.py`, `test_schema_live.py`, `test_run_telemetry.py`) need `SURGEN_DB_DSN` and skip themselves without one; each creates and drops its own theme, so they run against the live database safely.
- There is no linter, typechecker, or CI. Closest checks:
  - `python scripts/check_environment.py` (preflight: Python, deps, LLM API, PostgreSQL, prompts, live modules)
  - `python -m scripts.init_database` for DB schema
  - `python scripts/verify_database.py` (table usage, v2 schema invariants, views, live write/read test)
  - `python -m py_compile ./surgen.py ./src/graph/nodes.py` (fast syntax check)
- `scripts/check_environment.py` validates Python 3.10+, dependencies, LLM API config, `SURGEN_DB_DSN` connectivity and schema version, directories, the 17 live prompts, the live modules, and `papers/`. The vector stack (`faiss`, `sentence-transformers`) is optional: `src/vectorize.py` and `src/similarity_cluster.py` import them lazily and `src/__init__.py` exposes its public helpers lazily, so a missing vector stack no longer breaks pipeline startup (nodes fall back to heuristics). An empty `papers/` is a warning, not a failure, because `--search-papers` is a valid start.
- `scripts/run_benchmark.py --skip-run` scores the current markdown deliverable. It reads `output/survey.md`, `logs/run_summary.json` and PostgreSQL (theme papers, citation map, verifier result, rubric scores, LLM totals); deterministic metrics run by default, and `--llm-metrics` opts into the paid tri-judge/coherence/SAM panels. Reports go to `logs/benchmark/`. It no longer expects `*.tex` or `artifacts/extracted/*.json`.
- `scripts/export_latex.py` converts `output/survey.md` to `output/survey.tex` and builds `refs.bib` from the theme's papers in PostgreSQL (`--theme` selects a theme; the default is the most recent run). Tables are measured before layout: narrow tables stay in portrait, wide/tall tables get proportional wrapping columns, and still-too-wide tables move to a rotated landscape page. Without `mmdc`, Mermaid diagrams are omitted except SurGen taxonomy trees, which are rendered as native LaTeX `forest` figures.
- `scripts/cleanup_outputs.py` moves stray root stage files to `logs/temp/` and removes obsolete output layouts (`SURVEY.md`, `survey.tex`, `output/soa`, `artifacts/soa`, ...). Use `--dry-run` first.
- Script naming is flat and `verb_noun.py`: `check_environment`, `init_database`, `reset_database`, `verify_database`, `run_benchmark`, `export_latex`, `cleanup_outputs`.

## Pipeline facts

- 18 nodes; exact order and routing are in `docs/LANGGRAPH_GUIDE.md`. Loops: `reflector → writer` (max 2 rewrites) and `verifier → repair` (max `--max-repair`).
- Outputs: `output/survey.md` is the single final deliverable (rewritten by `figures_generator`). Diagnostics live under `logs/` (`run_summary.json`, `debug/`), and there are no per-run archive copies. Stage payloads for the main graph go to PostgreSQL `artifacts`/`metrics`; local `artifacts/` is mostly legacy (PRISMA writes there).
- Taxonomy trees: the writer may emit an indented box-drawing tree inside a fence. `_write_survey_markdown` passes every final draft through `src/diagram_utils.convert_ascii_trees_to_mermaid`, so `output/survey.md` stores a Mermaid `graph TD` with a `%% surgen-ascii-tree` marker. The LaTeX exporter renders that marker as a native `forest` figure when `mmdc` is unavailable.
- Citation IDs are canonical `P001`, `P002`, ... assigned by `_prepare_citation_map`; writer/verifier/repair only accept those IDs. Do not cite source PDF filenames.
- Schema v2 is **theme-scoped**. A theme owns a corpus; `theme_papers` is the M:N join that carries the citation label. `PostgresStore.allocate_canonical_ids(source_ids, theme_id)` numbers papers **inside one theme**, so every theme starts at `P001` and a paper shared by two themes keeps one label per theme. `papers` no longer has `canonical_paper_id`; `citations` / `claim_evidence` FK to `theme_papers.theme_paper_id`, so renumbering one theme cannot re-point another theme's rows. A theme re-run with new papers keeps existing labels and appends new ones (`P005, P006, ...`).
- `papers` holds identity only (source id, DOI, title, hash lives in `paper_files`). `paper_embeddings` and `paper_processing_cache` stay global so a paper shared by two themes is read/extracted/embedded once.
- `paper_aliases` is UNIQUE on `(paper_pk, alias)`, not on `alias`: two works may legitimately share an abbreviation. Ambiguity is recorded in `is_ambiguous` instead of one paper silently stealing another's alias.
- `scripts/reset_database.py --yes` drops every SurGen table and reapplies `db/schema.sql` (destructive; take a `pg_dump` first). `runs.status`/`finished_at` are now written by `_persist_run_telemetry()` in `surgen.py`; before v2 `finalize_run` was only called by a script, so every run stayed `running`.
- `reader`, `extractor`, and `critic` results are cached in PostgreSQL `paper_processing_cache` keyed by PDF SHA256 + stage. Reruns with unchanged PDFs skip LLM work.
- `--clean` only deletes local `artifacts/`; it does not clear DB caches, `.checkpoints/`, or `output/`. To force reprocessing, invalidate/delete the cache rows for that paper.
- `--resume` loads `.checkpoints/<thread-id>.json` but re-executes the graph from `theme_builder`; reuse the same `--thread-id`. DB caches make this cheap.
- `.checkpoints/` is untracked and not gitignored; don't commit checkpoint JSON.

## Failure behavior

- LLM failures return `__LLM_FAILURE__: ...` strings instead of raising. Many nodes fall back to deterministic writer/cluster/synthesis/figures content, so the process can exit 0 with degraded output. Check the run-summary `errors` and logs for `fallback`, `WRITER_FALLBACK_TRIGGERED`, and `__LLM_FAILURE__` before trusting a survey.
- `PostgresStore.init_schema` swallows connection/schema errors and disables persistence with only a warning; startup may still print `[DB] PostgreSQL connected`. If DB rows are missing, check `SURGEN_DB_DSN`, `pgvector`/`pgcrypto`, and `store.enabled`.
- `db/schema.sql` is applied automatically each run. It needs `vector` and `pgcrypto`; `PostgresStore` falls back to `DOUBLE PRECISION[]` embeddings when pgvector is unavailable.

## Config and data

- `prompts/` contains only the 17 prompts the live pipeline loads: `theme_description_to_json`, `theme_builder`, `query_generator`, `paper_screening`, `reader`, `extractor`, `critic`, `cluster`, `table_generator`, `reviewer`, `synthesis`, `writer`, `repair`, `verifier`, `reflector`, `rubric_evaluator`, `figures_generator`. Editing a prompt changes output immediately (prompts are read at call time). The unused legacy prompts (`citation_*`, `ckm_manager`, `domain_scoping`, `editor`, `outline_*`, `refinement`, `retrieval`, `reviewer_pool`, `section_writer`, `summarization`, `topic_expansion`, `reflector_L*`) were deleted. In-text citations are canonical Pandoc keys (`[@P001]`) regardless of `CITATION_STYLE`, which is deprecated.
- `theme_input.json` and `thematic_contract.json` are gitignored user state. `theme_builder_node` reuses an existing contract, otherwise builds from `theme_input.json`. `SURGEN_REQUIRE_thematic_contract=true` makes a missing contract fatal (note the lowercase variable name).
- `config/venues.json` is the PRISMA venue whitelist; `PAPER_REQUIRE_WHITELIST=true` by default.
- LLM transport: `src/llm_client.py` supports three wire formats (`openai`, `anthropic`, `gemini`) and returns `__LLM_FAILURE__: ...` strings instead of raising. Retries are 3 attempts with 2/4/8s backoff; `call_llm` may retry the whole call again. Reasoning models that return empty `content` with `finish_reason=length` (the whole budget went to hidden reasoning) need `LLM_DISABLE_THINKING=true`; raising `LLM_MAX_TOKENS` alone does not fix them. The `llm.failed` log line carries `reasoning_chars` so this case is distinguishable from an empty answer.
- Logging: `src/logging_config.py` wraps the stdlib `logging` module. `setup_logging()` installs a console handler (`HH:MM:SS.mmm LEVEL [node] message`), a DEBUG-level file handler (`logs/surgen-<thread-id>.log`), an optional JSONL handler and optional prompt capture (`logs/prompts/`). Records carry run/thread/node context and are redacted. Use `get_logger(...)` + `kv("event", key=value)` instead of `print()` in pipeline code. `src/graph/nodes.py` binds the node name to the context through the `@record_timing` decorator.
- Threading: `contextvars` do not reach `ThreadPoolExecutor` workers, so the reader/extractor/critic map stages must submit via `with_log_context(fn)` (`src/logging_config.py`) or worker records lose the node tag. `with_log_context` snapshots the context eagerly in the parent thread — snapshotting inside the worker captures the worker's empty context.
- Retry naming: transport retries are `http_attempt`/`http_max_attempts` (in `src/llm_client.py`); parse-level retries around a prompt are `outer_attempt`/`outer_max_attempts` (in `src/graph/nodes.py::call_llm`). Keep them distinct in logs.
- Startup preflight: `surgen.py` calls `LLMClient.preflight()` before the graph runs. It probes the provider with a minimal request (30 s cap) so a dead endpoint, wrong model id or exhausted quota fails fast instead of after hours of retries. Timed-out probes are retried (`LLM_PREFLIGHT_ATTEMPTS`, default 3) because cold provider starts often need a second attempt; 4xx/auth errors are not retried.
- Payload size: `MAX_PDF_CHARS` budgets the *section text* only — rendered figure/table content is appended afterwards and can push the payload well past the budget. `paper.payload_oversized` and `llm.call.large_payload` warn about this; oversized prompts are the usual cause of provider timeouts.
- Run result: `logs/run_summary.json` holds node timings, error counts by node, LLM call statistics, the effective run configuration and the verification outcome. LLM statistics live in a process-wide accumulator inside `src/llm_client.py` (not on the clients themselves) because the pipeline creates a short-lived `LLMClient` per prompt — per-client stats would be lost to garbage collection.
- Model output parsing: never use a bare `json.loads` on LLM output. Use `_parse_llm_json` (reviewer/verifier) or go through `call_llm`, which applies `_coerce_json_text`. It handles fenced wrappers, trailing commas, Python literals and **LaTeX inside JSON strings** (`\min`, `\frac`) — strict JSON rejects `\min` and silently corrupts `\frac` into a form feed.
- Third-party output: wrap noisy library calls in `capture_output()` (`src/logging_config.py`) so their stdout/stderr becomes structured records instead of interleaved console noise. `quiet_third_party_noise()` disables Hugging Face progress bars/telemetry and shortens hub timeouts; it must run before `transformers` is imported.
- Documented but unused env vars: `MAX_RETRIES`, `PAPERS_DIR`, `ARTIFACTS_DIR`, `DEBUG`. Use the CLI flags instead.
- `.env`, theme input/contract files, and `papers/*.pdf` are user-specific; don't overwrite them when testing. `paper_candidates.json` and `THEMATIC_CONTRACT.json` are generated but not gitignored; `.checkpoints/`, `logs/`, and `output/` are gitignored.

## Legacy code — don't wire it up by mistake

- The live graph is `src/graph/builder.py` + `src/graph/nodes.py`. The old `src/agents/` package, `src/graph/workflow.py`, and the unused `src/reflector.py` hierarchy were removed. `reflector_node` in `nodes.py` uses `prompts/reflector.system.txt`.
- `src/exporter.py`, `src/repair_loop.py`, and `src/hallucination_detector.py` are legacy helpers not used by the main graph.
- `src/rubric_evaluator.py` is imported by `src/graph/nodes.py` but the live rubric node is `rubric_evaluator_node` inside `nodes.py`; `run_rubric_evaluator` is a parallel implementation kept for compatibility.
