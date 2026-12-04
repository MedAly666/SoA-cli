"""Test the run summary writer with a synthetic final state."""
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.logging_config import setup_logging, get_logger, set_run  # noqa: E402

setup_logging(run_id=set_run(thread_id="summarytest"), thread_id="summarytest")

spec = importlib.util.spec_from_file_location("surgen", ROOT / "surgen.py")
surgen = importlib.util.module_from_spec(spec)
sys.modules["surgen"] = surgen
spec.loader.exec_module(surgen)
final_state = {
    "pipeline_stage": "final_output_complete",
    "processed_papers": 49,
    "total_papers": 49,
    "verification_passed": True,
    "repair_iteration": 1,
    "max_repair_iterations": 3,
    "stage_durations": {
        "reader": 120.456,
        "extractor": 300.789,
        "critic": 88.1,
        "writer": 45.0,
        "verifier": 12.3,
    },
    "total_wall_clock_seconds": 567.0,
    "db_run_id": 42,
    "errors": [
        {"node": "reader", "error": "paper failed to extract"},
        {"node": "reader", "error": "another reader error"},
        {"node": "writer", "error": "citation check failed"},
    ],
}

tmp_dir = Path(tempfile.mkdtemp(prefix="surgen-summary-"))
try:
    path = surgen._write_run_summary(
        final_state, thread_id="summarytest", output_dir=tmp_dir
    )
    data = json.loads(Path(path).read_text())

    print()
    print("=== run_summary.json ===")
    print(json.dumps(data, indent=2)[:1400])

    assert path == tmp_dir / "run_summary.json"
    assert data["papers"] == {"processed": 49, "total": 49}
    assert data["errors"]["count"] == 3
    assert data["errors"]["by_node"] == {"reader": 2, "writer": 1}
    assert data["timings_seconds"]["reader"] == 120.46
    assert data["verification_passed"] is True
    assert data["repair"] == {"iterations": 1, "max_iterations": 3}
    assert "llm" in data and "calls" in data["llm"]
    assert data["thread_id"] == "summarytest"
    assert "config" in data and "llm_model" in data["config"]
    assert "max_pdf_chars" in data["config"]
finally:
    shutil.rmtree(tmp_dir, ignore_errors=True)

print()
print("run summary test: OK")
