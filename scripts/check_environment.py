#!/usr/bin/env python3
"""Pre-flight checker for SurGen.

Verifies the pieces the live pipeline actually needs: Python, dependencies, the
LLM HTTP API, PostgreSQL, directories, the 17 live prompts, the live modules and
the paper corpus.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent

PROMPTS = [
    "theme_description_to_json.system.txt",
    "theme_builder.system.txt",
    "query_generator.system.txt",
    "paper_screening.system.txt",
    "reader.system.txt",
    "extractor.system.txt",
    "critic.system.txt",
    "cluster.system.txt",
    "table_generator.system.txt",
    "reviewer.system.txt",
    "synthesis.system.txt",
    "writer.system.txt",
    "repair.system.txt",
    "verifier.system.txt",
    "reflector.system.txt",
    "rubric_evaluator.system.txt",
    "figures_generator.system.txt",
]

LIVE_FILES = [
    "surgen.py",
    "db/schema.sql",
    "src/__init__.py",
    "src/llm_client.py",
    "src/theme_builder.py",
    "src/graph/builder.py",
    "src/graph/nodes.py",
    "src/diagram_utils.py",
    "src/storage/postgres_store.py",
]


def _load_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(WORKSPACE_ROOT / ".env")
    except Exception:
        pass


def check_python(index: int, total: int) -> bool:
    print(f"[{index}/{total}] Python version...")
    version = sys.version_info
    if version.major < 3 or (version.major == 3 and version.minor < 10):
        print(f"    ✗ Python {version.major}.{version.minor} (need 3.10+)")
        return False
    print(f"    ✓ Python {version.major}.{version.minor}.{version.micro}")
    return True


def check_dependencies(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] Python dependencies...")
    required = ["fitz", "psycopg", "langgraph", "requests", "sklearn", "numpy"]
    optional = ["faiss", "sentence_transformers"]

    missing = []
    for package in required:
        try:
            __import__(package)
            print(f"    ✓ {package}")
        except ImportError:
            print(f"    ✗ {package} (missing)")
            missing.append(package)

    for package in optional:
        try:
            __import__(package)
            print(f"    ✓ {package} (optional)")
        except ImportError:
            print(f"    ⚠ {package} (optional, missing - heuristic fallbacks will be used)")

    if missing:
        print("    Install with: pip install -r requirements.txt")
        return False
    return True


def check_llm_api(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] LLM API configuration...")
    _load_env()
    try:
        sys.path.insert(0, str(WORKSPACE_ROOT / "src"))
        from llm_client import LLMConfigError, resolve_config

        config = resolve_config()
    except LLMConfigError as exc:
        print(f"    ✗ {exc}")
        return False
    except Exception as exc:
        print(f"    ✗ Could not load LLM configuration: {exc}")
        return False

    if not config.model:
        print("    ✗ LLM_MODEL is not set")
        return False
    if not config.api_key and not config.allow_no_key:
        print("    ✗ LLM_API_KEY is not set (or enable LLM_API_ALLOW_NO_KEY)")
        return False

    safe_base = config.base_url.split("?", 1)[0]
    print(f"    ✓ style={config.style}, model={config.model}, base={safe_base}")
    return True


def check_database(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] PostgreSQL...")
    _load_env()
    dsn = os.getenv("SURGEN_DB_DSN", "").strip()
    if not dsn:
        print("    ✗ SURGEN_DB_DSN is not set (the pipeline requires it)")
        print("    Copy .env.example to .env and set SURGEN_DB_DSN")
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.theme_papers')")
                if cur.fetchone()[0] is None:
                    print("    ✗ schema not initialized (theme_papers missing)")
                    print("    Run: python -m scripts.init_database")
                    return False
                cur.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
                version = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM themes")
                themes = cur.fetchone()[0]
        print(f"    ✓ connected, schema_version={version}, themes={themes}")
        return True
    except Exception as exc:
        print(f"    ✗ connection failed: {exc}")
        return False


def check_directories(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] Directory structure...")
    required = ["papers", "prompts", "src", "src/graph", "src/storage", "scripts", "docs", "config", "db"]
    optional = ["output", "logs"]  # created by the pipeline on demand

    ok = True
    for directory in required:
        if (WORKSPACE_ROOT / directory).exists():
            print(f"    ✓ {directory}/")
        else:
            print(f"    ✗ {directory}/ (missing)")
            ok = False

    for directory in optional:
        path = WORKSPACE_ROOT / directory
        if path.exists():
            print(f"    ✓ {directory}/")
        else:
            print(f"    ⚠ {directory}/ (will be created on the first run)")
    return ok


def check_prompts(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] System prompts...")
    ok = True
    for name in PROMPTS:
        if (WORKSPACE_ROOT / "prompts" / name).exists():
            print(f"    ✓ {name}")
        else:
            print(f"    ✗ {name} (missing)")
            ok = False
    return ok


def check_live_files(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] Live pipeline files...")
    ok = True
    for name in LIVE_FILES:
        if (WORKSPACE_ROOT / name).exists():
            print(f"    ✓ {name}")
        else:
            print(f"    ✗ {name} (missing)")
            ok = False
    return ok


def check_papers(index: int, total: int) -> bool:
    print(f"\n[{index}/{total}] Research papers...")
    pdfs = list((WORKSPACE_ROOT / "papers").glob("*.pdf"))
    if not pdfs:
        print("    ⚠ No PDFs found in papers/")
        print("    Run: python surgen.py --search-papers, then approve candidates and --download-papers")
        return True
    print(f"    ✓ Found {len(pdfs)} PDF file(s)")
    return True


def main() -> int:
    print("=" * 60)
    print("SurGen Pre-Flight Check")
    print("=" * 60 + "\n")

    checks = [
        check_python,
        check_dependencies,
        check_llm_api,
        check_database,
        check_directories,
        check_prompts,
        check_live_files,
        check_papers,
    ]
    total = len(checks)
    results = [check(index, total) for index, check in enumerate(checks, start=1)]

    print("\n" + "=" * 60)
    print("Summary")
    print("=" * 60)
    passed = sum(results)
    if passed == total:
        print(f"✓ All checks passed ({passed}/{total})")
        print("\nReady to run: python surgen.py")
        return 0

    print(f"✗ {total - passed} check(s) failed ({passed}/{total} passed)")
    print("\nFix the issues above before running the pipeline.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
