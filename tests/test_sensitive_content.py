"""Regression tests for the repository content boundary."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_sensitive_content as gate


def _manifest(path: str, content: bytes) -> dict:
    return {
        "schema_version": 1,
        "status": "synthetic_only",
        "purpose": "test fixture",
        "files": {
            path: {
                "kind": "synthetic",
                "label": "EXPECTED_SPEECH",
                "source": "deterministic_formula",
                "generator": "tests/test_sensitive_content.py",
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        },
    }


def test_sensitive_fixture_paths_are_rejected_without_reading_content() -> None:
    paths = (
        "tests/fixtures/native/live_bridge_frames.jsonl",
        "tests/fixtures/native/session_metrics.jsonl",
        "tests/fixtures/remote/ios_session_start.jsonl",
        "tests/fixtures/recording_transcript.jsonl",
    )
    for path in paths:
        assert gate._check_blob(path, b"opaque fixture bytes", {})


def test_unknown_media_is_denied_by_default() -> None:
    assert gate._check_blob("tests/fixtures/audio/new-capture.wav", b"RIFF", {})
    assert gate._check_blob("benchmarks/demo.mp3", b"audio", {})


@pytest.mark.parametrize(
    "suffix",
    (".pcm", ".raw", ".amr", ".wma", ".avi", ".m4v", ".au", ".aif", ".3gp"),
)
def test_raw_and_common_media_suffixes_are_denied_by_default(suffix: str) -> None:
    assert gate._check_blob(f"exports/capture{suffix}", b"media", {})


def test_textual_raw_snapshots_are_not_classified_as_audio() -> None:
    path = "tests/__snapshots__/test_tui_snapshots/example.raw"
    assert gate._check_blob(path, b"Textual snapshot markup", {}) is None


@pytest.mark.parametrize(
    "path",
    (
        "exports/transcript.txt",
        "exports/session.jsonl",
        "exports/recording.srt",
        "exports/call.vtt",
        "exports/recordings.csv",
    ),
)
def test_sensitive_text_exports_outside_fixtures_are_rejected(path: str) -> None:
    assert gate._check_blob(path, b"private export", {})


def test_json_path_and_payload_checks_avoid_broad_false_positives() -> None:
    assert (
        gate._check_blob("app/sessions/config.json", b'{"enabled": true}', {}) is None
    )
    assert gate._check_blob("app/metadata.json", b'{"transcript": "private"}', {})


def test_manifest_hash_and_synthetic_kind_are_required() -> None:
    path = "scripts/fixtures/audio/synthetic.wav"
    content = b"synthetic media"
    manifest = _manifest(path, content)
    assert gate._check_blob(path, content, manifest["files"]) is None
    assert gate._check_blob(path, b"changed media", manifest["files"])
    manifest["files"][path]["kind"] = "recorded"
    assert gate._check_blob(path, content, manifest["files"])


def test_manifest_rejects_private_origin_markers(tmp_path: Path) -> None:
    path = "scripts/fixtures/audio/synthetic.wav"
    content = b"synthetic media"
    document = _manifest(path, content)
    document["files"][path]["source"] = ".logs/aec-corpus"
    manifest_path = tmp_path / "audio-provenance.json"
    manifest_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(gate.GateError, match="private origin marker"):
        gate._load_manifest(manifest_path.read_bytes())


def test_structured_fixture_requires_exact_registered_synthetic_bytes() -> None:
    path = "tests/fixtures/example/session_contract.json"
    content = b'{"transcript": "Fictional paper crane"}'
    manifest = gate._load_manifest(json.dumps(_manifest(path, content)).encode())
    assert gate._check_blob(path, content, manifest) is None
    assert gate._check_blob(path, content + b" ", manifest)
    assert gate._check_blob(path, content, {})
    assert gate._check_blob("tests/fixtures/other_session.json", content, manifest)
    manifest[path]["kind"] = "recorded"
    assert gate._check_blob(path, content, manifest)


@pytest.mark.parametrize("content", [b"not JSON", b'"scalar"', b"null", b"1"])
def test_registered_structured_fixture_requires_object_or_array(content: bytes) -> None:
    path = "tests/fixtures/session_contract.json"
    manifest = gate._load_manifest(json.dumps(_manifest(path, content)).encode())
    assert gate._check_blob(path, content, manifest)


@pytest.mark.parametrize(
    "path",
    ["exports/session.json", "tests/fixtures/session.jsonl", "tests/session.json"],
)
def test_manifest_does_not_authorize_other_text_exports(path: str) -> None:
    with pytest.raises(gate.GateError, match="unsupported fixture path"):
        gate._load_manifest(json.dumps(_manifest(path, b"{}")).encode())


@pytest.mark.parametrize("origin", [".logs/capture", "personal recording"])
def test_structured_fixture_private_origin_is_denied(origin: str) -> None:
    path = "tests/fixtures/session_contract.json"
    document = _manifest(path, b"{}")
    document["files"][path]["source"] = origin
    with pytest.raises(gate.GateError, match="private origin marker"):
        gate._load_manifest(json.dumps(document).encode())


def _allowlist_document(*patterns: str, keys=(), tokens=()) -> dict:
    document = _manifest("scripts/fixtures/audio/synthetic.wav", b"unused")
    document["json_fixtures"] = {
        "allowlist": [
            {
                "path": pattern,
                "kind": "synthetic",
                "label": "TEST_FRAME",
                "source": "deterministic_formula",
                "generator": "tests/test_sensitive_content.py",
            }
            for pattern in patterns
        ],
        "allowed_sensitive_keys": list(keys),
        "allowed_path_tokens": list(tokens),
    }
    return document


def _allowlist(*patterns: str, keys=(), tokens=()) -> gate.Manifest:
    document = _allowlist_document(*patterns, keys=keys, tokens=tokens)
    return gate._load_manifest(json.dumps(document).encode())


def test_checked_in_json_fixtures_are_allowlisted_not_hash_pinned() -> None:
    root = Path(__file__).resolve().parents[1]
    manifest = gate._load_manifest()
    assert not [path for path in manifest if path.endswith(".json")]
    assert manifest.json_allowlist.matches("tests/fixtures/bridge/hello.json")
    paths = [
        "tests/fixtures/ios_mac_saved_recording.json",
        "tests/fixtures/live_speaker_deltas.json",
        *(
            p.relative_to(root).as_posix()
            for p in (root / "tests/fixtures/bridge").glob("*.json")
        ),
    ]
    for path in paths:
        content = (root / path).read_bytes()
        assert manifest.json_allowlist.matches(path)
        assert gate._check_blob(path, content, manifest) is None
        # Regenerated bytes need no manifest edit.
        assert gate._check_blob(path, content + b"\n", manifest) is None


def test_allowlisted_fixture_with_changed_content_passes_without_a_hash() -> None:
    manifest = _allowlist("tests/fixtures/bridge/*.json")
    path = "tests/fixtures/bridge/frame.json"
    assert gate._check_blob(path, b'{"ok": true}', manifest) is None
    assert gate._check_blob(path, b'{"ok": false, "extra": [1]}', manifest) is None


def test_allowlisted_fixture_with_sensitive_key_fails() -> None:
    manifest = _allowlist("tests/fixtures/bridge/*.json", keys=["session_id"])
    path = "tests/fixtures/bridge/frame.json"
    assert gate._check_blob(path, b'{"session_id": "x"}', manifest) is None
    nested = b'{"exchanges": [{"reply": {"transcript": "private words"}}]}'
    failure = gate._check_blob(path, nested, manifest)
    assert failure and "transcript" in failure
    assert gate._check_blob(path, b'{"session_notes": "x"}', manifest)


def test_allowlisted_fixture_with_sensitive_path_token_fails() -> None:
    manifest = _allowlist("tests/fixtures/bridge/*.json", tokens=["recording"])
    ok = "tests/fixtures/bridge/recording_edit.json"
    assert gate._check_blob(ok, b"{}", manifest) is None
    for name in ("call_dump", "live_session", "transcript_copy", "app_log"):
        path = f"tests/fixtures/bridge/{name}.json"
        assert gate._check_blob(path, b"{}", manifest), name
    assert gate._check_blob(ok, b"{}", _allowlist("tests/fixtures/bridge/*.json"))


@pytest.mark.parametrize("content", [b"not JSON", b'"scalar"', b"null"])
def test_allowlisted_fixture_must_be_json_object_or_array(content: bytes) -> None:
    manifest = _allowlist("tests/fixtures/bridge/*.json")
    assert gate._check_blob("tests/fixtures/bridge/frame.json", content, manifest)


def test_allowlist_does_not_cover_other_paths_or_media() -> None:
    manifest = _allowlist("tests/fixtures/bridge/*.json", "tests/fixtures/named.json")
    allow = manifest.json_allowlist
    assert allow.matches("tests/fixtures/bridge/frame.json")
    assert allow.matches("tests/fixtures/named.json")
    assert not allow.matches("tests/fixtures/bridge/deep/frame.json")
    assert not allow.matches("tests/fixtures/other.json")
    assert not allow.matches("xtests/fixtures/named.json")
    sensitive = b'{"transcript": "private"}'
    # Not allowlisted: the sensitive-content heuristics still reject it.
    assert gate._check_blob("tests/fixtures/other.json", sensitive, manifest)
    assert gate._check_blob("tests/fixtures/bridge/deep/x.json", sensitive, manifest)
    # Media is never covered by a JSON allowlist, even under a matching directory.
    assert gate._check_blob("tests/fixtures/bridge/clip.wav", b"RIFF", manifest)
    assert gate._check_blob("tests/fixtures/bridge/clip.json.wav", b"{}", manifest)


def test_exact_hash_entry_still_pins_a_non_allowlisted_json_fixture() -> None:
    path = "tests/fixtures/example/session_contract.json"
    content = b'{"transcript": "Fictional paper crane"}'
    document = _allowlist_document("tests/fixtures/bridge/*.json")
    document["files"].update(_manifest(path, content)["files"])
    manifest = gate._load_manifest(json.dumps(document).encode())
    assert gate._check_blob(path, content, manifest) is None
    assert gate._check_blob(path, content + b" ", manifest)
    assert gate._check_blob("tests/fixtures/example/other.json", content, manifest)


def test_audio_hash_pin_is_unchanged_by_the_allowlist() -> None:
    path = "scripts/fixtures/audio/synthetic.wav"
    manifest = _allowlist("tests/fixtures/bridge/*.json")
    assert gate._check_blob(path, b"unused", manifest) is None
    assert gate._check_blob(path, b"changed", manifest)


@pytest.mark.parametrize(
    "pattern",
    [
        "tests/fixtures/**/*.json",
        "tests/fixtures/b?.json",
        "tests/fixtures/[ab].json",
        "tests/fixtures/bridge/*.wav",
        "scripts/fixtures/*.json",
        "tests/fixtures/../x.json",
        "/tests/fixtures/x.json",
    ],
)
def test_allowlist_rejects_broad_or_unsupported_patterns(pattern: str) -> None:
    with pytest.raises(gate.GateError):
        _allowlist(pattern)


@pytest.mark.parametrize("invalid", ["private_origin", "unknown_field", "sha256"])
def test_allowlist_entries_get_strict_validation(invalid: str) -> None:
    document = _allowlist_document("tests/fixtures/bridge/*.json")
    entry = document["json_fixtures"]["allowlist"][0]
    if invalid == "private_origin":
        entry["source"] = "personal recording"
    elif invalid == "unknown_field":
        entry["note"] = "x"
    else:
        entry["sha256"] = "0" * 64
    with pytest.raises(gate.GateError):
        gate._load_manifest(json.dumps(document).encode())


def test_allowlist_requires_its_full_shape() -> None:
    document = _allowlist_document("tests/fixtures/bridge/*.json")
    del document["json_fixtures"]["allowed_path_tokens"]
    with pytest.raises(gate.GateError, match="json_fixtures"):
        gate._load_manifest(json.dumps(document).encode())


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _init_repo(root: Path, manifest: dict) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Content Gate Test")
    manifest_path = root / gate.PROVENANCE_PATH
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")


def test_staged_structured_fixture_uses_staged_manifest_and_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "tests/fixtures/session_contract.json"
    content = b'{"transcript": "Fictional paper crane"}'
    manifest = _manifest(path, content)
    base_manifest = {**manifest, "files": {}}
    _init_repo(tmp_path, base_manifest)
    fixture = tmp_path / path
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(content)
    manifest_path = tmp_path / gate.PROVENANCE_PATH
    manifest_path.write_text(json.dumps(manifest))
    _git(tmp_path, "add", path, gate.PROVENANCE_PATH)
    # Run the actual CLI with its repository-root discovery, not a mocked main.
    script = tmp_path / "scripts/check_sensitive_content.py"
    script.write_bytes(Path(gate.__file__).read_bytes())

    def cli() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), "--staged-only"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path)
    assert gate.scan_staged() == []
    assert cli().returncode == 0
    fixture.write_bytes(content + b" ")
    assert gate.scan_staged() == []
    _git(tmp_path, "add", path)
    assert any("hash does not match" in failure for failure in gate.scan_staged())
    assert cli().returncode == 1
    manifest["files"][path]["source"] = "personal recording"
    manifest_path.write_text(json.dumps(manifest))
    _git(tmp_path, "add", gate.PROVENANCE_PATH)
    with pytest.raises(gate.GateError, match="private origin marker"):
        gate.scan_staged()
    rejected = cli()
    assert rejected.returncode == 1
    assert "private origin marker" in rejected.stderr


@pytest.mark.parametrize("invalid", ["private_origin", "unknown_field", "bad_digest"])
def test_provenance_metadata_blob_always_receives_strict_validation(
    invalid: str,
) -> None:
    path = "tests/fixtures/session_contract.json"
    document = _manifest(path, b"{}")
    if invalid == "private_origin":
        document["files"][path]["source"] = "personal recording"
    elif invalid == "unknown_field":
        document["unvalidated_metadata"] = {"transcript": "not allowed"}
    else:
        document["files"][path]["sha256"] = "invalid"
    with pytest.raises(gate.GateError):
        gate._check_blob(gate.PROVENANCE_PATH, json.dumps(document).encode(), {})


def test_staged_scan_checks_staged_blob_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    manifest = {
        "schema_version": 1,
        "status": "synthetic_only",
        "purpose": "test fixture",
        "files": {},
    }
    _init_repo(root, manifest)
    media = root / "tests" / "fixtures" / "audio" / "new-capture.wav"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"unapproved")
    _git(root, "add", str(media))
    original_root = gate.REPO_ROOT
    monkeypatch.setattr(gate, "REPO_ROOT", root)
    try:
        failures = gate.scan_staged()
    finally:
        monkeypatch.setattr(gate, "REPO_ROOT", original_root)
    assert any("denied without synthetic provenance" in failure for failure in failures)


def test_revision_scan_catches_media_added_then_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    media_path = "tests/fixtures/recordings/private.wav"
    content = b"private recording bytes"
    _init_repo(root, _manifest("scripts/fixtures/audio/synthetic.wav", b"unused"))
    media = root / media_path
    media.parent.mkdir(parents=True)
    media.write_bytes(content)
    _git(root, "add", media_path)
    _git(root, "commit", "-qm", "fixture")
    media.unlink()
    _git(root, "add", "-u")
    _git(root, "commit", "-qm", "remove fixture")
    original_root = gate.REPO_ROOT
    monkeypatch.setattr(gate, "REPO_ROOT", root)
    try:
        failures = gate.scan_revision_range("HEAD~2..HEAD")
    finally:
        monkeypatch.setattr(gate, "REPO_ROOT", original_root)
    assert any("private.wav" in failure for failure in failures)


def test_revision_scan_checks_duplicate_blob_at_each_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_path = "scripts/fixtures/audio/synthetic.wav"
    unapproved_path = "tests/fixtures/recordings/duplicate.wav"
    content = b"the same bytes at two paths"
    _init_repo(tmp_path, _manifest(approved_path, content))
    approved = tmp_path / approved_path
    approved.parent.mkdir(parents=True, exist_ok=True)
    approved.write_bytes(content)
    _git(tmp_path, "add", approved_path)
    _git(tmp_path, "commit", "-qm", "add approved fixture")
    unapproved = tmp_path / unapproved_path
    unapproved.parent.mkdir(parents=True)
    unapproved.write_bytes(content)
    _git(tmp_path, "add", unapproved_path)
    _git(tmp_path, "commit", "-qm", "add duplicate at unapproved path")
    original_root = gate.REPO_ROOT
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path)
    try:
        failures = gate.scan_revision_range("HEAD~1..HEAD")
    finally:
        monkeypatch.setattr(gate, "REPO_ROOT", original_root)
    assert any(unapproved_path in failure for failure in failures)


def test_revision_scan_uses_manifest_ref_for_non_head_tip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved_path = "scripts/fixtures/audio/branch.wav"
    content = b"branch synthetic media"
    base_manifest = {
        "schema_version": 1,
        "status": "synthetic_only",
        "purpose": "test fixture",
        "files": {},
    }
    _init_repo(tmp_path, base_manifest)
    branch = subprocess.run(
        ["git", "checkout", "-qb", "feature"], cwd=tmp_path, check=True
    )
    del branch
    media = tmp_path / approved_path
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(content)
    manifest = _manifest(approved_path, content)
    (tmp_path / gate.PROVENANCE_PATH).write_text(json.dumps(manifest), encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "branch fixture")
    branch_tip = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(tmp_path, "checkout", "-q", "-b", "mainline")
    (tmp_path / gate.PROVENANCE_PATH).write_text(
        json.dumps(base_manifest), encoding="utf-8"
    )
    _git(tmp_path, "add", gate.PROVENANCE_PATH)
    _git(tmp_path, "commit", "-qm", "mainline manifest")
    original_root = gate.REPO_ROOT
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path)
    try:
        failures = gate.scan_revision_range(
            f"{branch_tip}~1..{branch_tip}", manifest_ref=branch_tip
        )
    finally:
        monkeypatch.setattr(gate, "REPO_ROOT", original_root)
    assert failures == []


def test_revision_scan_accepts_fixture_regenerated_later_in_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "tests/fixtures/bridge/frame.json"
    old, new = b'{"ok": true}', b'{"ok": true, "extra": false}'
    fixture = tmp_path / path
    _init_repo(tmp_path, {**_manifest(path, old), "files": {}})
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(old)
    (tmp_path / gate.PROVENANCE_PATH).write_text(json.dumps(_manifest(path, old)))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "add fixture")
    fixture.write_bytes(new)
    (tmp_path / gate.PROVENANCE_PATH).write_text(json.dumps(_manifest(path, new)))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "regenerate fixture")
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path)
    assert gate.scan_revision_range("HEAD") == []
    # A commit whose bytes match neither its own manifest nor the tip still fails.
    fixture.write_bytes(b'{"ok": "drifted"}')
    _git(tmp_path, "add", path)
    _git(tmp_path, "commit", "-qm", "drift without manifest")
    (tmp_path / gate.PROVENANCE_PATH).write_text(json.dumps(_manifest(path, new)))
    fixture.write_bytes(new)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "restore")
    failures = gate.scan_revision_range("HEAD")
    assert any("hash does not match" in failure for failure in failures)


def test_revision_scan_allowlist_accepts_regeneration_and_old_exact_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "tests/fixtures/bridge/frame.json"
    old, new = b'{"ok": true}', b'{"ok": true, "extra": false}'
    fixture = tmp_path / path
    _init_repo(tmp_path, {**_manifest(path, old), "files": {}})
    fixture.parent.mkdir(parents=True)
    # Historical commit: the fixture is pinned by an exact entry.
    fixture.write_bytes(old)
    (tmp_path / gate.PROVENANCE_PATH).write_text(json.dumps(_manifest(path, old)))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "add pinned fixture")
    # Tip: allowlisted by path, regenerated bytes, no hash entry.
    fixture.write_bytes(new)
    allowlist = _allowlist_document("tests/fixtures/bridge/*.json")
    (tmp_path / gate.PROVENANCE_PATH).write_text(json.dumps(allowlist))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "allowlist fixture")
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path)
    assert gate.scan_revision_range("HEAD") == []
    # A sensitive key committed under the allowlist is reported.
    fixture.write_bytes(b'{"transcript": "private words"}')
    _git(tmp_path, "add", path)
    _git(tmp_path, "commit", "-qm", "sensitive key")
    fixture.write_bytes(new)
    _git(tmp_path, "add", path)
    _git(tmp_path, "commit", "-qm", "remove it again")
    failures = gate.scan_revision_range("HEAD")
    assert any("transcript" in failure for failure in failures)


def test_staged_allowlisted_fixture_needs_no_manifest_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "tests/fixtures/bridge/frame.json"
    _init_repo(tmp_path, _allowlist_document("tests/fixtures/bridge/*.json"))
    fixture = tmp_path / path
    fixture.parent.mkdir(parents=True)
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path)
    for body in (b'{"ok": 1}', b'{"ok": 2, "more": []}'):
        fixture.write_bytes(body)
        _git(tmp_path, "add", path)
        assert gate.scan_staged() == []
    fixture.write_bytes(b'{"recording": {"text": "x"}}')
    _git(tmp_path, "add", path)
    assert any("recording" in failure for failure in gate.scan_staged())


def _run_hook(
    root: Path, stdin: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    hook = root / "scripts" / "check_sensitive_content_pre_push.sh"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        (
            Path(__file__).parents[1]
            / "scripts"
            / "check_sensitive_content_pre_push.sh"
        ).read_text(),
        encoding="utf-8",
    )
    hook.chmod(0o755)
    fake_python = root / ".venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$*" > "$HOOK_ARGS"\n', encoding="utf-8"
    )
    fake_python.chmod(0o755)
    process_env = {**os.environ, **env, "HOOK_ARGS": str(root / "hook-args")}
    return subprocess.run(
        ["bash", str(hook)],
        cwd=root,
        input=stdin,
        text=True,
        capture_output=True,
        env=process_env,
    )


def test_pre_push_hook_uses_pre_commit_refs_when_stdin_is_empty(tmp_path: Path) -> None:
    result = _run_hook(
        tmp_path, "", {"PRE_COMMIT_FROM_REF": "old", "PRE_COMMIT_TO_REF": "new"}
    )
    assert result.returncode == 0
    args = (tmp_path / "hook-args").read_text(encoding="utf-8")
    assert "--range old..new --manifest-ref new" in args


def test_pre_push_hook_supports_new_branch_zero_oid(tmp_path: Path) -> None:
    result = _run_hook(
        tmp_path,
        f"refs/heads/new new refs/remotes/origin/new {'0' * 40}\n",
        {},
    )
    assert result.returncode == 0
    args = (tmp_path / "hook-args").read_text(encoding="utf-8")
    assert "--range new --manifest-ref new" in args


def test_pre_push_hook_fails_closed_for_incomplete_ref_environment(
    tmp_path: Path,
) -> None:
    result = _run_hook(tmp_path, "", {"PRE_COMMIT_FROM_REF": "old"})
    assert result.returncode != 0
    assert "incomplete pre-commit ref environment" in result.stderr
