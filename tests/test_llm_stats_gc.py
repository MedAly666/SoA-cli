"""Verify LLM stats survive client garbage collection.

The pipeline creates a fresh LLMClient per prompt; if the stats live only on
the (weakly referenced) client, get_llm_stats() returns zeros. This test
forces collection and asserts the totals are still correct.
"""
import gc
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.llm_client import LLMClient, get_llm_stats  # noqa: E402

BASE = "http://127.0.0.1:9/v1"  # unreachable -> fast failure path


def make_client():
    client = LLMClient(model="test/model", timeout=1)
    # Point the client at an unreachable endpoint.
    from dataclasses import replace

    client.config = replace(
        client.config,
        base_url=BASE,
        api_key="sk-test-not-a-real-key",
    )
    client.retry_delays = [0]
    client.max_retries = 1
    return client


# 3 separate clients, each discarded immediately (as call_llm does).
for _ in range(3):
    client = make_client()
    client.call("sys", "user")
    del client

gc.collect()

stats = get_llm_stats()
print()
print("stats after GC:", {k: v for k, v in stats.items() if k != "by_model"})
print("by_model:", stats["by_model"])

assert stats["calls"] == 3, f"calls lost after GC: {stats['calls']}"
assert stats["attempts"] == 3, f"attempts lost: {stats['attempts']}"
assert stats["failures"] == 3, f"failures lost: {stats['failures']}"
assert stats["prompt_chars"] > 0, "prompt chars lost"
assert stats["by_model"], "by_model lost"

model_bucket = list(stats["by_model"].values())[0]
assert model_bucket["calls"] == 3, f"by_model calls wrong: {model_bucket}"

print()
print("llm stats survive GC: OK")
