"""Verify third-party stdout/stderr is routed into the logging system.

Model loading (sentence-transformers / transformers / torch) prints progress
bars and warnings straight to the console. Left alone they interleave with
the structured records and make the log unreadable.
"""
import io
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.logging_config import capture_output, get_logger, kv  # noqa: E402

records: list[logging.LogRecord] = []


class Collector(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        records.append(record)


logger = logging.getLogger("capture_test")
logger.setLevel(logging.DEBUG)
logger.addHandler(Collector())
logger.propagate = False

original_stdout = sys.stdout
original_stderr = sys.stderr

# --- stdout is captured at the requested level -------------------------------
with capture_output(logger, event="test.stdout", stdout_level=logging.INFO):
    print("progress bar line")
    print("partial", end="")
    print(" line")
    sys.stdout.write("no newline at end\n")

# --- stderr is captured at its own level -------------------------------------
with capture_output(logger, event="test.stderr", stderr_level=logging.WARNING):
    print("to stderr", file=sys.stderr)
    print("to stdout")

# --- streams are restored ----------------------------------------------------
assert sys.stdout is original_stdout, "stdout not restored"
assert sys.stderr is original_stderr, "stderr not restored"

messages = [(r.levelno, r.getMessage()) for r in records]
print("captured:")
for level, msg in messages:
    print(f"  {logging.getLevelName(level):8} {msg}")

# stdout line -> INFO + event
assert (logging.INFO, "test.stdout output=progress bar line") in messages, messages
# partial writes are joined into one line
assert (logging.INFO, "test.stdout output=partial line") in messages, messages
# trailing text without newline is flushed
assert (logging.INFO, "test.stdout output=no newline at end") in messages, messages
# stderr line -> WARNING + its own event
assert (logging.WARNING, "test.stderr output=to stderr") in messages, messages
# stdout inside the stderr block still uses the same event, at the stdout level
assert (logging.DEBUG, "test.stderr output=to stdout") in messages, messages
# stdout defaults to DEBUG (file log only), stderr to WARNING (console too)

# --- an exception inside the block still restores the streams ----------------
try:
    with capture_output(logger, event="test.raises"):
        raise ValueError("boom")
except ValueError:
    pass
assert sys.stdout is original_stdout, "stdout not restored after exception"
assert sys.stderr is original_stderr, "stderr not restored after exception"

print()
print("capture_output: OK")
