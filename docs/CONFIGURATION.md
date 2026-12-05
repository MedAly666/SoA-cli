# Configuration

This file lists runtime controls that are used by current code paths.

## LLM API

- `LLM_API_STYLE`: wire format: `openai` (OpenAI-compatible), `anthropic`, or `gemini`.
- `LLM_API_BASE`: API base URL, without the endpoint suffix. Examples: `https://openrouter.ai/api/v1`, `https://integrate.api.nvidia.com/v1`, `http://localhost:11434/v1`.
- `LLM_API_KEY`: API key. Falls back to `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`/`GOOGLE_API_KEY` depending on style.
- `LLM_MODEL`: model id understood by the provider.
- `LLM_TEMPERATURE`: sampling temperature (default `0.3`). Set `none` to omit the field for models that reject it.
- `LLM_MAX_TOKENS`: maximum output tokens per call (default `8192`).
- `LLM_MAX_TOKENS_FIELD`: `max_tokens` (default), `max_completion_tokens`, or `none`.
- `LLM_DISABLE_THINKING`: send `{"thinking": {"type": "disabled"}}` on OpenAI-compatible requests (default `false`). Use it when a reasoning model answers with empty `content` and `finish_reason=length` because its hidden reasoning consumed the whole completion budget. Only enable it for providers that understand the field.
- `LLM_TIMEOUT`: per-request timeout in seconds.
- `LLM_PREFLIGHT_ATTEMPTS`: how many times the startup connectivity probe retries a timed-out request before aborting the run (default `3`). Cold provider starts usually succeed on the second attempt.
- `LLM_API_AUTH`: optional auth override: `bearer`, `x-api-key`, `api-key`, `x-goog-api-key`, `query`, or `none`.
- `LLM_API_ALLOW_NO_KEY`: allow keyless calls (local Ollama/LM Studio).
- `LLM_API_EXTRA_HEADERS`: JSON object of extra request headers.
- `LLM_API_REFERER`, `LLM_API_TITLE`: optional OpenRouter attribution headers.

Reviewer overrides (peer-review node only):
- `REVIEWER_LLM_API_STYLE`, `REVIEWER_LLM_API_BASE`, `REVIEWER_LLM_API_KEY`, `REVIEWER_LLM_MODEL`.
- `REVIEWER_LLM_TIMEOUT`, `REVIEWER_LLM_TEMPERATURE`, `REVIEWER_LLM_MAX_TOKENS`.
- Reviewer values are inherited from the main configuration only when the reviewer uses the same `LLM_API_STYLE`; switching styles requires explicit base/key/model values.

Practical notes:
- Reasoning models (e.g. OpenRouter `nvidia/nemotron-*`) can return an empty message when `LLM_MAX_TOKENS` is small; use at least `512` for those. For long-output stages (writer, figures, table generator) reasoning models are a poor fit: their thinking tokens consume the budget and the response body comes back empty with `finish_reason=length`, which trips the node fallbacks. Raising `LLM_MAX_TOKENS` rarely helps because the model keeps thinking — set `LLM_DISABLE_THINKING=true` instead when the provider honours `thinking.type=disabled`. The `llm.failed` log line reports `reasoning_chars` so you can tell this case apart from a genuinely empty answer.
- With reasoning disabled the budget is spent on content, so size `LLM_MAX_TOKENS` for the largest expected response. The reader returns one JSON document per paper (roughly half the input size: a 65 k-character paper produced a 35 k-character extraction), which needs `16384`; `8192` truncates the JSON mid-string and the paper fails after the retries.
- Measured on the OpenRouter free tier: `particle-ai/particle-1:free` returns valid JSON (~1 s) and long cited markdown (~6 s); `nvidia/nemotron-3.5-lightning:free` returns valid JSON but empty markdown bodies; `google/gemma-4-31b-it:free` and `inclusionai/ling-3.2-flash:free` were HTTP 429 (upstream rate limit) during testing.
- Free tiers (OpenRouter `:free`, Groq, Google AI Studio) have daily/rate caps. A full run over dozens of papers makes hundreds of calls, so expect throttling (`HTTP 429`); the pipeline caches per-paper results in PostgreSQL, so completed stages are not re-billed on a rerun.
- When a provider reports a daily cap, `src/llm_client.py` turns it into an actionable message (`Provider daily free-tier limit reached (50 requests/day, remaining 0). Quota resets at ...`) instead of a raw provider dump.
- `LLM_TIMEOUT` should be sized for the longest stage (writer/synthesis), not the whole pipeline.

## Logging

SurGen uses the standard-library `logging` module with a SurGen-specific setup (`src/logging_config.py`).

| Variable | Default | Purpose |
|----------|---------|---------|
| `SURGEN_LOG_LEVEL` | `INFO` | Console level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `SURGEN_LOG_DIR` | `logs` | Directory for log files |
| `SURGEN_LOG_FILE` | `logs/surgen-<thread-id>.log` | Explicit log file path |
| `SURGEN_LOG_JSON` | `false` | Also write a `.jsonl` log (one JSON object per line) |
| `SURGEN_LOG_PROMPTS` | `false` | Capture every LLM prompt/response to `logs/prompts/` |
| `SURGEN_LOG_CONSOLE` | `true` | Enable console output |

Behaviour:
- Console output is `HH:MM:SS.mmm LEVEL [node] message`; the file log additionally carries `run` and `thread` ids.
- Every record is tagged with the current node (`reader`, `writer`, …), so concurrent map stages stay attributable. Context is propagated into `ThreadPoolExecutor` workers, so parallel map stages keep their node tag.
- API keys and tokens are redacted from all log output.
- The file log always records `DEBUG` level, even when the console is at `INFO`.
- Third-party libraries that print to stdout/stderr (model download progress bars, Hugging Face Hub notices, PyTorch CUDA warnings) are captured and re-emitted as structured records via `capture_output()`, so they no longer interleave with the log. Captured stdout lands at `DEBUG` (file log only); captured stderr at `WARNING` (console and file).
- `logs/run_summary.json` contains the machine-readable result of each run: node timings, error counts by node, LLM call statistics, the effective run configuration (model, timeout, `MAX_PDF_CHARS`, worker count), corpus size, the delivery/QA report, and the verification outcome. LLM statistics are accumulated process-wide, so they survive the short-lived per-prompt clients.

### Event catalogue

Messages use a structured `event key=value ...` form so they can be grepped and parsed.

| Event | Level | Meaning |
|-------|-------|---------|
| `cli.start` / `cli.args` | INFO | Command line and effective arguments |
| `log.file` | INFO | Path of the run's log file |
| `llm.preflight_ok` / `llm.preflight_failed` | INFO / ERROR | Startup connectivity probe (30 s cap) |
| `llm.preflight_retry` | WARNING | Timed-out probe is being retried (cold provider start) |
| `llm.config` | INFO | Resolved style, model, base URL, timeout, auth mode |
| `llm.request` | DEBUG | Outgoing call summary (never the prompt body) |
| `llm.http` | DEBUG | HTTP method, endpoint, payload keys, payload size |
| `llm.response` | INFO | Successful call: elapsed seconds, response size |
| `llm.retry` | WARNING | HTTP-level retry: attempt, delay, error |
| `llm.failed` / `llm.exhausted` / `llm.error` | ERROR | Terminal transport failure |
| `llm.truncated` | WARNING | Response hit the `max_tokens` limit |
| `llm.call.json_ok` / `llm.call.markdown_ok` | INFO | Parsed output accepted |
| `llm.json_repaired` | WARNING | Model output was not valid JSON and was repaired (LaTeX escapes, fences, trailing commas) |
| `llm.call.invalid_json` / `llm.call.invalid_markdown` | WARNING | Output failed validation, will retry |
| `llm.call.failed` / `llm.call.exhausted` | ERROR | Outer (parse-level) retries exhausted |
| `node.start` / `node.complete` / `node.failed` | INFO / ERROR | Graph node lifecycle + duration |
| `router.*` | INFO / WARNING | LangGraph routing decisions (`router.repair`, `router.writer_rewrite`, …) |
| `paper.cache_hit` / `paper.processed` / `paper.failed` | INFO / ERROR | Per-paper progress |
| `paper.payload_size` / `paper.payload_oversized` | DEBUG / WARNING | Rendered PDF payload vs the `MAX_PDF_CHARS` budget |
| `pdf.parsing` / `pdf.metadata` / `pdf.sections` / `pdf.figures` / `pdf.tables` | INFO | Semantic PDF extraction breakdown |
| `pdf.truncated` / `pdf.truncation_loss` | WARNING / INFO | Text-only extraction dropped content |
| `stage.processing` / `stage.papers_processed` / `stage.no_new_papers` | INFO | Map-stage batch sizes and outcomes |
| `llm.call.large_payload` | WARNING | Prompt exceeds 60 K chars — common cause of provider timeouts |
| `theme.*` | INFO | Thematic-contract build, validation and summary |
| `cluster.*` | INFO / WARNING | Silhouette analysis, k-means, heuristic fallback |
| `vectorize.*` | INFO / ERROR | Embedding model, encoding, FAISS index build |
| `embedding.model_load` | DEBUG / WARNING | Third-party output captured while loading the embedding model |
| `graph.citation_built` | INFO | Citation-graph nodes/edges |
| `interpret.*` / `synthesis.*` / `tables.*` | INFO / WARNING | Interpretation, synthesis and table generation |
| `writer.*` | INFO / WARNING | Payload trimming, RAG injection, citations, generated size |
| `reflector.*` / `rubric.*` / `reviewer.*` | INFO / WARNING / ERROR | Quality-gate results and fallbacks |
| `verifier.*` | INFO / WARNING / ERROR | Claim grounding, violations, hallucination rate |
| `repair.*` | INFO / WARNING / ERROR | Repair iterations, reviewer feedback, invalid output |
| `figures.*` | INFO / WARNING | Mermaid figure generation and fallback |
| `db.*` | INFO / WARNING | Schema init, artifact persistence, run/artifact failures |
| `db.canonical_ids_assigned` | INFO | Citation IDs for this run: how many reused vs newly allocated |
| `db.canonical_id_lookup_failed` | WARNING | Could not read existing IDs — fell back to run-order numbering |
| `db.papers_sync_failed` | WARNING | Paper registry sync aborted (see the error field for the constraint) |
| `prisma.*` | INFO / WARNING / ERROR | PRISMA identification, screening, eligibility, inclusion |
| `clean.*` / `cleanup.*` | INFO / WARNING | `--clean` and post-run cleanup |
| `paper_search.*` / `paper_download.*` / `prisma_report.*` | INFO / ERROR | CLI sub-command lifecycle |
| `run.result` / `run.errors` | INFO / ERROR | Final run outcome |
| `summary.written` | INFO | Path of `output/run_summary.json` |

Two retry layers exist and are named distinctly:
- `http_attempt` / `http_max_attempts` — transport retries inside `LLMClient.call()` (3 attempts, 2/4/8 s backoff).
- `outer_attempt` / `outer_max_attempts` — parse-level retries in `call_llm()` (up to 5 for synthesis/extractor/critic).

Useful commands:

```bash
# Follow the live log
tail -f logs/surgen-default.log

# Only warnings and errors, with context
grep -E "WARN|ERROR" logs/surgen-default.log

# Every LLM failure with the model and reason
grep "llm.failed\|llm.exhausted\|llm.call.failed" logs/surgen-default.log

# Which node was slowest
jq -r 'select(.message | startswith("node.complete")) | "\(.node)\t\(.message)"' logs/surgen-default.jsonl

# Machine-readable event stream
jq -r 'select(.level=="ERROR") | "\(.node)\t\(.message)"' logs/surgen-default.jsonl

# Every structured event of a given family
grep -E "^.*(paper|stage)\.[a-z_]+ " logs/surgen-default.log

# Which papers were served from the PostgreSQL cache
grep "paper.cache_hit" logs/surgen-default.log

# Detect oversized prompts (the usual cause of provider timeouts)
grep "llm.call.large_payload\|paper.payload_oversized" logs/surgen-default.log
```

## Core Pipeline

- `MAX_WORKERS`: parallelism for reader/extractor/critic map stages.
- `CLUSTER_COUNT`: set by `--clusters`; can be `auto` or integer.

## DB / Persistence

- `SURGEN_DB_DSN`: required. Pipeline exits early if this is missing or unreachable.
- `SURGEN_DB_AUTO_INIT`: when `true`, initializes DB schema from `db/schema.sql`.

DB-first runtime behavior:
- All intermediate stage outputs are persisted in PostgreSQL `artifacts` rows.
- Metrics and verification/timing signals are persisted in PostgreSQL `metrics` rows.
- The only runtime file output is final survey markdown (`output/survey.md`); diagnostics (`run_summary.json`, debug dumps) go to `logs/`.

## Theme Behavior

- `SOA_TOPIC`: optional topic context.
- `SURGEN_REQUIRE_thematic_contract=true`: require `thematic_contract.json`, otherwise fallback tries `theme_input.json` build.

## PDF Extraction

- `USE_SEMANTIC_PDF` (default true): use semantic parser when available.
- `INCLUDE_FIGURES_IN_TEXT`
- `INCLUDE_TABLES_IN_TEXT`
- `EXTRACT_PDF_IMAGES`
- `MAX_PDF_CHARS`

## Citation Keys

- Writer and repair always emit canonical Pandoc keys (`[@P001]`).
- `CITATION_STYLE` is deprecated and ignored for in-text citations; the
  verifier and repair loop require canonical keys.

## Paper Fetcher (PRISMA flags)

- `PAPER_SOURCES` (default `semantic_scholar,openalex,arxiv`)
- `PAPER_MAX_RESULTS`
- `PAPER_MIN_YEAR`
- `PAPER_MIN_CITATIONS`
- `PAPER_REQUIRE_WHITELIST`
- `SURGEN_MIN_PAPERS` (default 12): log `corpus.too_small` below this count.

## Bibliographic Enrichment

- `SURGEN_ENRICH_METADATA` (default true): backfill missing year/DOI/authors
  from Crossref, arXiv and Semantic Scholar. Set `false` for offline runs.
- `SURGEN_METADATA_TIMEOUT` (default 6 seconds per request).
