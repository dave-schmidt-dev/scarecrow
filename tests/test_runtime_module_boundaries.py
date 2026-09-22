"""Structural guards for Phase 2 runtime and batching module boundaries."""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_protocol_and_decision_modules_do_not_import_capture_or_audio() -> None:
    banned = (
        "scarecrow.capture",
        "scarecrow.recorder",
        "scarecrow.sys_audio",
        "sounddevice",
    )
    for relative in ("scarecrow/runtime_protocol.py", "scarecrow/decision_runtime.py"):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert not any(token in source for token in banned), relative


def test_batch_compatibility_surface_is_removed() -> None:
    source = (ROOT / "scarecrow/batching.py").read_text(encoding="utf-8")
    forbidden = {
        "_JOB_COMPATIBILITY_ALLOWLIST",
        "_ensure_executor",
        "_executor",
        "_batch_futures",
        "_batch_meta",
        "_mic_future",
        "_sys_future",
        "_mic_queue",
        "_sys_queue",
    }
    tree = ast.parse(source)
    facade = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "BatchCoordinator"
    )
    members = {
        node.name
        for node in facade.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not forbidden.intersection(members)
    assert "_JOB_COMPATIBILITY_ALLOWLIST" not in source
    assert "ThreadPoolExecutor(" not in source
