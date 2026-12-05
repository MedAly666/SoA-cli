"""Fail-closed delivery policy: banner by default, strict mode never clobbers."""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.graph import nodes  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


DRAFT = """\
## Introduction

Retrieval grounding improves citation alignment [@P001].

## Conclusion

Automated surveys remain unevenly evaluated [@P001].
"""

META = {"P001": {"title": "ARISE", "authors": ["Ada Lovelace"], "year": 2025, "venue": "arXiv", "doi": "10.1/abc"}}


def make_state(**overrides) -> dict:
    state = {
        "verification_passed": False,
        "verification_results": [{"claim_text": "x"}],
        "repair_iteration": 3,
        "max_repair_iterations": 3,
        "strict_delivery": False,
        "citation_map": {"P001": "src-1"},
        "extracted_facts": {"src-1": META["P001"]},
    }
    state.update(overrides)
    return state


original_dir = nodes._soa_output_dir

try:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        nodes._soa_output_dir = lambda: out

        # Verified run writes the canonical file, no banner.
        path, report = nodes._write_final_survey(make_state(verification_passed=True), DRAFT)
        check("verified writes survey.md", path.name == "survey.md")
        check("verified has no banner", "UNVERIFIED" not in path.read_text(encoding="utf-8"))
        check("verified report status", report["delivery_status"] == "verified")
        check("references rendered", "[P001] Ada Lovelace" in path.read_text(encoding="utf-8"))

        # Unverified default: banner + previous copy preserved.
        path, report = nodes._write_final_survey(make_state(), DRAFT)
        text = path.read_text(encoding="utf-8")
        check("unverified keeps survey.md", path.name == "survey.md")
        check("unverified banner present", "UNVERIFIED" in text)
        check("previous copy kept", (out / "survey.previous.md").exists())
        check("status repair exhausted", report["delivery_status"] == "unverified_repair_exhausted")

        # Strict: canonical untouched, output goes to survey.unverified.md.
        before = (out / "survey.md").read_text(encoding="utf-8")
        path, report = nodes._write_final_survey(make_state(strict_delivery=True), DRAFT)
        check("strict writes unverified file", path.name == "survey.unverified.md")
        check("strict keeps canonical", (out / "survey.md").read_text(encoding="utf-8") == before)
        check("strict marks status", report["delivery_status"] == "unverified_repair_exhausted")

        # A later verified run removes the stale unverified file.
        path, _ = nodes._write_final_survey(make_state(verification_passed=True), DRAFT)
        check("verified clears unverified file", not (out / "survey.unverified.md").exists())

        # Unverified without exhaustion reads as plain "unverified".
        _, report = nodes._write_final_survey(
            make_state(repair_iteration=1, max_repair_iterations=3), DRAFT
        )
        check("mid-run status unverified", report["delivery_status"] == "unverified")
finally:
    nodes._soa_output_dir = original_dir

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\ndelivery gate test: OK")
