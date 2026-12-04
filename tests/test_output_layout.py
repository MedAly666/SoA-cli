"""Lock the output layout: one final deliverable, diagnostics under logs/.

The pipeline used to write ``output/soa/survey.md``, a root ``SURVEY.md``
duplicate and a per-run archive under ``output/surveys/``. It must now produce
a single result file at ``output/survey.md``.
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.cleanup import cleanup_after_run  # noqa: E402
from src.graph.nodes import _soa_output_dir  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


check("graph writes into output/", _soa_output_dir() == Path("output"))

root = Path(tempfile.mkdtemp(prefix="surgen-layout-"))
try:
    (root / "SURVEY.md").write_text("legacy duplicate", encoding="utf-8")
    (root / "output").mkdir()
    (root / "output" / "survey.md").write_text("# final", encoding="utf-8")
    (root / "extracted_facts_a.json").write_text("{}", encoding="utf-8")

    cleanup_after_run(root_dir=root)

    check("legacy root SURVEY.md removed", not (root / "SURVEY.md").exists())
    check(
        "output/ holds only survey.md",
        sorted(p.name for p in (root / "output").iterdir()) == ["survey.md"],
    )
    check(
        "stray temp files moved to logs/temp",
        (root / "logs" / "temp" / "extracted_facts_a.json").exists(),
    )
    check(
        "no per-run archive directory",
        not (root / "output" / "surveys").exists(),
    )
finally:
    shutil.rmtree(root, ignore_errors=True)

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\noutput layout test: OK")
