"""Owned loopback-only llama-server runtime for models unsupported by bindings."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

MIN_SERVER_VERSION = (1, 1, 1)
MODEL_ALIAS = "scarecrow-qwen4-35b"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def resolve_server_binary() -> Path:
    """Find only an explicit, packaged, or known local llama.cpp executable."""
    candidates = []
    configured = os.environ.get("SCARECROW_LLAMA_SERVER")
    if configured:
        candidates.append(Path(os.path.expanduser(configured)))
    candidates.append(
        Path(__file__).resolve().parents[2] / "resources" / "bin" / "llama-server"
    )
    found = shutil.which("llama-server")
    if found:
        candidates.append(Path(found))
    candidates.append(
        Path.home() / "Documents/Projects/LLM/.build/llama.cpp/build/bin/llama-server"
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise FileNotFoundError(
        "Qwen4 needs llama-server 1.1.1 or newer. Bundle it at "
        "resources/bin/llama-server or set SCARECROW_LLAMA_SERVER to its path; "
        "Scarecrow will not download a runtime."
    )


def _server_version(binary: Path) -> tuple[int, int, int]:
    """Require the llama.cpp release that introduced Qwen4 support."""
    try:
        result = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Could not check the local llama-server version") from exc
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", result.stdout + result.stderr)
    version = tuple(map(int, match.groups())) if match else None
    if result.returncode != 0 or version is None or version < MIN_SERVER_VERSION:
        raise RuntimeError(
            "Qwen4 needs llama-server 1.1.1 or newer; update the packaged or "
            "configured llama.cpp runtime."
        )
    return version


def _free_loopback_port() -> int:
    """Choose a loopback port; readiness also authenticates the owned server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


class LlamaServerBackend:
    """Supervise one Qwen4 server and call only its authenticated loopback API."""

    def __init__(
        self,
        model_path: Path | str,
        context_size: int,
        *,
        binary_resolver=resolve_server_binary,
        process_factory=subprocess.Popen,
        request_timeout: float = 120.0,
        startup_timeout: float = 120.0,
    ) -> None:
        if type(context_size) is not int or not 0 < context_size <= 524288:
            raise ValueError("Invalid llama-server context size")
        if not Path(model_path).is_absolute():
            raise ValueError("An absolute Qwen4 model path is required")
        self.model_path = Path(model_path)
        self.context_size = context_size
        self._binary_resolver = binary_resolver
        self._process_factory = process_factory
        self._request_timeout = request_timeout
        self._startup_timeout = startup_timeout
        self._process: subprocess.Popen | None = None
        self._base_url: str | None = None
        self._api_key: str | None = None

    def load(self) -> None:
        """Start and authenticate a private server for the exact local model."""
        if self._process is not None:
            raise RuntimeError("Qwen4 server is already loaded")
        binary = self._binary_resolver()
        _server_version(binary)
        port = _free_loopback_port()
        api_key = secrets.token_urlsafe(32)
        command = [
            str(binary),
            "--model",
            str(self.model_path),
            "--alias",
            MODEL_ALIAS,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--ctx-size",
            str(self.context_size),
            "--n-gpu-layers",
            "all",
            "--flash-attn",
            "on",
            "--threads",
            "2",
            # A zero min_p is omitted from journaled calls; match it on the server.
            "--min-p",
            "0",
            "--parallel",
            "1",
            "--jinja",
            "--chat-template-kwargs",
            '{"enable_thinking":false}',
            "--reasoning-budget",
            "0",
            "--no-ui",
            "--log-disable",
        ]
        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(Path.home()),
            "LLAMA_API_KEY": api_key,
        }
        self._process = self._process_factory(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
            close_fds=True,
        )
        self._base_url = f"http://127.0.0.1:{port}"
        self._api_key = api_key
        deadline = time.monotonic() + self._startup_timeout
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                self.close()
                raise RuntimeError(
                    "The local llama-server exited while loading Qwen4. Check "
                    "the runtime, model files, and available memory."
                )
            try:
                self._verify_server_identity()
                return
            except (OSError, RuntimeError, ValueError):
                time.sleep(0.1)
        self.close()
        raise TimeoutError("The local llama-server did not finish loading Qwen4")

    def _request(self, endpoint: str, payload: dict | None = None, *, key=True):
        if self._base_url is None:
            raise RuntimeError("Qwen4 server is not loaded")
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key and self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(
            f"{self._base_url}{endpoint}", data=data, headers=headers
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._request_timeout
            ) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise RuntimeError("Qwen4 response exceeded capacity")
                return response.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except (OSError, TimeoutError, ValueError) as exc:
            raise RuntimeError("Local Qwen4 server request failed") from exc

    def _verify_server_identity(self) -> None:
        """Reject port collisions, unauthenticated listeners, and wrong models."""
        unauth_status, _ = self._request("/v1/models", key=False)
        if unauth_status != 401:
            raise RuntimeError("Local Qwen4 server did not require authentication")
        status, response = self._request("/v1/models")
        models = response.get("data") if isinstance(response, dict) else None
        if (
            status != 200
            or not isinstance(models, list)
            or not any(
                isinstance(model, dict) and model.get("id") == MODEL_ALIAS
                for model in models
            )
        ):
            raise RuntimeError("Local server identity did not match Qwen4")

    def create_chat_completion(self, **kwargs) -> dict:
        """Send one local completion without logging prompt or response text."""
        if self._process is None or self._process.poll() is not None:
            raise RuntimeError("Local Qwen4 server is not running")
        request = {"model": MODEL_ALIAS, **kwargs}
        status, response = self._request("/v1/chat/completions", request)
        if status != 200 or not isinstance(response, dict):
            raise RuntimeError("Local Qwen4 completion failed")
        return response

    def validate_json_schema(self, schema: dict) -> bool:
        """Check the server's grammar path using a one-token synthetic prompt."""
        if not isinstance(schema, dict):
            return False
        status, _ = self._request(
            "/completion",
            {
                "prompt": "",
                "n_predict": 1,
                "json_schema": schema,
                "temperature": 0,
                "cache_prompt": False,
            },
        )
        return status == 200

    def close(self) -> None:
        """Stop and reap the owned server process without surfacing its output."""
        process, self._process = self._process, None
        self._base_url = None
        self._api_key = None
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
