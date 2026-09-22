"""Task 1.4b — static guard: every recorder-touching ON-LOOP callback must
early-out on ``_capture_busy``.

This is a pure AST scan of ``scarecrow/app.py`` — it never imports or
instantiates ``ScarecrowApp``. It complements (does not replace) the
runtime INV-3 gate in ``test_app_shutdown.py``, which drives the off-loop
teardown OWNERS (``_switch_input_device``, ``_finalize_rotation``,
``_sync_audio_devices_if_stale``, ``_execute_discard_quit``, and — since the
2026-08-01 TUI-freeze fix — ``_check_device_loss``) and proves their
blocking bodies run off the event loop.

Those owners take ownership of ``_capture_busy`` themselves (guard,
then set it ``True``, then dispatch via ``_run_teardown_off_loop``) and are
out of scope here — "helper-mediated paths ... covered elsewhere at
runtime". This test instead covers the CONSUMERS: on-loop callbacks that
touch the executor's ``resource_view.mic``/``resource_view.system`` handles
(never dispatching off loop) and therefore must defer to an in-progress
rotation rather than racing its blocking ``.stop()``/rebuild.

Scope is derived, not just asserted: a method is in-scope when it (a) is an
``action_*`` method or one of the named helpers, (b) references
``self._runtime_capture.resource_view.mic`` or ``.system``, and (c) never calls
``self._run_teardown_off_loop(...)`` itself. The discovered set is then
cross-checked against a hardcoded expectation so a silent scope drift
(e.g. someone renaming a method so it no longer matches) fails loudly
instead of quietly shrinking the coverage.
"""

from __future__ import annotations

import ast
from pathlib import Path

APP_PY = Path(__file__).resolve().parent.parent / "scarecrow" / "app.py"

RECORDER_ATTRS = {"mic", "system"}
NAMED_HELPERS = {"_check_device_loss", "_handle_flush", "_on_vad_poll"}

# Documents the scope this test enforces. Cross-checked against the
# dynamically-derived set below — if this drifts from reality the test
# fails with a diff rather than silently covering less than intended.
# Capture ownership moved behind CaptureExecutor.resource_view. Keep the
# derived guard fail-closed if direct app-owned callbacks return.
EXPECTED_SCOPED_METHODS = {"_handle_flush", "action_mute_mic", "action_mute_sys"}


def _is_resource_view_attr(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "resource_view"
        and isinstance(node.value.value, ast.Attribute)
        and node.value.value.attr == "_runtime_capture"
        and isinstance(node.value.value.value, ast.Name)
        and node.value.value.value.id == "self"
    )


def _touches_recorder(func: ast.AST) -> bool:
    return any(
        _is_resource_view_attr(n, attr)
        for n in ast.walk(func)
        for attr in RECORDER_ATTRS
    )


def _calls_off_loop_dispatch(func: ast.AST) -> bool:
    for n in ast.walk(func):
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "_run_teardown_off_loop"
        ):
            return True
    return False


def _is_bare_capture_busy_check(test: ast.AST) -> bool:
    """``if self._capture_busy:`` — the plain early-return guard shape."""
    return (
        isinstance(test, ast.Attribute)
        and test.attr == "_capture_busy"
        and isinstance(test.value, ast.Name)
        and test.value.id == "self"
    )


def _is_and_not_capture_busy_check(test: ast.AST) -> bool:
    """``if <cond> and not self._capture_busy:`` — _on_vad_poll's shape.

    It doesn't early-return (the function always refreshes the buffer-age
    display afterward); instead the recorder-draining branch itself is
    gated on rotation not being in progress.
    """
    return (
        isinstance(test, ast.BoolOp)
        and isinstance(test.op, ast.And)
        and any(
            isinstance(v, ast.UnaryOp)
            and isinstance(v.op, ast.Not)
            and _is_bare_capture_busy_check(v.operand)
            for v in test.values
        )
    )


def _contains_return(body: list[ast.stmt]) -> bool:
    return any(isinstance(n, ast.Return) for stmt in body for n in ast.walk(stmt))


def _has_capture_busy_guard(func: ast.AST) -> bool:
    """True if ``func`` contains an if-statement that gates on
    ``self._capture_busy`` — either a bare early-return guard, or a
    boolean condition that excludes the recorder-touching branch while
    rotation is pending.
    """
    for n in ast.walk(func):
        if not isinstance(n, ast.If):
            continue
        if _is_bare_capture_busy_check(n.test) and _contains_return(n.body):
            return True
        if _is_and_not_capture_busy_check(n.test):
            return True
    return False


def _load_scarecrow_app_class(tree: ast.Module) -> ast.ClassDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ScarecrowApp":
            return node
    raise AssertionError("class ScarecrowApp not found in scarecrow/app.py")


def _find_scoped_methods(
    class_node: ast.ClassDef,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Recorder-touching, on-loop (non-off-loop-dispatching) callbacks."""
    scoped: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for item in class_node.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not (item.name.startswith("action_") or item.name in NAMED_HELPERS):
            continue
        if _touches_recorder(item) and not _calls_off_loop_dispatch(item):
            scoped[item.name] = item
    return scoped


def test_scoped_method_set_matches_expected() -> None:
    """Guards against silent scope drift in this test itself.

    If a new recorder-touching, on-loop action method is added (or an
    existing one starts/stops dispatching off-loop), this fails first with
    a clear diff, prompting an explicit update to
    ``EXPECTED_SCOPED_METHODS`` rather than the guard assertion below
    silently covering a different set than intended.
    """
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"), filename=str(APP_PY))
    class_node = _load_scarecrow_app_class(tree)
    scoped = _find_scoped_methods(class_node)

    assert set(scoped) == EXPECTED_SCOPED_METHODS, (
        "Recorder-touching on-loop callback set has drifted from expectation. "
        f"Found: {sorted(scoped)}; expected: {sorted(EXPECTED_SCOPED_METHODS)}. "
        "Update EXPECTED_SCOPED_METHODS (and the guard coverage below) "
        "deliberately if this is intentional."
    )


def test_every_recorder_touching_on_loop_callback_guards_on_capture_busy() -> None:
    """INV-3 static companion: each in-scope callback must defer to an
    in-progress rotation rather than touching ``resource_view.mic``/
    ``resource_view.system`` while an off-loop teardown owns them.

    Fails if the ``_capture_busy`` guard is removed, or weakened to no
    longer gate the recorder-touching code, from any in-scope method.
    """
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"), filename=str(APP_PY))
    class_node = _load_scarecrow_app_class(tree)
    scoped = _find_scoped_methods(class_node)

    unguarded = sorted(
        name for name, func in scoped.items() if not _has_capture_busy_guard(func)
    )
    assert not unguarded, (
        f"Method(s) {unguarded} touch resource_view.mic/system on the "
        "event loop without an `if self._capture_busy:` guard (or, for "
        "_on_vad_poll's shape, a `... and not self._capture_busy:` "
        "condition gating the recorder-touching branch). This races an "
        "in-progress off-loop teardown's blocking .stop()/rebuild — see "
        "INV-3 in scarecrow/app.py's `_run_teardown_off_loop` docstring."
    )
