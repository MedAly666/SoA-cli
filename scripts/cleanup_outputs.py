#!/usr/bin/env python3
"""Clean stray pipeline files out of the repository root.

The live pipeline keeps exactly one deliverable (``output/survey.md``) and all
diagnostics under ``logs/``. Older layouts scattered stage payloads in the repo
root and under ``artifacts/soa`` / ``output/soa``; this script moves the root
temporaries into ``logs/temp/`` and removes the directories that the current
pipeline never writes.

Usage:
    python scripts/cleanup_outputs.py            # show what would change, then ask
    python scripts/cleanup_outputs.py --yes      # no prompt
    python scripts/cleanup_outputs.py --dry-run  # report only
"""

from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path


# Files that belong in the repository root and must never be moved.
KEEP_IN_ROOT = {
    ".env",
    ".env.example",
    ".gitignore",
    "AGENTS.md",
    "README.md",
    "activate.sh",
    "requirements.txt",
    "setup.sh",
    "surgen.py",
    "thematic_contract.json",
    "THEMATIC_CONTRACT.json",
    "theme_input.json",
    "paper_candidates.json",
}

# LaTeX build artifacts left in the repository root by an older
# ``latexmk`` invocation (the exporter now compiles inside ``output/``).
LATEX_TEMP_PATTERNS = [
    "*.aux",
    "*.bbl",
    "*.blg",
    "*.fdb_latexmk",
    "*.fls",
    "*.xdv",
    "*.toc",
    "*.out",
    "*.nav",
    "*.snm",
    "*.synctex.gz",
    "survey.log",
]

# Stage payloads that older versions of the pipeline wrote next to surgen.py.
TEMP_PATTERNS = [
    "extracted_facts*.json",
    "claim_verification*.json",
    "citation_verification*.json",
    "level*_analysis.json",
    "manuscript*.md",
    "figures_output.json",
    "repair_*.json",
    "synthesis_*.json",
    "cluster_*.json",
    "writer_*.json",
    "reflector_*.json",
    "rubric_*.json",
    "verifier_*.json",
] + LATEX_TEMP_PATTERNS

# Obsolete output layouts. The final result is output/survey.md.
LEGACY_PATHS = [
    "SURVEY.md",
    "survey.tex",
    "survey.pdf",
    "output/soa",
    "output/surveys",
    "output/debug",
    "output/temp",
    "artifacts/soa",
    "artifacts/benchmark",
]


def _matching_root_files(root_dir: Path) -> list[Path]:
    matches: list[Path] = []
    for path in sorted(root_dir.iterdir()):
        if not path.is_file() or path.name in KEEP_IN_ROOT:
            continue
        if any(path.match(pattern) for pattern in TEMP_PATTERNS):
            matches.append(path)
    return matches


def _legacy_paths(root_dir: Path) -> list[Path]:
    found: list[Path] = []
    for rel in LEGACY_PATHS:
        path = root_dir / rel
        if path.exists():
            found.append(path)
    return found


def _size_mb(path: Path) -> float:
    try:
        if path.is_dir():
            total = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
        else:
            total = path.stat().st_size
    except Exception:
        return 0.0
    return total / (1024 * 1024)


def get_cleanup_report(root_dir: Path) -> str:
    lines = ["Cleanup Report", "=" * 80, ""]

    temp_files = _matching_root_files(root_dir)
    if temp_files:
        lines.append(f"Temporary files in root ({len(temp_files)}):")
        lines.append("-" * 80)
        total = 0.0
        for path in temp_files:
            size = _size_mb(path)
            total += size
            lines.append(f"  {path.name:<60} {size:>8.2f} MB")
        lines.append("-" * 80)
        lines.append(f"Total: {total:.2f} MB (moved to logs/temp/)")
    else:
        lines.append("✓ No temporary stage files in the root directory")

    lines.append("")
    legacy = _legacy_paths(root_dir)
    if legacy:
        lines.append(f"Obsolete output paths ({len(legacy)}):")
        lines.append("-" * 80)
        for path in legacy:
            suffix = "/" if path.is_dir() else ""
            lines.append(f"  {path.relative_to(root_dir).as_posix()}{suffix:<10} {_size_mb(path):>8.2f} MB")
        lines.append("-" * 80)
        lines.append("Final deliverable stays output/survey.md; diagnostics stay under logs/.")
    else:
        lines.append("✓ No obsolete output paths")

    lines.append("")
    return "\n".join(lines)


def cleanup(root_dir: Path, *, remove_legacy: bool = True) -> dict[str, int]:
    stats = {"moved": 0, "removed": 0, "bytes_freed": 0}
    temp_dir = root_dir / "logs" / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    for path in _matching_root_files(root_dir):
        size = path.stat().st_size
        destination = temp_dir / path.name
        if destination.exists():
            destination = temp_dir / f"{path.stem}_{int(time.time())}{path.suffix}"
        shutil.move(str(path), str(destination))
        stats["moved"] += 1
        stats["bytes_freed"] += size

    if remove_legacy:
        for path in _legacy_paths(root_dir):
            size_bytes = int(_size_mb(path) * 1024 * 1024)
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            stats["removed"] += 1
            stats["bytes_freed"] += size_bytes

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Move stray pipeline files to logs/temp/ and drop legacy output paths.")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    parser.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    parser.add_argument(
        "--keep-legacy",
        action="store_true",
        help="only move root temporaries; keep legacy output directories",
    )
    args = parser.parse_args()

    root_dir = Path.cwd()
    print(get_cleanup_report(root_dir))

    if args.dry_run:
        print("Dry run: nothing was changed.")
        return 0

    if not args.yes:
        response = input("Proceed with cleanup? (y/n): ").strip().lower()
        if response not in {"y", "yes"}:
            print("Cleanup cancelled.")
            return 1

    stats = cleanup(root_dir, remove_legacy=not args.keep_legacy)
    print("=" * 80)
    print("CLEANUP COMPLETE")
    print("=" * 80)
    print(f"✓ Moved {stats['moved']} temporary file(s) to logs/temp/")
    print(f"✓ Removed {stats['removed']} obsolete path(s)")
    print(f"  Reclaimed {stats['bytes_freed'] / (1024 * 1024):.2f} MB")
    print("=" * 80)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
