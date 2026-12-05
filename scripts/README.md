# scripts/

Flat, `verb_noun.py` naming. Run everything from the repository root.

| Script | Purpose | Destructive |
| --- | --- | --- |
| `check_environment.py` | Preflight: Python, dependencies, LLM API, PostgreSQL/schema, directories, 17 prompts, live modules, paper corpus. | No |
| `init_database.py` | Create missing schema objects from `db/schema.sql` (idempotent). | No |
| `verify_database.py` | Verify table usage, v2 theme-scoped invariants, views, cache stats, and a live write/read/cleanup cycle. | No (creates and drops its own test rows) |
| `reset_database.py` | Drop every SurGen table/view and reapply `db/schema.sql`. Requires `--yes`. | **Yes** |
| `export_latex.py` | Convert `output/survey.md` to `output/survey.tex` and build `refs.bib` from the theme's papers in PostgreSQL. Wide tables are wrapped or rotated onto landscape pages; taxonomy trees render as Mermaid (or a LaTeX forest tree without `mmdc`). Optional `--compile-pdf`. | No |
| `run_benchmark.py` | Score `output/survey.md` against the surveyed systems using `logs/run_summary.json` + PostgreSQL. `--skip-run` scores an existing run; `--llm-metrics` opts into paid judge panels. Writes `logs/benchmark/`. | No |
| `cleanup_outputs.py` | Move stray root stage files to `logs/temp/` and remove obsolete output layouts. Use `--dry-run` first. | **Yes** (with confirmation or `--yes`) |
| `screen_papers.py` | Deterministic first pass over `paper_candidates.json`: year floor, required/excluded terms, capacity cap. Marks `approved`/`rejected` with `screening_reason`; `--dry-run` reports without writing. | No |

Typical sequence:

```bash
python scripts/check_environment.py
python scripts/init_database.py
python surgen.py
python scripts/export_latex.py                 # optional PDF pipeline
python scripts/run_benchmark.py --skip-run     # optional scoring
```

`reset_database.py` is only for a deliberate fresh start; take a `pg_dump` first.
