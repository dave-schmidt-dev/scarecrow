"""Fixture HTTP servers on 127.0.0.1 and contract helpers. Never a real service."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OLLAMA_TAGS = {
    "models": [
        {
            "name": "example-model:latest",
            "model": "example-model:latest",
            "details": {
                "format": "gguf",
                "parameter_size": "7B",
                "quantization_level": "Q4_K_M",
            },
        }
    ]
}
OLLAMA_CHAT = {
    "model": "example-model:latest",
    "message": {"role": "assistant", "content": "## Summary\n\nFIXTURE REPLY"},
    "done": True,
    "done_reason": "stop",
    "prompt_eval_count": 12,
    "eval_count": 5,
}
LMS_MODELS = {
    "models": [
        {
            "type": "llm",
            "key": "example-pub/example-model",
            "params_string": "7B",
            "quantization": {"name": "Q4_K_M", "bits_per_weight": 4.5},
            "loaded_instances": [{"id": "x", "config": {"context_length": 8192}}],
            "max_context_length": 32768,
            "format": "gguf",
            "capabilities": {
                "vision": False,
                "trained_for_tool_use": False,
                "reasoning": False,
            },
        },
        {
            "type": "embedding",
            "key": "example-pub/example-embed",
            "loaded_instances": [],
            "max_context_length": 2048,
        },
    ]
}
LMS_CHAT = {
    "model_instance_id": "example-pub/example-model",
    "output": [
        {"type": "reasoning", "content": "hidden"},
        {"type": "message", "content": "## Summary\n\nFIXTURE REPLY"},
    ],
    "stats": {"input_tokens": 12, "total_output_tokens": 5},
}


def jbytes(value) -> bytes:
    return json.dumps(value).encode()


def write_contract(path, text="FICTIONAL CONTRACT BYTES\nline two\n") -> str:
    """Write ``text`` plus its canonical digest line; return the digest."""
    digest = hashlib.sha256(text.encode()).hexdigest()
    path.write_bytes(text.encode() + f"content-sha256: {digest}\n".encode())
    return digest


class FixtureServer:
    """Route table of ``(method, path) -> spec``; records every request.

    A spec is ``bytes`` (200 JSON) or a dict with ``status``, ``body``,
    ``headers``, ``hang`` (block until released), ``drop`` (close without
    replying) or ``partial`` (promise more bytes than sent).
    """

    def __init__(self, routes):
        self.routes = dict(routes)
        self.requests: list[dict] = []
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": body,
                    }
                )
                spec = outer.routes.get((self.command, self.path))
                if spec is None:
                    spec = {"status": 404, "body": b"{}"}
                if isinstance(spec, bytes):
                    spec = {"body": spec}
                if spec.get("hang"):
                    outer.release.wait(30)
                    return
                if spec.get("drop"):
                    self.connection.close()
                    return
                payload = spec.get("body", b"")
                self.send_response(spec.get("status", 200))
                for key, value in spec.get("headers", {}).items():
                    self.send_header(key, value)
                self.send_header(
                    "Content-Length",
                    str(len(payload) + (1000 if spec.get("partial") else 0)),
                )
                self.end_headers()
                try:
                    self.wfile.write(payload)
                    self.wfile.flush()
                except OSError:
                    pass

            do_GET = do_POST = _serve  # noqa: N815

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)
