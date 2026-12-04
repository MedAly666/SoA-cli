"""Verify thread-context propagation captures run/thread/node context."""
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

shutil.rmtree("/tmp/opencode/logtest_ctx", ignore_errors=True)
os.environ["SURGEN_LOG_DIR"] = "/tmp/opencode/logtest_ctx"

from src.logging_config import (  # noqa: E402
    NODE_CTX,
    RUN_CTX,
    THREAD_CTX,
    get_logger,
    node_context,
    setup_logging,
    set_run,
    with_log_context,
)

setup_logging(run_id=set_run(thread_id="ctx-test"), thread_id="ctx-test")
log = get_logger("ctx")


def worker(i):
    log.info(f"worker {i}")
    return (
        NODE_CTX.get(),
        THREAD_CTX.get(),
        RUN_CTX.get(),
    )


with node_context("reader", "reader"):
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(with_log_context(worker), range(4)))

print()
print("results:", results)
for node, thread, run in results:
    assert node == "reader", f"node lost: {node!r}"
    assert thread == "ctx-test", f"thread lost: {thread!r}"
    assert run != "-", f"run lost: {run!r}"

print()
print("context propagation test: OK")
