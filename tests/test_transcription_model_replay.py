"""Recovery from retained audio uses the recording's frozen transcription model.

A real two-segment recording (synthetic PCM, native pipeline) loses one burst to
a dropped batch. After Stop, gap fill must replay that audio with the model in the
recording's snapshot file, and a recording without the file is Parakeet 1.1B.
"""

from __future__ import annotations

import json
import logging
import shutil
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow import gap_fill_job, gap_fills
from scarecrow import transcriber as transcriber_module
from scarecrow.components.settings_store import SettingsStore
from scarecrow.config import Config
from scarecrow.gap_fill_job import run_after_stop_hook
from scarecrow.recording_recovered_intervals import (
    read_recording_recovered_intervals,
)
from scarecrow.session_layout import TRANSCRIPTION_MODEL
from scarecrow.transcription_models import (
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    load_session_transcription_model,
    resolve_transcription_model,
)
from tests.native_pipeline_harness import native_pipeline, wait_for_event
from tests.test_turn_audio_map import _SysFeeder, _text_event, _until

client = transcriber_module.client
_PRODUCTION_TRANSCRIBER = gap_fill_job._default_transcriber


def _real_gap_fill_transcriber():
    """Undo the suite guard so the production snapshot lookup is exercised."""
    return patch("scarecrow.gap_fill_job._default_transcriber", _PRODUCTION_TRANSCRIBER)


_BUILT: dict[str, object] = {}


def _cohere_stt(audio, **kwargs):
    """Cohere-shaped daemon stand-in naming a burst by its peak amplitude."""
    assert kwargs["model"] == COHERE_MODEL_ID
    peak = 0 if audio is None or len(audio) == 0 else float(np.max(np.abs(audio)))
    text = f"burst {round(peak * 32768)}" if peak else ""
    return {"text": text, "model": COHERE_MODEL_ID, "model_revision": COHERE_REVISION}


async def _record(root):
    """One real recording whose session is frozen to Cohere; one burst is dropped."""
    cohere = resolve_transcription_model(COHERE_KEY)
    project = root / "project"
    store = SettingsStore(project_root=project, state_root=project / ".state")
    assert store.save_transcription_model(COHERE_KEY, expected_revision=0) == 1
    # Cohere is the saved selection before the real Start; nothing is forced after.
    async with native_pipeline(
        sys_audio=True,
        with_runtime=True,
        recordings_dir=root,
        runtime_kwargs={"component_settings_store": store},
    ) as owner:
        session = owner.session.session_dir
        assert TRANSCRIPTION_MODEL.at(session).is_file()  # written at Start
        assert load_session_transcription_model(session) == cohere
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=_cohere_stt
        ) as stt:
            feeder = _SysFeeder(owner)
            feeder.burst(10000)
            assert await wait_for_event(owner, _text_event(10000))
            impl = owner._batch._impl
            real_reap, reaps = impl._reap_source_future, iter(range(10**6))

            def reap(source):
                if source != "sys":
                    return real_reap(source)
                return next(reaps) % 2 == 0

            with patch.object(impl, "_reap_source_future", reap):
                feeder.burst(11000)
                assert await _until(owner, lambda: owner._batch.snapshot.dropped[0])
            feeder.burst(12000)
            assert await wait_for_event(owner, _text_event(12000))
            owner.stop()
        assert stt.call_args_list
        assert {c.kwargs["model"] for c in stt.call_args_list} == {COHERE_MODEL_ID}
    return session


@pytest.fixture
async def recording(tmp_path, tmp_path_factory):
    """A private copy of one shared recording, keeping its folder name."""
    if "session" not in _BUILT:
        _BUILT["session"] = await _record(tmp_path_factory.mktemp("built"))
    source = _BUILT["session"]
    target = tmp_path / "copy" / source.name
    shutil.copytree(source, target)
    return target


async def test_replay_uses_snapshot_model_without_duplicated_words(recording):
    assert load_session_transcription_model(recording).key == COHERE_KEY
    models: list[str] = []

    def daemon(audio, **kwargs):
        models.append(str(kwargs["model"]))
        return _cohere_stt(audio, **kwargs)

    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=daemon),
    ):
        outcome = run_after_stop_hook(recording)

    assert outcome is not None and outcome.counts.get(gap_fills.FILLED) == 1
    assert models and set(models) == {COHERE_MODEL_ID}
    assert Config.PARAKEET_MODEL not in models
    (row,) = gap_fills.load_rows(recording)
    assert row["provenance"]["model"] == COHERE_MODEL_ID
    assert row["text"] == "burst 11000"

    live = [
        str(row["text"])
        for row in map(
            json.loads, (recording / "transcript.jsonl").read_text().splitlines()
        )
        if row.get("type") == "transcript"
    ]
    recovered = [
        i.text for i in read_recording_recovered_intervals(recording).intervals
    ]
    words = " ".join(live + recovered).split()
    for number in ("10000", "11000", "12000"):
        assert words.count(number) == 1


async def test_legacy_recording_without_snapshot_file_replays_with_parakeet(
    recording, caplog
):
    TRANSCRIPTION_MODEL.at(recording).unlink()
    with caplog.at_level(logging.WARNING):
        snap = load_session_transcription_model(recording)
    assert (snap.key, snap.model, snap.revision) == (
        PARAKEET_KEY,
        Config.PARAKEET_MODEL,
        None,
    )
    assert caplog.messages == []

    seen: list[str] = []

    def parakeet(audio, **kwargs):
        seen.append(str(kwargs["model"]))
        return {"text": "legacy recovered"}

    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=parakeet),
    ):
        outcome = run_after_stop_hook(recording)
    assert outcome is not None and outcome.counts.get(gap_fills.FILLED) == 1
    assert set(seen) == {Config.PARAKEET_MODEL}
