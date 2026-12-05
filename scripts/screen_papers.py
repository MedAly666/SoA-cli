"""Deterministic first-pass screening of PRISMA paper candidates.

The pipeline deliberately keeps human approval in the loop: ``--search-papers``
writes ``paper_candidates.json`` and ``--download-papers`` only downloads
records a human marked ``approved``. This script automates the mechanical part
of that review (year floor, required/excluded keywords, cap) while leaving every
decision visible and reversible in the JSON file.

Usage::

    python scripts/screen_papers.py --min-year 2022 --require "survey" --dry-run
    python scripts/screen_papers.py --min-year 2022 --require "survey generation"

Candidates are marked ``approved`` or ``rejected`` and get
``screening_reason``; existing ``included`` records are never touched.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANDIDATES = ROOT / "paper_candidates.json"


def _text(candidate: dict) -> str:
    return f"{candidate.get('title') or ''} {candidate.get('abstract') or ''}".lower()


def screen(
    candidates: list[dict],
    *,
    min_year: int | None,
    require: list[str],
    exclude: list[str],
    max_papers: int | None,
) -> tuple[int, int, int]:
    approved = rejected = skipped = 0
    for candidate in candidates:
        if str(candidate.get("status") or "").lower() in {"included", "approved"}:
            skipped += 1
            continue
        text = _text(candidate)
        reasons: list[str] = []

        year = candidate.get("year")
        try:
            year_value = int(year) if year not in (None, "") else None
        except (TypeError, ValueError):
            year_value = None
        if min_year is not None and year_value is not None and year_value < min_year:
            reasons.append(f"year {year_value} < {min_year}")
        missing = [term for term in require if term.lower() not in text]
        if missing:
            reasons.append("missing required term(s): " + ", ".join(missing))
        blocked = [term for term in exclude if term.lower() in text]
        if blocked:
            reasons.append("excluded term(s): " + ", ".join(blocked))

        if reasons:
            candidate["status"] = "rejected"
            candidate["screening_reason"] = "; ".join(reasons)
            rejected += 1
            continue

        if max_papers is not None and approved >= max_papers:
            candidate["status"] = "rejected"
            candidate["screening_reason"] = f"capacity cap of {max_papers} reached"
            rejected += 1
            continue

        candidate["status"] = "approved"
        candidate["screening_reason"] = "passed deterministic screening"
        approved += 1
    return approved, rejected, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", default=str(CANDIDATES), help="Candidate JSON path")
    parser.add_argument("--min-year", type=int, default=None)
    parser.add_argument("--require", action="append", default=[], help="Required term (repeatable)")
    parser.add_argument("--exclude", action="append", default=[], help="Rejected term (repeatable)")
    parser.add_argument("--max-papers", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Report without writing")
    args = parser.parse_args()

    path = Path(args.candidates)
    if not path.exists():
        print(f"[screen] {path} not found; run --search-papers first", file=sys.stderr)
        return 1

    data = json.loads(path.read_text(encoding="utf-8"))
    candidates = data.get("candidates") or []
    approved, rejected, skipped = screen(
        candidates,
        min_year=args.min_year,
        require=args.require,
        exclude=args.exclude,
        max_papers=args.max_papers,
    )

    print(
        f"[screen] candidates={len(candidates)} approved={approved} "
        f"rejected={rejected} untouched={skipped}"
        + (" (dry run)" if args.dry_run else "")
    )
    if not args.dry_run:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[screen] wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
