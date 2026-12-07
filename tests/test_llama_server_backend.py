"""Owned llama-server protocol and lifecycle tests use only synthetic text."""

import subprocess
from pathlib import Path

import pytest

from scarecrow.summarizer.llama_server_backend import (
    MODEL_ALIAS,
    LlamaServerBackend,
    _server_version,
)

FAKE_SERVER = r"""#!/usr/bin/env python3
import http.server
import json
import os
import sys

if "--version" in sys.argv:
    print("version: 1.1.1-dev")
    raise SystemExit(0)

def value(flag):
    return sys.argv[sys.argv.index(flag) + 1]

key = os.environ["LLAMA_API_KEY"]
alias = value("--alias")

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass
    def send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def authorized(self):
        return self.headers.get("Authorization") == "Bearer " + key
    def do_GET(self):
        if not self.authorized():
            return self.send(401, {})
        if self.path == "/v1/models":
            return self.send(200, {"data": [{"id": alias}]})
        return self.send(404, {})
    def do_POST(self):
        if not self.authorized():
            return self.send(401, {})
        size = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(size))
        if self.path == "/completion":
            return self.send(200, {"content": "{"})
        if self.path == "/v1/chat/completions":
            assert body["model"] == alias
            return self.send(
                200,
                {
                    "choices": [
                        {
                            "message": {"content": "synthetic"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                },
            )
        return self.send(404, {})

http.server.HTTPServer((value("--host"), int(value("--port"))), Handler).serve_forever()
"""


def _fake_server(tmp_path: Path) -> Path:
    binary = tmp_path / "llama-server"
    binary.write_text(FAKE_SERVER)
    binary.chmod(0o700)
    return binary


def test_server_uses_private_authenticated_loopback_and_reaps(tmp_path):
    binary = _fake_server(tmp_path)
    model_path = tmp_path / "synthetic-qwen4.gguf"
    model_path.write_bytes(b"synthetic model reference")
    launched = []

    def process_factory(command, **kwargs):
        launched.append((command, kwargs))
        return subprocess.Popen(command, **kwargs)

    backend = LlamaServerBackend(
        model_path,
        8192,
        binary_resolver=lambda: binary,
        process_factory=process_factory,
        request_timeout=2,
        startup_timeout=3,
    )
    try:
        backend.load()
        response = backend.create_chat_completion(
            messages=[{"role": "user", "content": "synthetic"}],
            response_format={"type": "json_object", "schema": {"type": "object"}},
            temperature=0.7,
            top_p=0.8,
            top_k=20,
            presence_penalty=1.5,
            repeat_penalty=1.0,
            max_tokens=12,
        )
        assert response["choices"][0]["message"]["content"] == "synthetic"
        assert backend.validate_json_schema({"type": "object"})
        command, options = launched[0]
        assert command[command.index("--host") + 1] == "127.0.0.1"
        assert command[command.index("--model") + 1] == str(model_path)
        assert command[command.index("--alias") + 1] == MODEL_ALIAS
        assert float(command[command.index("--min-p") + 1]) == 0
        assert options["env"]["LLAMA_API_KEY"]
        assert "SCARECROW_LLAMA_SERVER" not in options["env"]
        process = backend._process
    finally:
        backend.close()
    assert process.poll() is not None


def test_old_server_version_fails_before_model_process(tmp_path):
    binary = _fake_server(tmp_path)
    binary.write_text(binary.read_text().replace("1.1.1-dev", "1.0.0"))
    with pytest.raises(RuntimeError, match=r"1\.1\.1"):
        _server_version(binary)


def test_loopback_backend_rejects_relative_model_path(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        LlamaServerBackend("relative.gguf", 2048)
