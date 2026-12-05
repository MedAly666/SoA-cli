"""Deterministic PRISMA screening: year floor, terms, cap, dry-run."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "screen_papers.py"

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


CANDIDATES = {
    "candidates": [
        {"title": "Automated survey generation", "abstract": "pipeline", "year": 2024, "status": "candidate"},
        {"title": "Old survey", "abstract": "survey", "year": "2010", "status": "candidate"},
        {"title": "Graph neural nets", "abstract": "gnn", "year": 2023, "status": "candidate"},
        {"title": "Excluded survey", "abstract": "survey", "year": 2024, "status": "candidate"},
        {"title": "Human included", "abstract": "survey", "year": 2024, "status": "included"},
    ]
}

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "candidates.json"
    path.write_text(json.dumps(CANDIDATES), encoding="utf-8")

    args = [
        sys.executable,
        str(SCRIPT),
        "--candidates",
        str(path),
        "--min-year",
        "2020",
        "--require",
        "survey",
        "--exclude",
        "excluded",
    ]

    dry = subprocess.run(args + ["--dry-run"], capture_output=True, text=True)
    after_dry = json.loads(path.read_text(encoding="utf-8"))
    check("dry run exits cleanly", dry.returncode == 0)
    check("dry run does not write", after_dry == CANDIDATES)
    check("dry run reports counts", "approved=1" in dry.stdout and "rejected=3" in dry.stdout)

    run = subprocess.run(args, capture_output=True, text=True)
    result = json.loads(path.read_text(encoding="utf-8"))["candidates"]
    statuses = {item["title"]: item["status"] for item in result}
    check("real run exits cleanly", run.returncode == 0)
    check("matching candidate approved", statuses["Automated survey generation"] == "approved")
    check("string year below floor rejected", statuses["Old survey"] == "rejected")
    check("missing required term rejected", statuses["Graph neural nets"] == "rejected")
    check("excluded term rejected", statuses["Excluded survey"] == "rejected")
    check("human-included record untouched", statuses["Human included"] == "included")
    check(
        "rejection reason is recorded",
        all(
            item.get("screening_reason")
            for item in result
            if item["status"] == "rejected"
        ),
    )

    cap_path = Path(tmp) / "cap.json"
    cap_path.write_text(
        json.dumps(
            {
                "candidates": [
                    {"title": "Survey one", "abstract": "", "year": 2024, "status": "candidate"},
                    {"title": "Survey two", "abstract": "", "year": 2024, "status": "candidate"},
                ]
            }
        ),
        encoding="utf-8",
    )
    capped = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--candidates",
            str(cap_path),
            "--max-papers",
            "1",
        ],
        capture_output=True,
        text=True,
    )
    capped_items = json.loads(cap_path.read_text(encoding="utf-8"))["candidates"]
    check("capacity cap reports a rejection", "capacity cap" in str(capped_items))
    check(
        "capacity cap keeps one approved",
        [item["status"] for item in capped_items].count("approved") == 1,
    )

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\nscreen papers test: OK")
