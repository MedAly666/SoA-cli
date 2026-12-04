# Quick Reference

## Run Pipeline

```bash
python surgen.py --papers papers --max-repair 3 --format markdown
```

## Clean Legacy Artifacts

```bash
python surgen.py --clean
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
