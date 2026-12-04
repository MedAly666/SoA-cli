"""Verify the 429 quota hint renders an actionable message."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from llm_client import LLMClient  # noqa: E402

RESET_MS = 1795737600000


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        body = json.dumps(
            {
                "error": {
                    "message": "Rate limit exceeded: free-models-per-day. "
                    "Add 10 credits to unlock 1000 free model requests per day.",
                    "code": 429,
                    "metadata": {"limit_source": "openrouter_free_tier_daily"},
                }
            }
        ).encode()
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-RateLimit-Limit", "50")
        self.send_header("X-RateLimit-Remaining", "0")
        self.send_header("X-RateLimit-Reset", str(RESET_MS))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

os.environ.update(
    LLM_API_STYLE="openai",
    LLM_API_BASE=f"http://127.0.0.1:{port}/v1",
    LLM_API_KEY="k",
    LLM_MODEL="m",
    LLM_MAX_TOKENS="64",
)
client = LLMClient()
client.retry_delays = [0, 0, 0]
result = client.call("s", "u")
print(result)
assert "daily free-tier limit reached" in result, result
assert "50 requests/day" in result, result
assert "resets at" in result, result
assert "Groq" in result, result
server.shutdown()
print("quota hint: OK")
