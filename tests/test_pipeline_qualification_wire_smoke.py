"""Actual Python framer calls, bounded synthetic PCM, no native qualification."""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.abc
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification import EvidenceError, digest
from benchmarks._pipeline_qualification import wire_smoke as smoke
from benchmarks._pipeline_qualification import wire_surface as surface
from tests.helpers import suite_test_files


def quiet(spec, **kwargs):
    return smoke.probe(spec, progress=lambda _: None, **kwargs)


def rebind(spec):
    spec["spec_digest"] = digest({k: v for k, v in spec.items() if k != "spec_digest"})
    return spec


def wire_root(tmp_path, edits=None):
    """Copy wire sources, fixtures and the expected surface into a temp root."""
    edits = edits or {}
    for name in smoke.SOURCE_FILES:
        text = (smoke.ROOT / name).read_text(encoding="utf-8")
        for old, new in edits.get(name, ()):
            assert old in text
            text = text.replace(old, new)
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    shutil.copytree(
        smoke.ROOT / "tests/fixtures/bridge", tmp_path / "tests/fixtures/bridge"
    )
    expected = tmp_path / surface.SURFACE_PATH
    expected.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(smoke.ROOT / surface.SURFACE_PATH, expected)
    return tmp_path


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("frames", [0, 1, 8192, 16384, 16385])
def test_geometry_and_boundaries(channels, frames):
    spec = smoke.synthetic_fixture(frames, channels=channels)
    result = quiet(spec)
    assert result["harness_stage_a_status"] == "COMPLETE"
    assert result["finished"] is True
    assert result["processed_frames"] == frames
    assert result["reconstructed_pcm_digest"] == spec["pcm_digest"]
    assert result["remaining_ordered_page_ids"] == []
    assert result["status"] == result["runtime_qualification_status"] == "UNQUALIFIED"
    assert result["native_scheduled_frame_proof"] == "unavailable"
    assert len(result["missing_gates"]) == 10
    if not frames:
        assert spec["excerpt"] is spec["clock"] is None
        assert result["processed_pages"] == []


def test_maximum_stereo_roundtrip_and_real_function_identity(monkeypatch):
    spec = smoke.synthetic_fixture(30 * 48000)
    framing, identity = smoke.load_framer()
    assert identity["source_hashes"] == smoke.source_hashes()
    assert identity["session_defaults_reader"] == "loaded, never invoked"
    assert set(identity["dependency_identities"]) == {
        "scarecrow/meeting_types.py",
        "scarecrow/mic_speaker_defaults.py",
        "scarecrow/runtime_commands.py",
        "scarecrow/recording_document_wire.py",
    }
    assert framing.encode_frame.__module__ == "_task32_prep_framing"
    filename = str(smoke.ROOT / "scarecrow/native_bridge/framing.py")
    assert framing.encode_frame.__code__.co_filename == filename
    assert framing.decode_frame.__code__.co_filename == filename
    encode, decode = framing.encode_frame, framing.decode_frame
    calls = []

    def spy_encode(page):
        encoded = encode(page)
        assert len(encoded) < 262144
        assert 0 < page["byte_count"] <= 65536
        calls.append(("encode", page["cursor"]))
        return encoded

    def spy_decode(data):
        page = decode(data)
        calls.append(("decode", page["cursor"]))
        return page

    monkeypatch.setattr(framing, "encode_frame", spy_encode)
    monkeypatch.setattr(framing, "decode_frame", spy_decode)
    monkeypatch.setattr(smoke, "load_framer", lambda: (framing, identity))
    result = quiet(spec)
    assert result["harness_stage_a_status"] == "COMPLETE"
    assert len(result["processed_pages"]) == 176
    assert result["processed_frames"] == 1440000
    assert len(calls) == 352
    reconstructed = b"".join(
        base64.b64decode(p["payload_base64"], validate=True) for p in spec["pages"]
    )
    assert len(reconstructed) == 11520000
    assert (
        hashlib.sha256(reconstructed).hexdigest() == result["reconstructed_pcm_digest"]
    )
    for index in range(176):
        assert calls[2 * index : 2 * index + 2] == [
            ("encode", index),
            ("decode", index),
        ]


@pytest.mark.parametrize(
    "args",
    [
        {"sample_count": -1},
        {"sample_count": True},
        {"sample_count": 1440001},
        {"sample_count": float("nan")},
        {"sample_rate": 0},
        {"sample_rate": 48001},
        {"sample_rate": True},
        {"channels": 3},
        {"channels": True},
        {"page_bytes": 65544},
        {"page_bytes": 7},
        {"page_bytes": 0},
    ],
)
def test_limits_before_allocation(args, monkeypatch):
    def forbidden(*_):
        raise AssertionError("allocated before validation")

    monkeypatch.setattr(smoke, "_pcm", forbidden)
    with pytest.raises(EvidenceError):
        smoke.synthetic_fixture(**args)


def test_strict_encoded_cap_and_actual_framer_cap():
    framing, _ = smoke.load_framer()
    # {"x":""} plus newline consumes nine bytes; actual framer permits equality.
    assert len(framing.encode_frame({"x": "x" * (262144 - 9)})) == 262144
    with pytest.raises(framing.BridgeProtocolError):
        framing.encode_frame({"x": "x" * (262144 - 8)})
    with pytest.raises(framing.BridgeProtocolError):
        framing.decode_frame(b" " * 262145)
    spec = smoke.synthetic_fixture(1)
    page = spec["pages"][0]
    page["extra"] = ""
    overhead = len(framing.encode_frame(page))
    page["extra"] = "x" * (262144 - overhead)
    result = quiet(rebind(spec))
    # Bind the excerpt metadata too, so rejection proves encoded cap specifically.
    spec["excerpt"]["pages"][0]["extra"] = page["extra"]
    spec["excerpt"]["excerpt_digest"] = digest(
        {k: v for k, v in spec["excerpt"].items() if k != "excerpt_digest"}
    )
    result = quiet(rebind(spec))
    assert result["harness_stage_a_status"] == "REJECTED"
    assert result["reason"] == "strict encoded frame cap"
    assert result["processed_pages"] == []


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "duplicate",
        "reorder",
        "cursor",
        "offset",
        "artifact",
        "digest",
        "page_digest",
        "total",
        "rate",
        "channel",
        "format",
        "raw",
        "base64",
        "corrupt",
        "stale",
        "nonfinite",
        "empty_membership",
    ],
)
def test_rejects_invalid_evidence(change):
    spec = smoke.synthetic_fixture(20000)
    page = spec["pages"][0]
    if change == "missing":
        spec["pages"].pop()
    elif change == "duplicate":
        spec["pages"].append(copy.deepcopy(page))
    elif change == "reorder":
        spec["pages"].reverse()
    elif change in ("cursor", "offset"):
        page[change] += 1
    elif change == "artifact":
        page["artifact_id"] = "other"
    elif change in ("digest", "page_digest"):
        page["pcm_digest" if change == "digest" else change] = "0" * 64
    elif change in ("total", "rate", "channel", "format", "raw"):
        key = {
            "total": "total_bytes",
            "rate": "sample_rate",
            "channel": "channels",
            "format": "pcm_format",
            "raw": "byte_count",
        }[change]
        page[key] = "bad" if change == "format" else page[key] + 1
    elif change == "base64":
        page["payload_base64"] = "!" * len(page["payload_base64"])
    elif change == "corrupt":
        raw = bytearray(base64.b64decode(page["payload_base64"]))
        raw[0] ^= 1
        page["payload_base64"] = base64.b64encode(raw).decode()
    elif change == "nonfinite":
        page["extra"] = float("inf")
    elif change == "empty_membership":
        spec = smoke.synthetic_fixture(0)
        spec["excerpt"] = {"membership": "fabricated"}
    elif change == "stale":
        spec["snapshot"]["revision"] = "changed"
    if change not in ("stale", "nonfinite"):
        rebind(spec)
    result = quiet(spec)
    assert result["harness_stage_a_status"] == "REJECTED"
    assert result["finished"] is False
    assert result["status"] == "UNQUALIFIED"


def test_corruption_after_valid_page_preserves_partial_evidence():
    spec = smoke.synthetic_fixture(20000)
    spec["pages"][1]["payload_base64"] = "!"
    result = quiet(rebind(spec))
    assert result["harness_stage_a_status"] == "REJECTED"
    assert len(result["processed_pages"]) == 1
    assert result["processed_frames"] == 8192
    assert result["remaining_ordered_page_ids"] == [
        "synthetic-page:1",
        "synthetic-page:2",
    ]
    assert not result["finished"]
    assert "reconstructed_pcm_digest" not in result


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_partial_stop(stop):
    spec = smoke.synthetic_fixture(20000)
    count = 0

    def advance():
        nonlocal count
        count += 1
        return count >= 2 if stop == "cancel" else count - 1

    kwargs = (
        {"cancel": advance}
        if stop == "cancel"
        else {"monotonic": advance, "deadline_seconds": 2}
    )
    result = quiet(spec, **kwargs)
    assert result["harness_stage_a_status"] == "INCOMPLETE"
    assert result["processed_frames"] == 8192
    assert len(result["processed_pages"]) == 1
    assert result["remaining_ordered_page_ids"] == [
        "synthetic-page:1",
        "synthetic-page:2",
    ]
    assert not result["finished"]
    assert "reconstructed_pcm_digest" not in result


class ImportGuard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        denied = (
            "scarecrow.native_bridge",
            "scarecrow.capture",
            "scarecrow.session",
            "scarecrow.speaker_library",
            "torch",
            "mlx",
            "numpy",
            "sounddevice",
            "soundfile",
            "requests",
            "speech_stack",
        )
        assert not any(fullname == n or fullname.startswith(n + ".") for n in denied)
        return None


def test_hermetic_loader_and_no_writes(monkeypatch):
    spec = smoke.synthetic_fixture(16385)
    environment, paths, modules = dict(os.environ), list(sys.path), dict(sys.modules)
    guard = ImportGuard()

    def forbidden(*args, **kwargs):
        raise AssertionError("forbidden side effect")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(Path, "write_text", forbidden)
    monkeypatch.setattr(Path, "write_bytes", forbidden)
    original_open = Path.open
    reads = []

    def guarded_open(path, mode="r", *args, **kwargs):
        assert mode in ("r", "rb")
        assert path.resolve().is_relative_to(smoke.ROOT)
        reads.append(path.resolve())
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    sys.meta_path.insert(0, guard)
    try:
        result = quiet(spec)
    finally:
        sys.meta_path.remove(guard)
    assert result["harness_stage_a_status"] == "COMPLETE"
    assert dict(os.environ) == environment
    assert sys.path == paths
    for name in (
        "scarecrow",
        "scarecrow.meeting_types",
        "scarecrow.mic_speaker_defaults",
        "scarecrow.runtime_commands",
        "scarecrow.recording_document_wire",
        "scarecrow.runtime_protocol",
        "_task32_prep_framing",
    ):
        assert sys.modules.get(name) is modules.get(name)
    assert "scarecrow.native_bridge" not in set(sys.modules) - modules.keys()
    assert result["owned_children"] == []
    assert reads


def test_helper_dependencies_use_verified_sources_without_session_io(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("session defaults reader must not run")

    monkeypatch.setattr(os, "open", forbidden)
    framing, identity = smoke.load_framer()
    assert framing.encode_frame.__code__.co_filename == str(
        smoke.ROOT / "scarecrow/native_bridge/framing.py"
    )
    hashes = smoke.source_hashes()
    for source, dependency in identity["dependency_identities"].items():
        assert dependency == {
            "filename": str(smoke.ROOT / source),
            "sha256": hashes[source],
        }


def test_progress_and_failed_exception_preserve_partial(monkeypatch):
    spec = smoke.synthetic_fixture(20000)
    framing, identity = smoke.load_framer()
    original = framing.encode_frame

    def fail_second(page):
        if page["cursor"] == 1:
            raise RuntimeError("synthetic failure")
        return original(page)

    monkeypatch.setattr(framing, "encode_frame", fail_second)
    monkeypatch.setattr(smoke, "load_framer", lambda: (framing, identity))
    updates = []
    result = smoke.probe(spec, progress=updates.append)
    assert result["harness_stage_a_status"] == "FAILED"
    assert len(result["processed_pages"]) == 1
    assert len(result["remaining_ordered_page_ids"]) == 2
    assert len(updates) == 3
    assert result["receipt_digest"] == digest(
        {k: v for k, v in result.items() if k != "receipt_digest"}
    )


@pytest.mark.parametrize("source", smoke.SOURCE_FILES)
def test_comment_only_source_edit_passes(source, tmp_path, monkeypatch):
    root = wire_root(tmp_path)
    path = root / source
    path.write_text(
        path.read_text(encoding="utf-8") + "\n# comment-only edit\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(smoke, "ROOT", root)
    monkeypatch.setattr(smoke, "FROZEN_HASHES", {})
    result = quiet(smoke.synthetic_fixture(1))
    assert result["harness_stage_a_status"] == "COMPLETE"
    assert result["loader_identity"]["source_hashes"] == smoke.source_hashes()
    assert result["loader_identity"]["source_hashes"] != surface.source_hashes()


@pytest.mark.parametrize(
    "source,edits",
    [
        (
            "scarecrow/native_bridge/framing.py",
            (("MAX_FRAME_BYTES = 256 * 1024", "MAX_FRAME_BYTES = 256 * 1024 - 1"),),
        ),
        (
            "scarecrow/runtime_commands.py",
            (('START = "start"', 'START = "begin"'),),
        ),
    ],
)
def test_wire_surface_change_rejected(source, edits, tmp_path, monkeypatch):
    root = wire_root(tmp_path, {source: edits})
    monkeypatch.setattr(smoke, "ROOT", root)
    monkeypatch.setattr(smoke, "FROZEN_HASHES", {})
    result = quiet(smoke.synthetic_fixture(1))
    assert result["harness_stage_a_status"] == "REJECTED"
    assert result["reason"] == "wire surface drift"
    assert result["status"] == result["runtime_qualification_status"] == "UNQUALIFIED"
    assert not result["finished"]
    assert result["processed_pages"] == []


@pytest.mark.parametrize("source", smoke.SOURCE_FILES)
@pytest.mark.parametrize("fault", ["missing", "compile_drift"])
def test_source_bytes_fail_closed_during_loading(source, fault, monkeypatch):
    original = Path.read_bytes
    reads = 0

    def changed(path):
        nonlocal reads
        if path == smoke.ROOT / source:
            reads += 1
            if fault == "missing":
                raise FileNotFoundError(source)
            if reads > 1:
                return b"raise AssertionError('unbound source executed')\n"
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", changed)
    names = (
        "scarecrow",
        "scarecrow.meeting_types",
        "scarecrow.mic_speaker_defaults",
        "scarecrow.runtime_commands",
        "scarecrow.recording_document_wire",
        "scarecrow.runtime_protocol",
        "_task32_prep_framing",
    )
    previous = {name: sys.modules.get(name) for name in names}
    result = quiet(smoke.synthetic_fixture(1))
    assert result["harness_stage_a_status"] == (
        "FAILED" if fault == "missing" else "REJECTED"
    )
    assert result["reason"] == (
        f"FileNotFoundError: {source}"
        if fault == "missing"
        else "source changed during loading"
    )
    assert all(sys.modules.get(name) is previous[name] for name in names)
    assert not result["finished"]
    assert result["processed_pages"] == []
    assert "loader_identity" not in result
    assert result["status"] == result["runtime_qualification_status"] == "UNQUALIFIED"


def test_wire_surface_regenerate_entry_point(tmp_path, monkeypatch):
    root = wire_root(tmp_path)
    expected = root / surface.SURFACE_PATH
    expected.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(surface, "ROOT", root)
    monkeypatch.setattr(smoke, "ROOT", root)
    monkeypatch.setattr(smoke, "FROZEN_HASHES", {})
    assert surface.main(["--write"]) == 0
    written = json.loads(expected.read_text(encoding="utf-8"))
    assert written["version"] == surface.SURFACE_VERSION
    result = quiet(smoke.synthetic_fixture(1))
    assert result["harness_stage_a_status"] == "COMPLETE"


def test_runner_registration_is_unique():
    entries = list(suite_test_files())
    assert len(entries) == len(set(entries))
    for name in ("wire_smoke", "schedule"):
        assert entries.count(f"tests/test_pipeline_qualification_{name}.py") == 1


def test_tiny_pages_bounded_before_allocation(monkeypatch):
    def forbidden(*_):
        raise AssertionError("allocated before page-count limit")

    monkeypatch.setattr(smoke, "_pcm", forbidden)
    with pytest.raises(EvidenceError, match="page count budget"):
        smoke.synthetic_fixture(1440000, page_bytes=8)


def test_deadline_after_final_page_never_claims_finished():
    ticks = iter([0, 0, 2])
    result = quiet(
        smoke.synthetic_fixture(1), deadline_seconds=1, monotonic=lambda: next(ticks)
    )
    assert result["harness_stage_a_status"] == "INCOMPLETE"
    assert result["processed_frames"] == 1
    assert result["remaining_ordered_page_ids"] == []
    assert not result["finished"]
    assert "reconstructed_pcm_digest" not in result


def test_flushed_stderr_progress(capsys):
    result = smoke.probe(smoke.synthetic_fixture(1))
    assert result["harness_stage_a_status"] == "COMPLETE"
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 3
    assert '"processed_frames": 1' in lines[-1]


def test_progress_failure_returns_partial_receipt():
    calls = 0

    def fail(update):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("callback unavailable")

    result = smoke.probe(smoke.synthetic_fixture(20000), progress=fail)
    assert result["harness_stage_a_status"] == "FAILED"
    assert result["processed_frames"] == 8192
    assert len(result["remaining_ordered_page_ids"]) == 2
    assert not result["finished"]


def test_wire_surface_passes_the_sensitive_content_gate():
    """Protocol names are values, so the export-shaped key heuristic stays quiet."""
    sys.path.insert(0, str(smoke.ROOT / "scripts"))
    import check_sensitive_content as gate

    surface = smoke.ROOT / "benchmarks/_pipeline_qualification/wire_surface.json"
    assert gate._sensitive_json_keys(surface.read_bytes()) == set()
