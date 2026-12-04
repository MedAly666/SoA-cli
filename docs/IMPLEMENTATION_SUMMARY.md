# Implementation Summary

## What Is Implemented

- DB-first LangGraph pipeline with markdown final output.
- HTTP LLM transport with OpenAI-compatible, Anthropic, and Gemini wire formats (`src/llm_client.py`).
- Parallel reader/extractor/critic stages.
- Citation map generation and canonical citation-key handling.
- Required PostgreSQL persistence for runs/artifacts/metrics.
- Verification + repair loop with configurable max iterations.
- `table_generator` node: generates publication-quality comparison tables after synthesis.
- `reviewer` node: simulates academic peer review after rubric scoring; feedback injected into repair loop.
- `figures_generator` node: generates Mermaid diagrams (taxonomy, evolution, pipeline flow) and embeds them into the final markdown draft.
- Equation extraction in `extractor` via `key_equations` field; writer integrates them as display equations.

## What Is Intentionally Skipped In Current Runtime

- LaTeX patching flow (TikZ figures); replaced by Mermaid diagram generation.
- Multi-format export in CLI (`--format` is markdown-only).

## What Exists But Is Not Primary Runtime Path

- Legacy artifact utilities and JSON-oriented helper functions.
- Paper fetcher helpers in `surgen.py` and `src/paper_fetcher.py`; exposed via `--search-papers`, `--download-papers`, and `--prisma-report`.
- Vector DB legacy modules retained for compatibility but clustering in current node path is in-memory fallback.
