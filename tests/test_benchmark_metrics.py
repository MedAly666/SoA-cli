"""Benchmark metric semantics: citation counts, HSR matching, not_run labels."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import run_benchmark as rb  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


TEXT = (
    "## Introduction\n\n"
    + " ".join(["filler"] * 500)
    + " [@P001].\n\n"
    + "## Results\n\n"
    + " ".join(["more"] * 500)
    + " [@P001] and [@P002].\n"
)
stats = rb.citation_stats(TEXT, {"P001", "P002", "P003"})
check("occurrences counted, not distinct keys", stats["citations_per_1000_words"] > 2)
check("distinct-key density is separate", stats["distinct_keys_per_1000_words"] < stats["citations_per_1000_words"])
check("prose coverage counts both paragraphs", (stats["cited_paragraphs"], stats["paragraphs"]) == (2, 2))
check("precision/recall are key based", stats["citation_precision"] == 1.0 and stats["citation_recall"] == round(2 / 3, 4))

CONTRACT = {
    "global_theme": "Multi-agent orchestration",
    "core_questions": [
        "What architectural paradigms, including multi-agent orchestration and "
        "retrieval-augmented generation, have been proposed for automating surveys?"
    ],
}
ARTICLE = "# Survey\n\n## Multi-Agent Orchestration\n\nText.\n\n## Retrieval-Augmented Generation\n\nText.\n"
hsr = rb.metric_hsr(CONTRACT, ARTICLE)
check("HSR matches a long question against a short heading", hsr == 1.0)
check("HSR is a number, not None", isinstance(hsr, float))

UNRELATED = "# Survey\n\n## Gardening\n\nText.\n\n## Cooking\n\nText.\n"
check("HSR reports zero for unrelated headings", rb.metric_hsr(CONTRACT, UNRELATED) == 0.0)

split = rb._split_target_phrases(CONTRACT["core_questions"][0])
check("long question is split into phrases", len(split) >= 3)
check("split phrases are compact", all(len(phrase.split()) <= 12 for phrase in split))

check("generic headings are excluded", "related work" in rb._GENERIC_HEADINGS)

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\nbenchmark metrics test: OK")
