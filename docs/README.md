# SurGen Docs

This documentation reflects the current codebase behavior.

## What This System Does

SurGen generates a survey from PDFs using a LangGraph pipeline.

Current runtime mode is DB-first:
- State flows in-memory through LangGraph.
- PostgreSQL persistence is required and enabled via `SURGEN_DB_DSN`.
- Core pipeline execution does not require JSON artifact handoff between stages.
- Primary output is markdown: `output/survey.md` (the only file the pipeline writes).

## Read First

- `docs/USAGE.md`: fastest way to run successfully.
- `docs/QUICKREF.md`: copy-paste commands.
- `docs/CONFIGURATION.md`: environment variables that actually affect runtime.

## Internals

- `docs/LANGGRAPH_GUIDE.md`: node order, routing, and loop behavior.
- `docs/SCHEMAS.md`: LangGraph state schema and PostgreSQL schema.
- `docs/QUALITY_AND_GROUNDING_PIPELINE.md`: writer, reflector, rubric, verifier, repair.
- `docs/IMPLEMENTATION_SUMMARY.md`: what is implemented vs legacy.
- `docs/DATABASE_INTEGRATION.md`: table usage, cache behavior, and verification queries.
- `docs/PAPER_FETCHER_GUIDE.md`: PRISMA search/download workflow.
