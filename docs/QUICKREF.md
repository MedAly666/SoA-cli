# Quick Reference

## Run Pipeline

```bash
python surgen.py --papers papers --max-repair 3 --format markdown
```

## Clean Legacy Artifacts

```bash
python surgen.py --clean
```

## Fail Closed on Failed Verification

```bash
python surgen.py --strict   # keep output/survey.md, write survey.unverified.md, exit 2
```

## Warn on a Thin Corpus

```bash
python surgen.py --min-papers 12   # logs corpus.too_small below this count
```

## Screen Candidates Deterministically

```bash
python scripts/screen_papers.py --min-year 2022 --require "survey" --dry-run
python surgen.py --download-papers                 # human-approved only
python surgen.py --download-papers --approve-all   # explicit override
```

## Force Cluster Count

```bash
python surgen.py --clusters 6 --format markdown
```

## Common Environment Setup

```bash
export LLM_API_STYLE=openai
export LLM_API_BASE=https://openrouter.ai/api/v1
export LLM_API_KEY=your-key
export LLM_MODEL=openai/gpt-4o-mini
export LLM_TIMEOUT=180
export MAX_WORKERS=10
```

Local Ollama example:

```bash
export LLM_API_STYLE=openai
export LLM_API_BASE=http://localhost:11434/v1
export LLM_API_ALLOW_NO_KEY=true
export LLM_MODEL=llama3.1:8b
```

DB configuration (required):

```bash
export SURGEN_DB_DSN='postgresql://user:pass@host:5432/dbname'
export SURGEN_DB_AUTO_INIT=true
```

## Outputs

- `output/survey.md` — the single final deliverable
- `logs/run_summary.json` — diagnostics (timings, errors, LLM stats)
