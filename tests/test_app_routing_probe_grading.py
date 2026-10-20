"""Grading, host adapters and import hygiene of the M1 routing probe.

Pure analysis runs on synthetic tones; the player and scratch adapters run with
subprocess faked, so nothing here touches hardware. The end-to-end control flow
is in ``test_hw_app_routing_probe.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from scripts import app_routing_probe_eval as grade
from scripts import app_routing_probe_host as host_mod
from scripts import hw_app_routing_probe as probe

RATE = 48000
FRAMES = 1024


# --- pure grading -----------------------------------------------------------------


def tone_slice(freqs, *, seconds=3.0, start=0.0, switch=None, rate=RATE):
    """Blocks of summed tones; *switch* = (time, new_freqs) changes the mix."""
    blocks = []
    block_s = FRAMES / rate
    count = int(seconds / block_s)
    for k in range(1, count + 1):
        t_end = start + k * block_s
        times = t_end - block_s + np.arange(FRAMES) / rate
        active = freqs if switch is None or t_end < switch[0] else switch[1]
        data = sum(
            (0.08 * np.sin(2 * np.pi * f * times) for f in active), np.zeros(FRAMES)
        )
        blocks.append((t_end, np.asarray(data, dtype="float32"), ""))
    return grade.CaptureSlice(rate, tuple(blocks), start, start + seconds)


def test_analyze_step_grades_tone_bands_and_settle_time():
    cap = tone_slice([719, 1237], switch=(0.5, [1237]))
    step = grade.analyze_step(
        cap,
        expected={"player": False, "other": True},
        freqs={"player": 719, "other": 1237},
        t_apply=0.0,
        max_gap_s=0.1,
    )
    assert step["tones_as_expected"] is True
    assert step["tones"]["player"]["state"] == "absent"
    assert step["tones"]["other"]["state"] == "present"
    assert 0.4 <= step["settle_s"] <= 0.7
    assert step["mic"]["ok"] is True and step["rms_steady"] == pytest.approx(
        0.0566, abs=0.005
    )


def test_analyze_step_flags_wrong_tone_and_missing_data():
    cap = tone_slice([719, 1237])
    wrong = grade.analyze_step(
        cap,
        expected={"player": False, "other": False},
        freqs={"player": 719, "other": 1237},
        t_apply=0.0,
        max_gap_s=0.1,
    )
    assert wrong["tones_as_expected"] is False and wrong["settle_s"] is None
    empty = grade.analyze_step(
        grade.CaptureSlice(RATE, (), 0.0, 3.0),
        expected={"player": True},
        freqs={"player": 719},
        t_apply=0.0,
        max_gap_s=0.1,
    )
    assert empty["tones_as_expected"] is False and empty["mic"]["ok"] is False


def test_mic_summary_sees_gaps_flags_and_edge_stalls():
    cap = tone_slice([719])
    assert grade.mic_summary(cap, 0.1)["ok"] is True
    gap = grade.CaptureSlice(
        RATE, cap.blocks[:40] + cap.blocks[80:], cap.t_lo, cap.t_hi
    )
    assert grade.mic_summary(gap, 0.1)["ok"] is False
    stalled = grade.CaptureSlice(RATE, cap.blocks[:10], cap.t_lo, cap.t_hi)
    assert grade.mic_summary(stalled, 0.1)["ok"] is False
    flagged = grade.CaptureSlice(
        RATE,
        ((cap.blocks[0][0], cap.blocks[0][1], "input overflow"), *cap.blocks[1:]),
        cap.t_lo,
        cap.t_hi,
    )
    assert grade.mic_summary(flagged, 0.1)["status_flags"] == ["input overflow"]


@pytest.mark.parametrize(
    "bundles,exclusive,expected",
    [
        ((), True, True),
        (("a",), False, True),
        (("b",), False, False),
        (("a",), True, False),
        (("b",), True, True),
        ((), False, False),
    ],
)
def test_expected_audible_follows_header_semantics(bundles, exclusive, expected):
    assert grade.expected_audible(bundles, exclusive, "a") is expected


def test_helper_relations_and_readback_matching():
    ids = ["com.google.Chrome", "com.google.Chrome.helper", "us.zoom.xos", None]
    assert grade.helper_relations(ids) == [
        {"app": "com.google.Chrome", "helper": "com.google.Chrome.helper"}
    ]
    read = {
        "uuid": "u",
        "bundle_ids": ["a", "b"],
        "exclusive": False,
        "restore": True,
        "mute": 0,
        "processes": [],
    }
    written = {"bundle_ids": ["b", "a"], "exclusive": False}
    assert grade.readback_matches(read, written, "u", all_mode=False) is True
    for change in (
        {"uuid": "x"},
        {"restore": False},
        {"mute": 1},
        {"exclusive": True},
        {"bundle_ids": ["a"]},
        {"processes": [4]},
    ):
        assert (
            grade.readback_matches({**read, **change}, written, "u", all_mode=True)
            is False
        )
    assert grade.readback_matches({}, written, "u", all_mode=False) is False
    mirrored = {**read, "processes": [4242]}
    assert grade.readback_matches(mirrored, written, "u", all_mode=False) is True
    assert grade.readback_matches(mirrored, written, "u", all_mode=True) is False


def passing_receipt():
    step = {
        "name": "all",
        "apply": {"ok": True},
        "readback": {"matches": True, "restore": True, "mute": 0},
        "analysis": {"tones_as_expected": True, "mic": {"ok": True}},
    }
    return {
        "status": "complete",
        "identities": {"resolved": True},
        "baseline": {"mic": {"ok": True}},
        "steps": [step, {**step, "name": "restore_all"}],
        "teardown": {"clean": True},
    }


def test_evaluate_passes_a_good_receipt_and_fails_each_criterion_alone():
    assert all(c["passed"] for c in grade.evaluate(passing_receipt()))
    mutations = {
        "player_identity_resolved": lambda r: r["identities"].update(resolved=False),
        "readback_equals_written": lambda r: r["steps"][1]["readback"].update(
            matches=False
        ),
        "include_exclude_change_tone": lambda r: r["steps"][1]["analysis"].update(
            tones_as_expected=False
        ),
        "mic_stream_no_dropout": lambda r: r["steps"][0]["analysis"]["mic"].update(
            ok=False
        ),
        "restore_and_mute_read_back": lambda r: r["steps"][0]["readback"].update(
            mute=2
        ),
        "teardown_clean": lambda r: r["teardown"].update(clean=False),
    }
    for name, mutate in mutations.items():
        receipt = passing_receipt()
        mutate(receipt)
        failed = [c["name"] for c in grade.evaluate(receipt) if not c["passed"]]
        assert failed == [name], (name, failed)
    baseline_bad = passing_receipt()
    baseline_bad["baseline"]["mic"]["ok"] = False
    assert "mic_stream_no_dropout" in [
        c["name"] for c in grade.evaluate(baseline_bad) if not c["passed"]
    ]
    incomplete = passing_receipt()
    incomplete["status"] = "failed"
    assert len([c for c in grade.evaluate(incomplete) if not c["passed"]]) >= 3


# --- host adapters (subprocess and filesystem faked) ------------------------------


def test_afplay_player_writes_scratch_wav_and_launches_afplay(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(
        host_mod.subprocess,
        "Popen",
        lambda cmd, **kw: launched.append(cmd) or SimpleNamespace(pid=7),
    )
    monkeypatch.setattr(host_mod.AfplayPlayer, "DURATION_S", 2)
    player = host_mod.AfplayPlayer(tmp_path, lambda text: None)
    player.start()
    wav = tmp_path / "tone.wav"
    assert launched == [["/usr/bin/afplay", str(wav)]]
    assert wav.stat().st_size > 2 * RATE * 2
    assert player.roles["player"].process.pid == 7
    assert player.other_bundle == host_mod.ABSENT_BUNDLE_ID


def test_tone_apps_build_two_distinct_bundles_inside_scratch(tmp_path, monkeypatch):
    import plistlib

    compiled, launched = [], []

    def fake_run(cmd, **kw):
        compiled.append(cmd)
        Path(cmd[-1]).write_bytes(b"binary")

    monkeypatch.setattr(host_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(
        host_mod.subprocess,
        "Popen",
        lambda cmd, **kw: (
            launched.append(cmd) or SimpleNamespace(pid=10 + len(launched))
        ),
    )
    scratch = tmp_path / "hwroute.AbC123"
    scratch.mkdir()
    apps = host_mod.ToneApps(scratch, lambda text: None)
    apps.start()
    assert len(compiled) == 2 and len(launched) == 2
    ids = {}
    for name in ("player", "other"):
        plist = plistlib.loads(
            (scratch / f"{name}.app/Contents/Info.plist").read_bytes()
        )
        ids[name] = plist["CFBundleIdentifier"]
        assert plist["LSBackgroundOnly"] is True
    assert ids["player"] != ids["other"] and ids["player"].endswith(".player")
    assert ids["player"].startswith("com.zerodelta.scarecrow.routeprobe.hwrouteAbC123")
    assert all(str(scratch) in cmd[0] for cmd in launched)
    assert apps.roles["player"].expected_bundle == ids["player"]


def test_role_resolution_requires_the_expected_bundle_for_the_same_pid():
    role = host_mod._Role(719, "com.x.player")
    role.process = SimpleNamespace(pid=5)
    role.observe([{"pid": 6, "bundle_id": "com.x.player"}])
    assert role.seen is False and role.bundle_id is None
    role.observe([{"pid": 5, "bundle_id": "com.other"}])
    assert role.seen is True and role.bundle_id is None and role.reported == "com.other"
    role.observe([{"pid": 5, "bundle_id": "com.x.player"}])
    assert role.bundle_id == "com.x.player"
    bare = host_mod._Role(719, None)
    bare.process = SimpleNamespace(pid=5)
    bare.observe([{"pid": 5, "bundle_id": None}])
    assert bare.seen is True and bare.bundle_id is None


def test_remove_scratch_deletes_only_the_exact_owned_path(tmp_path):
    live = host_mod.LiveHost()
    owned = tmp_path / "hwroute.abc"
    owned.mkdir()
    (owned / "f").write_text("x")
    sibling = tmp_path / "hwroute.keep"
    sibling.mkdir()
    foreign = tmp_path / "recordings"
    foreign.mkdir()
    assert live.remove_scratch(foreign) is False and foreign.exists()
    assert live.remove_scratch(Path("relative")) is False
    assert live.remove_scratch(owned) is True
    assert not owned.exists() and sibling.exists() and tmp_path.exists()


def test_hardware_libraries_are_never_imported_at_module_level():
    """Importing the probe or its host module must stay hermetic (no CoreAudio)."""
    banned = {"sounddevice", "CoreAudio", "objc", "Foundation"}
    banned_prefixes = ("scarecrow.audio_tap", "scarecrow._coreaudio")
    for module in (probe, host_mod, grade):
        tree = ast.parse(Path(module.__file__).read_text())
        for node in tree.body:
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.split(".")[0] not in banned, (module.__name__, name)
                assert not name.startswith(banned_prefixes), (module.__name__, name)


def test_script_never_names_the_recordings_library_or_prefs():
    for module in (probe, host_mod):
        text = Path(module.__file__).read_text()
        assert "capture-preferences" not in text
        assert "DEFAULT_RECORDINGS_DIR" not in text
