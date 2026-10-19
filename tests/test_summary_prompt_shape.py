"""Summary admission shape (audit C11): context cap and single stored transcript."""

from __future__ import annotations

import json
import struct

import pytest

from scarecrow.summarizer import context_window
from scarecrow.summarizer.context_window import context_cap, kv_cache_bytes
from scarecrow.summarizer.generation import (
    GenerationAdmission,
    admit_generation,
    generate_summary_version,
)
from scarecrow.summarizer.requests import canonical
from scarecrow.summarizer.stored_snapshot import (
    admission_prompts,
    compact_snapshot,
    expand_snapshot,
)
from scarecrow.summarizer.versions import read_summary_version
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

GIB = 1024**3

# The shape of the owner's Gemma 4 26B GGUF: five of every six layers slide
# over a 1,024-token window; the rest attend over the whole context.
GEMMA4 = {
    "block_count": 30,
    "context_length": 262144,
    "embedding_length": 2816,
    "attention.head_count": 16,
    "attention.head_count_kv": [8, 8, 8, 8, 8, 2] * 5,
    "attention.key_length": 512,
    "attention.value_length": 512,
    "attention.key_length_swa": 256,
    "attention.value_length_swa": 256,
    "attention.sliding_window": 1024,
    "attention.sliding_window_pattern": [1, 1, 1, 1, 1, 0] * 5,
}


def _gguf(facts: dict, architecture: str = "gemma4") -> bytes:
    """A metadata-only GGUF header carrying *facts* under *architecture*."""

    def text(value: str) -> bytes:
        raw = value.encode()
        return struct.pack("<Q", len(raw)) + raw

    items = {"general.architecture": architecture}
    items.update({f"{architecture}.{k}": v for k, v in facts.items()})
    data = b"GGUF" + struct.pack("<IQQ", 3, 1, len(items))
    for key, value in items.items():
        data += text(key)
        if isinstance(value, str):
            data += struct.pack("<I", 8) + text(value)
        elif isinstance(value, list):
            data += struct.pack("<IIQ", 9, 4, len(value))
            data += b"".join(struct.pack("<I", v) for v in value)
        else:
            data += struct.pack("<II", 4, value)
    return data


def _model(tmp_path, facts=GEMMA4):
    path = tmp_path / "model.gguf"
    path.write_bytes(_gguf(facts))
    return path


def test_kv_cache_counts_sliding_layers_once() -> None:
    full = 5 * 2 * (512 + 512) * 2  # global layers, per token
    sliding = 25 * 8 * (256 + 256) * 2 * (1024 + 512)
    assert kv_cache_bytes(GEMMA4, 8192) == full * 8192 + sliding
    assert kv_cache_bytes(GEMMA4, 16384) - kv_cache_bytes(GEMMA4, 8192) == (full * 8192)


def test_cap_is_the_trained_context_when_ram_is_plentiful(tmp_path) -> None:
    assert context_cap(_model(tmp_path), available=128 * GIB) == 262144


def test_cap_shrinks_to_what_the_kv_cache_can_hold(tmp_path) -> None:
    model = _model(tmp_path)
    available = model.stat().st_size + 4 * GIB  # 2 GiB for the KV cache
    cap = context_cap(model, available=available)
    assert cap % 1024 == 0 and 0 < cap < 262144
    assert kv_cache_bytes(GEMMA4, cap) <= 2 * GIB < kv_cache_bytes(GEMMA4, cap + 1024)


def test_cap_without_per_layer_arrays_counts_every_layer(tmp_path) -> None:
    facts = {
        k: v
        for k, v in GEMMA4.items()
        if k not in ("attention.head_count_kv", "attention.sliding_window_pattern")
    }
    plain = context_cap(_model(tmp_path, facts), available=20 * GIB)
    shaped = context_cap(_model(tmp_path, GEMMA4), available=20 * GIB)
    assert 0 < plain < shaped


@pytest.mark.parametrize(
    "raw",
    [b"", b"not a gguf", _gguf({"block_count": 30})],
    ids=["empty", "garbage", "no-context-length"],
)
def test_unreadable_model_has_no_cap(tmp_path, raw) -> None:
    path = tmp_path / "model.gguf"
    path.write_bytes(raw)
    assert context_cap(path, available=128 * GIB) is None
    assert context_cap(tmp_path / "missing.gguf", available=128 * GIB) is None


def _long_recording(tmp_path, lines=400):
    store, session, job = synthetic(tmp_path)
    events = [
        {"type": "transcript", "text": f"line {n} " + "word " * 40, "source": "sys"}
        for n in range(lines)
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    return store, session, job


def test_admission_window_is_demand_sized_under_the_cap(tmp_path, monkeypatch):
    store, _session, job = _long_recording(tmp_path)
    monkeypatch.setattr(context_window, "context_cap", lambda _path: None)
    uncapped = admit_generation(
        store, "synthetic", 0, job, admission_id="a", context_budget=None
    ).to_dict()
    monkeypatch.setattr(context_window, "context_cap", lambda _path: 262144)
    roomy = admit_generation(
        store, "synthetic", 0, job, admission_id="b", context_budget=None
    ).to_dict()
    assert roomy["context_budget"] == uncapped["context_budget"] < 262144
    assert len(admission_prompts(roomy)) == len(admission_prompts(uncapped)) == 1


def test_admission_past_the_cap_is_split_and_synthesized(tmp_path, monkeypatch):
    store, _session, job = _long_recording(tmp_path)
    seen = []

    def cap(path):
        seen.append(path)
        return 4096

    monkeypatch.setattr(context_window, "context_cap", cap)
    value = admit_generation(
        store, "synthetic", 0, job, admission_id="a", context_budget=None
    ).to_dict()
    assert [str(p) for p in seen] == [str(job.selection.asset.path)]
    assert value["context_budget"] == 4096
    assert len(admission_prompts(value)) > 1
    assert value["context_plan"]["context_budget"] == 4096


def test_stored_snapshot_omits_the_derived_transcript_copy(tmp_path):
    store, _session, job = synthetic(tmp_path)
    full = store.snapshot_for_job("synthetic", 0).to_dict()
    stored = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    ).to_dict()["snapshot"]
    assert full["effective_transcript"] and full["annotations"]
    assert "effective_transcript" not in stored and "annotations" not in stored
    assert expand_snapshot(stored) == full


def test_resolved_transcript_differing_from_entries_is_kept(tmp_path):
    store, _session, _job = synthetic(tmp_path)
    full = store.snapshot_for_job("synthetic", 0).to_dict()
    line = full["effective_transcript"][0]
    full["effective_transcript"] = [
        {
            **line,
            "entry_id": line["entry_id"] + "~1",
            "parent_entry_id": line["entry_id"],
        }
    ]
    stored = compact_snapshot(full)
    assert stored["effective_transcript"] == full["effective_transcript"]
    assert "annotations" not in stored
    assert expand_snapshot(stored) == full
    assert expand_snapshot(full) == full


def test_admission_with_both_copies_still_generates(tmp_path):
    """Admissions written before C11 stored both lists; they still run."""
    store, session, job = synthetic(tmp_path)
    value = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    ).to_dict()
    value["snapshot"] = expand_snapshot(value["snapshot"])
    admission = GenerationAdmission(canonical(value))
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    read_summary_version(session, "v1")
    stored = json.loads((session / "summary_versions/v1/input.json").read_bytes())
    assert stored["snapshot"]["effective_transcript"]


def test_compact_admission_generates_and_verifies(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    version = read_summary_version(session, "v1")
    assert (
        version.manifest["input_digest"]
        == admission.to_dict()["snapshot"]["input_digest"]
    )
