#!/usr/bin/env python3
"""Offline smoke test for the three LLM API wire formats."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("llm_client", ROOT / "src" / "llm_client.py")
module = importlib.util.module_from_spec(spec)
sys.modules["llm_client"] = module
spec.loader.exec_module(module)
LLMClient = module.LLMClient


class State:
    openai_calls = 0
    fail_then_succeed = 0
    thinking_seen: object = "unset"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, status, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        payload = json.loads(raw) if raw else {}

        if self.path == "/v1/chat/completions":
            State.openai_calls += 1
            if "failonce" in json.dumps(payload):
                if State.fail_then_succeed == 0:
                    State.fail_then_succeed = 1
                    self._send(500, {"error": "temporary"})
                    return
                self._send(200, {"choices": [{"message": {"content": "retry-ok"}, "finish_reason": "stop"}]})
                return
            assert self.headers.get("Authorization") == "Bearer test-openai-key", self.headers
            messages = payload.get("messages", [])
            assert messages[0]["role"] == "system", messages
            assert messages[1]["role"] == "user", messages
            assert payload.get("max_tokens") == 123, payload
            State.thinking_seen = payload.get("thinking", "absent")
            if "emptylength" in json.dumps(payload):
                # Reasoning model that spends the budget on hidden thinking.
                self._send(
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "reasoning_content": "x" * 40,
                                },
                                "finish_reason": "length",
                            }
                        ]
                    },
                )
                return
            self._send(200, {"choices": [{"message": {"content": "openai-ok"}, "finish_reason": "stop"}]})
            return

        if self.path == "/custom/chat/completions":
            assert self.headers.get("api-key") == "custom-key", self.headers
            assert self.headers.get("X-Custom") == "yes", self.headers
            self._send(200, {"choices": [{"message": {"content": "custom-ok"}, "finish_reason": "stop"}]})
            return

        if self.path == "/v1/messages":
            assert self.headers.get("x-api-key") == "test-anthropic-key", self.headers
            assert self.headers.get("anthropic-version") == "2023-06-01", self.headers
            assert payload.get("system") == "SYS", payload
            assert payload["messages"][0]["content"] == "USER", payload
            assert payload.get("max_tokens") == 456, payload
            self._send(200, {"content": [{"type": "text", "text": "anthropic-ok"}], "stop_reason": "end_turn"})
            return

        if self.path == "/v1beta/models/gemini-test:generateContent":
            assert self.headers.get("x-goog-api-key") == "test-gemini-key", self.headers
            assert payload["systemInstruction"]["parts"][0]["text"] == "SYS", payload
            assert payload["contents"][0]["parts"][0]["text"] == "USER", payload
            assert payload["generationConfig"]["maxOutputTokens"] == 789, payload
            self._send(200, {"candidates": [{"content": {"parts": [{"text": "gemini-ok"}]}, "finishReason": "STOP"}]})
            return

        self._send(404, {"error": f"unknown path {self.path}"})


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()

os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

base = f"http://127.0.0.1:{port}"

# OpenAI-compatible
for key in list(os.environ):
    if key.startswith(("LLM_", "REVIEWER_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "GOOGLE_")):
        del os.environ[key]
os.environ.update(
    LLM_API_STYLE="openai",
    LLM_API_BASE=f"{base}/v1",
    LLM_API_KEY="test-openai-key",
    LLM_MODEL="test-model",
    LLM_MAX_TOKENS="123",
    LLM_TEMPERATURE="none",
)
client = LLMClient()
assert client.call("SYS", "USER") == "openai-ok"
assert State.thinking_seen == "absent", State.thinking_seen

# Reasoning models need an explicit opt-out; the field is opt-in only.
os.environ["LLM_DISABLE_THINKING"] = "true"
assert LLMClient().call("SYS", "USER") == "openai-ok"
assert State.thinking_seen == {"type": "disabled"}, State.thinking_seen
os.environ.pop("LLM_DISABLE_THINKING", None)

# An empty answer caused by hidden reasoning reports an actionable hint.
empty = LLMClient().call("SYS", "emptylength")
assert empty.startswith("__LLM_FAILURE__:"), empty
assert "LLM_DISABLE_THINKING" in empty, empty
assert "reasoning_chars=40" in empty, empty

# Retry on 500
client = LLMClient()
client.retry_delays = [0, 0, 0]
assert client.call("SYS", "failonce") == "retry-ok"

# Custom auth header + extra headers
os.environ.update(
    LLM_API_STYLE="openai",
    LLM_API_BASE=f"{base}/custom",
    LLM_API_KEY="custom-key",
    LLM_API_AUTH="api-key",
    LLM_API_EXTRA_HEADERS='{"X-Custom":"yes"}',
    LLM_MODEL="test-model",
)
assert LLMClient().call("SYS", "USER") == "custom-ok"

# Anthropic
os.environ.pop("LLM_API_AUTH", None)
os.environ.pop("LLM_API_EXTRA_HEADERS", None)
os.environ.update(
    LLM_API_STYLE="anthropic",
    LLM_API_BASE=f"{base}/v1",
    LLM_API_KEY="test-anthropic-key",
    LLM_MODEL="claude-test",
    LLM_MAX_TOKENS="456",
    LLM_TEMPERATURE="none",
)
assert LLMClient().call("SYS", "USER") == "anthropic-ok"

# Gemini
os.environ.update(
    LLM_API_STYLE="gemini",
    LLM_API_BASE=f"{base}/v1beta",
    LLM_API_KEY="test-gemini-key",
    LLM_MODEL="gemini-test",
    LLM_MAX_TOKENS="789",
    LLM_TEMPERATURE="none",
)
assert LLMClient().call("SYS", "USER") == "gemini-ok"

# Missing key returns the failure contract, not an exception.
os.environ.update(LLM_API_STYLE="openai", LLM_API_BASE="https://api.example.com/v1", LLM_MODEL="x")
os.environ.pop("LLM_API_KEY", None)
result = LLMClient().call("SYS", "USER")
assert result.startswith("__LLM_FAILURE__:"), result

# Non-retryable HTTP error also returns the failure contract.
os.environ.update(LLM_API_BASE=f"{base}/bad", LLM_API_KEY="test-openai-key")
result = LLMClient().call("SYS", "USER")
assert result.startswith("__LLM_FAILURE__:") and "HTTP 404" in result, result

server.shutdown()
print("LLM API smoke test: OK")
