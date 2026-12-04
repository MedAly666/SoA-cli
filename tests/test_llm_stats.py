"""Verify LLM stats aggregation works with a mocked HTTP call."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["SURGEN_LOG_DIR"] = "/tmp/opencode/logtest_stats"
os.environ["SURGEN_LOG_LEVEL"] = "DEBUG"
os.environ["LLM_API_STYLE"] = "openai"
os.environ["LLM_API_BASE"] = "https://example.test/v1"
os.environ["LLM_API_KEY"] = "sk-test-0123456789abcdef"
os.environ["LLM_MODEL"] = "test/model-v1"

from src.logging_config import setup_logging, get_logger, set_run  # noqa: E402

setup_logging(run_id=set_run(thread_id="statstest"), thread_id="statstest")

import requests  # noqa: E402
from src.llm_client import LLMClient, get_llm_stats  # noqa: E402

log = get_logger("stats")


class FakeResponse:
    status_code = 200
    headers = {"Content-Type": "application/json"}
    text = '{"choices": [{"message": {"content": "hello world"}, "finish_reason": "stop"}]}'

    def json(self):
        return {
            "choices": [
                {"message": {"content": "hello world"}, "finish_reason": "stop"}
            ]
        }


calls = {"n": 0}


def fake_post(*args, **kwargs):
    calls["n"] += 1
    return FakeResponse()


requests.post = fake_post

client = LLMClient()
result = client.call("system prompt", "user prompt")
print()
print("result:", result)
assert result == "hello world", result

stats = get_llm_stats()
print()
print("stats:", stats)
assert stats["calls"] == 1
assert stats["attempts"] == 1
assert stats["failures"] == 0
assert stats["response_chars"] == len("hello world")
assert stats["prompt_chars"] == len("system prompt") + len("user prompt")
assert "openai:test/model-v1" in stats["by_model"]
assert client.stats["calls"] == 1

# Now test a failure path -> failure stats
class FailResponse:
    status_code = 500
    headers = {}
    text = "server error"

    def json(self):
        raise ValueError("not json")


requests.post = lambda *a, **k: FailResponse()
client2 = LLMClient()
client2.retry_delays = [0, 0, 0]
client2.max_retries = 2
out = client2.call("s", "u")
print()
print("failure result:", out[:120])
assert out.startswith("__LLM_FAILURE__:"), out
stats2 = get_llm_stats()
print()
print("stats after failure:", stats2)
assert stats2["failures"] == 1
assert stats2["retries"] == 1
# Cumulative across both clients: 1 (success) + 2 (failed attempts).
assert stats2["attempts"] == 3
assert stats2["calls"] == 2
# Per-client stats remain isolated.
assert client2.stats["attempts"] == 2
assert client2.stats["failures"] == 1

print()
print("LLM stats test: OK")
