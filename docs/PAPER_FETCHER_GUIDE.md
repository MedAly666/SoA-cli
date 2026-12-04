# Paper Fetcher Guide

Paper fetcher logic exists in `src/paper_fetcher.py` and helper functions in `surgen.py`.

## Current CLI Status

`surgen.py` exposes the following paper-fetcher flags:

- `--search-papers`
- `--download-papers`
- `--prisma-report`

These are implemented in `main()` and call:

- `search_papers_command(...)`
- `download_papers_command()`
- `prisma_report_command()`

## Practical Workflow

1. Run `python surgen.py --search-papers`.
2. Review and edit `paper_candidates.json` statuses.
3. Run `python surgen.py --download-papers`.
4. Run `python surgen.py` for the full pipeline.
5. Optionally run `python surgen.py --prisma-report`.

Manual `papers/` placement remains supported and is still the simplest path when you already have local PDFs.
