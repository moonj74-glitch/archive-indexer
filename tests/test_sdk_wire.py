"""Runs the real Anthropic SDK against a small local stand-in server, so the
request the program builds is checked by the SDK itself. No real API call."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

anthropic = pytest.importorskip("anthropic")

from archive_indexer.ai import FALLBACK_BETA, call_json  # noqa: E402

SEEN = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        SEEN.append((self.path, dict(self.headers), body))
        reply = {
            "id": "msg_test", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": json.dumps({"ok": "yes"})}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 12, "output_tokens": 5,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        }
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def test_request_shape_through_real_sdk(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = anthropic.Anthropic(api_key="test-key", base_url=f"http://127.0.0.1:{server.server_port}",
                                     max_retries=0)
        schema = {"type": "object", "properties": {"ok": {"type": "string"}},
                  "required": ["ok"], "additionalProperties": False}
        res = call_json(client, model="claude-opus-5-5", effort="medium", system="sys",
                        user_text="hello", schema=schema)
        assert res.data == {"ok": "yes"} and res.usage.input_tokens == 12
        path, headers, body = SEEN[-1]
        assert path.startswith("/v1/messages")
        assert FALLBACK_BETA in headers.get("anthropic-beta", "")
        assert body["fallbacks"] == [{"model": "claude-opus-5", "max_tokens": 16000}]
        assert body["output_config"]["effort"] == "medium"
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert "thinking" not in body and "temperature" not in body
        res2 = call_json(client, model="claude-opus-5-5", effort="low", system="sys",
                         user_text="hello", schema=schema, use_fallbacks=False)
        assert res2.data == {"ok": "yes"} and "fallbacks" not in SEEN[-1][2]
    finally:
        server.shutdown()
