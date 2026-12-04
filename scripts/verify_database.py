#!/usr/bin/env python3
"""Verify all database tables are being used correctly."""

import os
import sys
import uuid
from pathlib import Path

# Add the repo root (for `src.*`) and src/ (for bare module imports).
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

# Load .env file
try:
    from dotenv import load_dotenv
    env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
        print(f"Loaded .env from {env_path}")
except ImportError:
    # Manually load .env if python-dotenv not available
    env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, value = line.split('=', 1)
                    os.environ[key] = value
        print(f"Loaded .env from {env_path} (manual)")

from src.storage.postgres_store import PostgresStore


def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = %s
          AND column_name = %s
        """,
        (table, column),
    )
    return cur.fetchone() is not None


def check_schema_shape() -> bool:
    """Verify the v2 theme-scoped schema invariants the code relies on."""
    store = PostgresStore()
    if not store.enabled:
        print("❌ Cannot check schema shape - PostgreSQL not enabled")
        return False

    expected = [
        ("themes", "theme_id", True),
        ("theme_papers", "canonical_paper_id", True),
        ("citations", "theme_paper_id", True),
        ("claim_evidence", "theme_paper_id", True),
        ("papers", "canonical_paper_id", False),
    ]
    ok = True
    print("\nSCHEMA SHAPE (v2, theme-scoped):")
    print("-" * 80)
    try:
        with store._connect() as conn:
            with conn.cursor() as cur:
                for table, column, should_exist in expected:
                    exists = _column_exists(cur, table, column)
                    if exists == should_exist:
                        state = "present" if should_exist else "absent"
                        print(f"  ✅ {table}.{column}: {state} (expected)")
                    else:
                        state = "present" if exists else "absent"
                        expected_state = "present" if should_exist else "absent"
                        print(f"  ❌ {table}.{column}: {state} (expected {expected_state})")
                        ok = False

                cur.execute(
                    """
                    SELECT theme_id::text, canonical_paper_id, COUNT(*)
                    FROM theme_papers
                    GROUP BY theme_id, canonical_paper_id
                    HAVING COUNT(*) > 1
                    """
                )
                duplicates = cur.fetchall()
                if duplicates:
                    print(f"  ❌ duplicate canonical labels within a theme: {duplicates[:3]}")
                    ok = False
                else:
                    print("  ✅ canonical labels are unique per theme")

                views = ("v_run_overview", "v_run_llm_stats", "v_claim_grounding")
                for view in views:
                    cur.execute("SELECT to_regclass(%s)", (f"public.{view}",))
                    if cur.fetchone()[0] is None:
                        print(f"  ❌ view {view} is missing")
                        ok = False
                    else:
                        print(f"  ✅ view {view} exists")
    except Exception as exc:
        print(f"  ❌ schema shape check failed: {exc}")
        return False

    print("-" * 80)
    return ok


def check_table_usage():
    """Check which tables have data."""
    store = PostgresStore()
    
    if not store.enabled:
        print("❌ PostgreSQL is not enabled. Set SURGEN_DB_DSN environment variable.")
        return False
    
    print("=" * 80)
    print("DATABASE TABLE USAGE VERIFICATION")
    print("=" * 80)
    
    tables = [
        "schema_migrations",
        "themes",
        "runs",
        "papers",
        "paper_aliases",
        "paper_files",
        "theme_papers",
        "paper_embeddings",
        "paper_processing_cache",
        "paper_candidates",
        "sections",
        "citations",
        "claims",
        "claim_evidence",
        "verification_runs",
        "rubric_scores",
        "repair_iterations",
        "run_nodes",
        "run_errors",
        "llm_calls",
        "artifacts",
        "metrics",
        "benchmark_thresholds",
    ]
    
    results = {}
    
    with store._connect() as conn:
        for table in tables:
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT COUNT(*) FROM {table}")
                    count = cur.fetchone()[0]
                    results[table] = count
            except Exception as e:
                # Rollback transaction on error
                conn.rollback()
                error_msg = str(e)
                if "does not exist" in error_msg:
                    results[table] = "TABLE_MISSING"
                else:
                    results[table] = f"ERROR: {error_msg[:100]}"
    
    # Print results
    print(f"\n{'Table':<30} {'Row Count':<15} {'Status':<20}")
    print("-" * 80)
    
    all_good = True
    for table, count in results.items():
        if isinstance(count, str):  # Error or missing
            if count == "TABLE_MISSING":
                status = "❌ TABLE MISSING"
                all_good = False
            else:
                status = "❌ ERROR"
                all_good = False
        elif count == 0:
            # Some tables are OK to be empty initially
            if table in [
                "benchmark_thresholds",
                "paper_embeddings",
                "paper_processing_cache",
                "paper_aliases",
                "paper_files",
                "papers",
                "theme_papers",
                "schema_migrations",
                "themes",
                "run_nodes",
                "run_errors",
                "llm_calls",
                "verification_runs",
                "rubric_scores",
                "repair_iterations",
                "paper_candidates",
            ]:
                status = "⚠️  EMPTY (OK)"
            else:
                status = "⚠️  EMPTY"
        else:
            status = "✅ IN USE"
        
        print(f"{table:<30} {str(count):<15} {status:<20}")
    
    print("\n" + "=" * 80)
    
    # Check cache stats
    if store.enabled:
        print("\nCACHE STATISTICS:")
        print("-" * 80)
        cache_stats = store.get_cache_stats()
        if cache_stats:
            for stage, stats in cache_stats.items():
                print(f"  {stage}: {stats['total_cached']} cached ({stats['unique_papers']} unique papers)")
        else:
            print("  No cache entries yet")
    
    # Check benchmark thresholds
    print("\nBENCHMARK THRESHOLDS:")
    print("-" * 80)
    thresholds = store.get_benchmark_thresholds()
    if thresholds:
        for metric, values in thresholds.items():
            min_val = values['min_value'] if values['min_value'] is not None else "N/A"
            max_val = values['max_value'] if values['max_value'] is not None else "N/A"
            print(f"  {metric}: min={min_val}, max={max_val}")
    else:
        print("  No thresholds configured")
    
    print("\n" + "=" * 80)
    
    return all_good


def test_database_operations():
    """Test basic database operations."""
    store = PostgresStore()
    
    if not store.enabled:
        print("❌ Cannot test - PostgreSQL not enabled")
        return False
    
    print("\nTESTING DATABASE OPERATIONS:")
    print("-" * 80)
    
    try:
        # Test 1: Create run
        print("1. Creating test run...")
        test_topic = f"schema-selftest-{uuid.uuid4().hex[:8]}"
        run_id = store.ensure_run(topic=test_topic)
        print(f"   ✅ Created run: {run_id}")
        
        test_paper_id = f"test_paper_{uuid.uuid4().hex[:12]}"

        # Test 2: Create paper
        print("2. Creating test paper...")
        paper_pk = store.get_or_create_paper_pk(test_paper_id, "/tmp/test.pdf")
        print(f"   ✅ Created paper_pk: {paper_pk}")
        
        # Test 3: Save cache
        print("3. Testing cache operations...")
        test_output = {"paper_id": test_paper_id, "title": "Test Paper"}
        store.save_cached_output(paper_pk, "test_hash_123", "reader", test_output)
        cached = store.get_cached_output(paper_pk, "test_hash_123", "reader")
        if cached and cached.get("paper_id") == test_paper_id:
            print(f"   ✅ Cache save/retrieve works")
        else:
            print(f"   ❌ Cache test failed")
            return False
        
        # Test 4: Save embeddings (if pgvector available)
        print("4. Testing embeddings...")
        try:
            test_embedding = [0.1] * 384
            store.save_paper_embeddings(test_paper_id, test_embedding)
            print(f"   ✅ Embeddings saved")
        except Exception as e:
            if "vector" in str(e).lower():
                print(f"   ⚠️  pgvector not available (OK)")
            else:
                print(f"   ❌ Embeddings test failed: {e}")
        
        # Test 5: Save artifact
        print("5. Testing artifacts...")
        store.record_artifact(
            run_id=run_id,
            logical_name="test.artifact",
            artifact_type="json",
            local_path="",
            content='{"test": true}',
            stage_name="test"
        )
        print(f"   ✅ Artifact saved")
        
        # Test 6: Save metric
        print("6. Testing metrics...")
        store.record_metric(run_id, "test_metric", 0.95, {"details": "test"})
        print(f"   ✅ Metric saved")
        
        # Test 7: Finalize run
        print("7. Finalizing run...")
        store.finalize_run(run_id, "completed")
        print(f"   ✅ Run finalized")
        
        # Test 8: Clean up
        print("8. Cleaning up test data...")
        with store._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM runs WHERE run_id = %s::uuid", (run_id,))
                cur.execute("DELETE FROM papers WHERE source_paper_id = %s", (test_paper_id,))
                cur.execute(
                    "DELETE FROM themes WHERE slug = %s",
                    (store._slugify(test_topic),),
                )
            conn.commit()
        print(f"   ✅ Cleanup complete")
        
        print("\n✅ All database operations working correctly!")
        return True
        
    except Exception as e:
        print(f"\n❌ Database operation failed: {e}")
        import traceback
        traceback.print_exc()
        return False


if __name__ == "__main__":
    print("\n")
    
    # Check table usage
    usage_ok = check_table_usage()

    # Check schema invariants (theme-scoped labels, views)
    schema_ok = check_schema_shape()

    # Test operations
    ops_ok = test_database_operations()

    print("\n" + "=" * 80)
    print("FINAL RESULT:")
    print("=" * 80)

    if usage_ok and schema_ok and ops_ok:
        print("✅ Database is properly configured and all operations work!")
        sys.exit(0)
    else:
        print("⚠️  Some issues detected - see details above")
        sys.exit(1)
