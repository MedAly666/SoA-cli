"""Smoke test the new logging layer end-to-end (no LLM calls)."""
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

shutil.rmtree("/tmp/opencode/logtest", ignore_errors=True)
os.environ["SURGEN_LOG_DIR"] = "/tmp/opencode/logtest"
os.environ["SURGEN_LOG_LEVEL"] = "DEBUG"
os.environ["SURGEN_LOG_JSON"] = "true"

from src.logging_config import (  # noqa: E402
    get_logger,
    kv,
    node_context,
    redact,
    set_run,
    setup_logging,
)

log_file = setup_logging(run_id=set_run(thread_id="smoke"), thread_id="smoke")
log = get_logger("smoke")

log.info(kv("test.event", value=1, flag=True, skipped=None))
log.warning("this is a warning")
log.error("this is an error")

# Secret redaction
secret = "sk-or-v1-abcdefghijklmnopqrstuvwxyz012345"
log.info(f"key={secret} and bearer={secret}")
assert secret not in redact(f"key={secret}")

# Node context
with node_context("writer", "writer") as nlog:
    nlog.info("inside node context")

# Exception logging
try:
    raise ValueError("boom")
except ValueError as exc:
    log.exception(kv("test.exception", error_type=type(exc).__name__))

# Prompt capture
os.environ["SURGEN_LOG_PROMPTS"] = "true"
setup_logging(run_id=set_run(thread_id="smoke2"), thread_id="smoke2")
from src.logging_config import capture_prompt  # noqa: E402

path = capture_prompt("system", "writer_model", "SYSTEM PROMPT TEXT")
assert path and path.exists(), path
print("prompt captured:", path)

# Verify file + jsonl contents
text = Path(log_file).read_text()
assert "test.event" in text, text[:500]
assert secret not in text, "secret leaked into log file!"
jsonl = Path(str(log_file).replace(".log", ".jsonl"))
assert jsonl.exists()
first = jsonl.read_text().splitlines()[0]
print("jsonl sample:", first[:200])

print("logging smoke test: OK")
print("log file:", log_file)
shutil.rmtree("/tmp/opencode/logtest", ignore_errors=True)
