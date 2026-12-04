# Quality And Grounding Pipeline

Current quality loop in code:

1. `writer` creates markdown draft with citation constraints and integrates pre-generated tables.
2. `reflector` performs structural/citation-count gate and may force rewrite (max 2 rewrites).
3. `rubric_evaluator` scores thematic coherence, technical depth, synthesis quality, citation integrity, critical rigor, writing, structure, and publication readiness.
4. `reviewer` simulates strict academic peer review; identifies fatal flaws, major weaknesses, and missing elements.
5. `verifier` checks citation-key validity against `citation_map` and computes violation report.
6. `repair` rewrites when verifier route requests it, incorporating reviewer feedback as priority input.

## Important Implementation Detail

Current `reflector` and `rubric_evaluator` nodes call the LLM prompts in `prompts/reflector.system.txt` and `prompts/rubric_evaluator.system.txt`; if the call fails they fall back to coarse heuristic scores. `reflector` gates on structural levels L1-L3, and `rubric_evaluator` scores eight publication dimensions.

## Reviewer Behavior

- Receives manuscript, rubric scores, generated tables, and thematic contract.
- Uses `prompts/reviewer.system.txt` (LLM-based strict peer review simulation).
- Outputs structured JSON: `fatal_flaws`, `major_weaknesses`, `missing_elements`, `required_additions`.
- Result stored in `reviewer_feedback` state field and passed to repair node.

## Verifier Behavior

- Extracts non-heading lines from markdown draft.
- Parses citation IDs.
- Flags invalid citation IDs not present in `citation_map`.
- Sets `verification_passed` when no violations and minimum checked claim count is satisfied.

## Repair Behavior

- Uses `prompts/repair.system.txt`.
- Prioritizes: `fatal_flaws` > `major_weaknesses` > `verification_results` > `rubric_failing`.
- Re-validates output with acceptance gates.
- Writes updated markdown back to `output/survey.md`.
