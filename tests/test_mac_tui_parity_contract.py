import ast
from pathlib import Path

from tests.helpers import suite_test_files
from tests.mac_source import mac_source
from tests.python_source import function_sources, module_text

ROOT = Path(__file__).resolve().parents[1]


def test_mac_parity_surface_and_recovery_contract_is_present() -> None:
    app = mac_source()
    bridge = (ROOT / "native/ScarecrowMac/ScarecrowBridgeClient.swift").read_text(
        encoding="utf-8"
    )
    wire_types = (
        ROOT / "native/ScarecrowMac/Models/ScarecrowBridgeWireTypes.swift"
    ).read_text(encoding="utf-8")
    for command in (
        "input_devices",
        "switch_input",
        "mute",
        "gain",
        "flush",
        "stop_without_summary",
        "speaker_recall",
    ):
        assert f'"{command}"' in app
    for command in ("stop_without_summary", "speaker_recall"):
        assert f'"{command}"' in bridge or f'"{command}"' in wire_types
    for artifact in ("transcript.jsonl", "summary.md", "summary.html", "summary.pdf"):
        assert f'"{artifact}"' in app
    assert "unsupportedCapabilityMessage" in app
    assert "recoverProcessing" in app
    assert "typedPayload" in wire_types or "typedPayload" in bridge


def test_stop_finalization_and_native_timeout_preserve_bridge_heartbeat() -> None:
    python_bridge = module_text("scarecrow/native_bridge")
    mac_bridge = (ROOT / "native/ScarecrowMac/ScarecrowBridgeClient.swift").read_text(
        encoding="utf-8"
    )
    assert "target=self._finalize_stop" in python_bridge
    assert "daemon=True" in python_bridge
    assert "if response.ok and queued:" in python_bridge
    assert 'case "stop", "stop_without_summary":' in mac_bridge
    assert "durableCloseResponseTimeout" in mac_bridge


def test_processing_controls_are_persistent_across_processing_and_review_ui() -> None:
    app = mac_source()
    from scarecrow.runtime_protocol import PROCESSING_CONTROL_FILENAME, CommandName

    wrapper = ast.parse(
        function_sources("scarecrow/pipeline", "run_native_post_session_pipeline")[0]
    )
    for command in ("skip_processing", "discard_processing"):
        assert f'"{command}"' in app
        assert CommandName(command).value == command
    assert 'accessibilityIdentifier("skip-processing")' in app
    assert 'accessibilityIdentifier("discard-processing")' in app
    assert "model.runtimeState == .processing" in app
    assert PROCESSING_CONTROL_FILENAME == ".native-processing-control.json"
    imported = {
        (node.module, alias.name, alias.asname or alias.name)
        for node in ast.walk(wrapper)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert (
        "scarecrow.native_runtime.summary_versions",
        "run_native_pipeline",
        "run_native_pipeline",
    ) in imported
    assert (
        "scarecrow.legacy_summary.native_pipeline",
        "run_native_post_session_pipeline",
        "legacy_run",
    ) in imported
    calls = [node for node in ast.walk(wrapper) if isinstance(node, ast.Call)]
    qualified = next(
        node
        for node in calls
        if isinstance(node.func, ast.Name) and node.func.id == "run_native_pipeline"
    )
    assert any(
        keyword.arg is None
        and isinstance(keyword.value, ast.Name)
        and keyword.value.id == "kwargs"
        for keyword in qualified.keywords
    )
    legacy = next(
        node
        for node in calls
        if isinstance(node.func, ast.Name) and node.func.id == "legacy_run"
    )
    forwarded = next(
        keyword.value for keyword in legacy.keywords if keyword.arg is None
    )
    assert isinstance(forwarded, ast.DictComp)
    assert any(
        isinstance(node, ast.Constant) and node.value == "processing_control"
        for node in ast.walk(forwarded)
    )
    assert any(
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "kwargs"
        for node in ast.walk(forwarded)
    )
    for module, entry in (
        ("scarecrow/native_runtime/summary_versions", "run_native_pipeline"),
        (
            "scarecrow/legacy_summary/native_pipeline",
            "run_native_post_session_pipeline",
        ),
    ):
        pipeline = ast.parse(function_sources(module, entry)[0])
        if entry == "run_native_pipeline":
            assert any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_run_native_pipeline"
                for node in ast.walk(pipeline)
            )
            pipeline = ast.parse(function_sources(module, "_run_native_pipeline")[0])
        functions = {
            node.name: node
            for node in ast.walk(pipeline)
            if isinstance(node, ast.FunctionDef)
        }
        control = functions["check_processing_control"]
        assert any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "processing_control"
            for node in ast.walk(control)
        ), module
        assert any(
            isinstance(node, ast.Raise)
            and isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name)
            and node.exc.func.id == "NativePipelineControlRequestedError"
            for node in ast.walk(control)
        ), module
        actions = next(
            node.test.comparators[0]
            for node in ast.walk(control)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "action"
        )
        assert isinstance(actions, ast.Set)
        expected_actions = {"skip", "discard"}
        if entry == "run_native_pipeline":
            expected_actions.add("hold")
        assert {node.value for node in actions.elts} == expected_actions, module
        for name, effect in (
            ("controlled_request_decision", "request_decision"),
            ("resumable_diarize", "diarize"),
            ("resumable_speaker_review", "speaker_review"),
            ("resumable_summarize", "summarize"),
            ("resumable_review", "review"),
        ):
            guards = [
                node
                for node in ast.walk(functions[name])
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "check_processing_control"
            ]
            assert len(guards) >= 2, (
                f"{module}:{name} must guard stage/decision entry and exit"
            )
            stage = next(
                node
                for node in ast.walk(functions[name])
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == effect
            )
            assert (
                min(node.lineno for node in guards)
                < stage.lineno
                < max(node.lineno for node in guards)
            ), (module, name)
        direct_guards = [
            node
            for node in pipeline.body[0].body
            if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "check_processing_control"
        ]
        assert len(direct_guards) >= 2, (
            f"{module} must guard the ordered runner entry and exit"
        )
        runner = next(
            node
            for node in ast.walk(pipeline)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_post_session_pipeline"
        )
        assert (
            min(node.lineno for node in direct_guards)
            < runner.lineno
            < max(node.lineno for node in direct_guards)
        ), module


def test_canonical_runner_registers_both_new_python_files() -> None:
    gate = suite_test_files()
    assert "tests/test_mac_tui_parity_contract.py" in gate
    assert "tests/test_mac_tui_parity_receipt.py" in gate


def test_receipt_checker_binds_the_candidate_executable_bytes() -> None:
    checker = (ROOT / "scripts/check_mac_tui_parity_receipt.py").read_text(
        encoding="utf-8"
    )
    assert '"candidate_executable_path"' in checker
    assert '"candidate_executable_sha256"' in checker
    assert "resolve(strict=True)" in checker
    assert "executable_sha256(canonical)" in checker
