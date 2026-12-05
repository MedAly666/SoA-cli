# Roadmap and deferred work

This page records the product work that is intentionally **not** in the live
pipeline yet, so it is not re-discovered as a bug. Everything here has a
concrete seam in the current code.

## Shipped in the current release

| Area | Behaviour | Where |
| --- | --- | --- |
| Delivery gate | Verified runs write `output/survey.md`. Unverified runs add an `UNVERIFIED` banner and keep the prior file as `output/survey.previous.md`. `--strict` writes only `output/survey.unverified.md` and exits 2. | `src/graph/nodes.py::_write_final_survey`, `surgen.py --strict` |
| Deterministic QA | Sequential table/figure numbers, in-section duplicate removal, resolved `## References`, prose-only citation density, structural warnings. | `src/output_qa.py` |
| Bibliographic metadata | Reader/extractor carry `doi`; missing year/doi/authors are backfilled from Crossref → arXiv id → Semantic Scholar → arXiv. `refs.bib` reuses the same resolver. | `src/paper_metadata.py`, `scripts/export_latex.py` |
| Corpus breadth | OpenAlex is a default retrieval source; `--min-papers` emits `corpus.too_small` and a run-summary flag. | `src/paper_fetcher.py`, `surgen.py` |
| Screening | Deterministic first pass over `paper_candidates.json`; human approval remains the default. | `scripts/screen_papers.py`, `--approve-all` |
| Benchmark integrity | Real citation occurrences per 1k words, distinct-key density beside it, sub-phrase HSR matching, `not_run` status for missing metrics. | `scripts/run_benchmark.py` |

## PRISMA screening hooks (next)

- Persist per-candidate screening reasons in PostgreSQL, not only in
  `paper_candidates.json`, so PRISMA counts survive a clean checkout.
- Add a small adjudication UI/CLI that shows one abstract at a time and writes
  `approved` / `rejected`; `scripts/screen_papers.py` is the deterministic
  pre-filter in front of it.
- Record inter-rater agreement when two humans screen the same candidate set.

## Human-in-the-loop configuration (next)

- `SURGEN_REQUIRE_APPROVAL=true` to refuse `--approve-all` in shared
  environments.
- A `stop_after` setting (`screening`, `outline`, `draft`) that halts the graph
  and leaves a resumable checkpoint instead of always producing a survey.

## Cross-domain coverage (backlog)

- The evaluation in the current corpus is CS/English only. Add optional domain
  packs (biomedical, social science, law) that adjust the venue whitelist,
  query templates, and the reader's extraction hints.
- Measure citation-F1 and coverage per domain rather than pooling them; the
  benchmark already stores per-run details needed for this.
- Treat non-English PDFs explicitly: OCR/language detection is currently a
  reader-level concern with no coverage report.

## Fine-tuning and model adaptation (backlog)

- No stage fine-tunes a model. All quality gains are prompting, retrieval, and
  verification. A fine-tuned writer/verifier is a separate experiment and must
  be benchmarked against the same corpus, not folded into the prompt path.
- If fine-tuning is added, keep `LLMClient.call(system, user) -> str` as the
  interface and route the tuned model through the same provider config.
- Log training data provenance alongside the run so a tuned model's output can
  be traced to a corpus snapshot.

## Known constraints

- `mmdc` is optional: Mermaid renders natively in Markdown, and the LaTeX
  exporter falls back to `forest` only for SurGen taxonomy trees.
- Streaming PDFs are not supported; each paper is parsed to text once and
  cached by SHA256.
- The verifier is deliberately not tuned to pass the writer gate. A failing
  verification is reported, not hidden.
