# LangGraph Guide

Graph builder: `src/graph/builder.py`

State schema: `src/graph/state.py`

## Node Order

1. `theme_builder`
2. `reader_map`
3. `extractor_map`
4. `critic_map`
5. `vectorize`
6. `build_graph`
7. `cluster`
8. `interpret_clusters`
9. `synthesis`
10. `table_generator`
11. `writer`
12. `reflector`
13. `rubric_evaluator`
14. `reviewer`
15. `verifier`
16. `repair` (loop)
17. `final_output`
18. `figures_generator`

## Conditional Routing

### After `reflector`

- If `reflector_passed_level >= 3` -> `rubric_evaluator`
- Else if `reflector_rewrite_attempts >= 2` -> `rubric_evaluator`
- Else -> back to `writer` (rewrite loop)

### After `verifier`

- If `verification_passed == true` -> `final_output`
- Else if `repair_iteration >= max_repair_iterations` -> `final_output`
- Else -> `repair` -> `verifier`

## Practical Internals

- Reader/extractor/critic run in parallel using `ThreadPoolExecutor` with `MAX_WORKERS`.
- Writer stores markdown to `output/survey.md` (the single final deliverable).
- `table_generator` runs after synthesis and passes comparison tables to the writer.
- `reviewer` simulates academic peer review after rubric scoring; feedback is fed into the repair loop.
- `figures_generator` generates Mermaid diagrams and embeds them into the final markdown draft.
- Timing metrics and intermediate stage payloads are accumulated in state and persisted to PostgreSQL.
