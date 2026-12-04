"""Lock the live prompt set and its output-contract invariants.

The pipeline parses prompt output mechanically, so a drifted prompt is a
silent quality regression. These checks are intentionally textual and cheap.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ROOT / "prompts"

# Exactly the prompts the live graph / PRISMA workflow loads.
LIVE = {
    "theme_description_to_json",
    "theme_builder",
    "query_generator",
    "paper_screening",
    "reader",
    "extractor",
    "critic",
    "cluster",
    "table_generator",
    "reviewer",
    "synthesis",
    "writer",
    "repair",
    "verifier",
    "reflector",
    "rubric_evaluator",
    "figures_generator",
}

# Removed legacy prompts must not creep back or be referenced.
REMOVED_PREFIXES = (
    "citation_",
    "ckm_manager",
    "domain_scoping",
    "editor",
    "outline_",
    "refinement",
    "retrieval",
    "reviewer_pool",
    "section_writer",
    "summarization",
    "topic_expansion",
    "reflector_L",
)

JSON_PROMPTS = LIVE - {
    "query_generator",  # raw lines
    "writer",           # markdown
    "repair",           # markdown
}

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(f"{label}{': ' + detail if detail else ''}")


found = {p.stem.replace(".system", "") for p in PROMPTS.glob("*.system.txt")}
check("live prompt set matches prompts/", found == LIVE, f"missing={sorted(LIVE - found)} extra={sorted(found - LIVE)}")

for name in sorted(LIVE):
    path = PROMPTS / f"{name}.system.txt"
    if not path.exists():
        continue
    text = path.read_text(encoding="utf-8")
    check(f"{name}: non-empty", len(text.strip()) > 200)

    # No prompt may point at the old output layout or removed prompts.
    for stale in ("SURVEY.md", "output/soa"):
        check(f"{name}: no stale path {stale}", stale not in text)
    for removed in REMOVED_PREFIXES:
        check(
            f"{name}: no removed prompt ref {removed}",
            f"{removed}.system.txt" not in text,
        )

    if name in JSON_PROMPTS:
        check(f"{name}: JSON requested", "JSON" in text)
        check(f"{name}: no fenced JSON", "no markdown fences" in text.lower())

# Schema mirrors that the Python consumers read directly.
extractor = (PROMPTS / "extractor.system.txt").read_text(encoding="utf-8")
for field in ("key_findings", "core_question_relevance", "datasets", "abstract"):
    check(f"extractor emits {field}", field in extractor)

critic = (PROMPTS / "critic.system.txt").read_text(encoding="utf-8")
for field in ("quality_assessment", "bias_risks", "reproducibility", "limitations"):
    check(f"critic emits {field}", field in critic)

synthesis = (PROMPTS / "synthesis.system.txt").read_text(encoding="utf-8")
check("synthesis emits top-level gaps", '"gaps"' in synthesis)

for name in ("writer", "repair", "verifier", "table_generator", "reviewer"):
    text = (PROMPTS / f"{name}.system.txt").read_text(encoding="utf-8")
    check(f"{name}: canonical citation keys", "[@" in text)
    check(f"{name}: numeric style forbidden", "[1]" in text or "numeric" in text.lower())

if failures:
    print("\nFAILED:")
    for item in failures:
        print(f"  - {item}")
    sys.exit(1)

print("\nprompt contract test: OK")
