"""Run every SurGen regression test.

Each test is a standalone script (no pytest required). The runner executes
them as subprocesses so one failure does not hide the others, and prints a
summary.

Usage::

    python tests/run_all.py

Some tests need a PostgreSQL database (``SURGEN_DB_DSN``); they are skipped
when it is not configured.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent

# Order matters only for readability.
TESTS = [
    "test_logging.py",
    "test_capture_output.py",
    "test_ctx_propagation.py",
    "test_llm_client.py",
    "test_quota_hint.py",
    "test_llm_stats.py",
    "test_llm_stats_gc.py",
    "test_run_summary.py",
    "test_output_layout.py",
    "test_diagram_utils.py",
    "test_output_qa.py",
    "test_delivery_gate.py",
    "test_paper_metadata.py",
    "test_benchmark_metrics.py",
    "test_screen_papers.py",
    "test_prompts.py",
    "test_json_repair.py",
    "test_canonical_ids.py",
    "test_schema_live.py",
    "test_run_telemetry.py",
]


def main() -> int:
    env = dict(os.environ)
    # Keep the tests from writing into the repository.
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    failures: list[tuple[str, str]] = []
    skipped: list[str] = []

    for name in TESTS:
        path = TESTS_DIR / name
        if not path.exists():
            failures.append((name, "file not found"))
            continue

        result = subprocess.run(
            [sys.executable, str(path)],
            cwd=str(TESTS_DIR.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )

        if result.returncode == 0:
            print(f"PASS  {name}")
            continue

        output = (result.stdout or "") + (result.stderr or "")
        if output.strip().startswith("SKIP:"):
            skipped.append(name)
            print(f"SKIP  {name}: {output.strip().splitlines()[0]}")
            continue

        failures.append((name, output))
        print(f"FAIL  {name}")

    print()
    print("=" * 60)
    passed = len(TESTS) - len(failures) - len(skipped)
    print(f"{passed} passed, {len(failures)} failed, {len(skipped)} skipped")

    for name, output in failures:
        print()
        print(f"--- {name} ---")
        print(output.strip()[-2000:])

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
