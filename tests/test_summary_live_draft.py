"""Tests for load_live_draft and its threading through the summary admission."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.summarizer.generation import admit_generation
from scarecrow.summarizer.live_draft import load_live_draft
from scarecrow.summarizer.stored_snapshot import admission_prompts
from scarecrow.summarizer.targeted_edits import admit_targeted_edit
from tests.test_summary_requests import (
    synthetic,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SCHEMA2_SIDECAR = {
    "schema": 2,
    "revision": 1,
    "updated_at": 1234567890.0,
    "status": "ok",
    "sections": {
        "overview": "Team discussed Q3 roadmap.",
        "key_points": [
            {"text": "Budget approved.", "t": 120.0},
            {"text": "Launch date set.", "t": 277.5},
        ],
        "decisions": [
            {"text": "Go with option A.", "t": 3665.0},
        ],
        "action_items": [
            {"text": "Alice to draft proposal.", "t": 60.0},
        ],
        "open_questions": [
            {"text": "Who owns marketing?", "t": 0.0},
        ],
    },
    "stored_state": {},
}

_SCHEMA1_SIDECAR = {
    "revision": 1,
    "sections": {
        "overview": "Quick check-in.",
        "key_points": ["First point", "Second point"],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    },
}


def _write_sidecar(session_dir: Path, data: dict) -> Path:
    path = session_dir / "live_summary.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# load_live_draft: schema-2 rendering
# ---------------------------------------------------------------------------


def test_schema2_draft_contains_header_and_instruction(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA2_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert draft
    assert "Live notes draft" in draft
    assert "Use this draft as your starting point" in draft
    assert "The transcript is authoritative" in draft
    assert "Corrected from live notes:" in draft


def test_schema2_draft_overview_rendered(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA2_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert "Overview: Team discussed Q3 roadmap." in draft


def test_schema2_draft_timestamps_formatted(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA2_SIDECAR)
    draft = load_live_draft(tmp_path)
    # 120s = [2:00], 277.5s = [4:37]
    assert "[2:00]" in draft
    assert "[4:37]" in draft
    # 3665s => >= 1 hour: [1:01:05]
    assert "[1:01:05]" in draft


def test_schema2_draft_section_labels_present(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA2_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert "Key points:" in draft
    assert "Decisions:" in draft
    assert "Action items:" in draft
    assert "Open questions:" in draft


def test_schema2_draft_item_text_present(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA2_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert "Budget approved." in draft
    assert "Go with option A." in draft
    assert "Alice to draft proposal." in draft
    assert "Who owns marketing?" in draft


# ---------------------------------------------------------------------------
# load_live_draft: schema-1 rendering (no stamps)
# ---------------------------------------------------------------------------


def test_schema1_draft_items_have_no_timestamps(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA1_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert draft
    assert "First point" in draft
    assert "Second point" in draft
    # Schema 1 has no t field: no [m:ss] stamps on items
    assert "[" not in draft.split("Key points:")[1].split("Use this draft")[0].replace(
        "\n", ""
    ).replace("-", "")


def test_schema1_draft_overview_rendered(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA1_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert "Overview: Quick check-in." in draft


def test_schema1_empty_sections_omitted(tmp_path: Path) -> None:
    _write_sidecar(tmp_path, _SCHEMA1_SIDECAR)
    draft = load_live_draft(tmp_path)
    assert "Decisions:" not in draft
    assert "Action items:" not in draft
    assert "Open questions:" not in draft


# ---------------------------------------------------------------------------
# load_live_draft: missing / unreadable / malformed
# ---------------------------------------------------------------------------


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_live_draft(tmp_path) == ""


def test_symlinked_file_returns_empty(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text(json.dumps(_SCHEMA2_SIDECAR), encoding="utf-8")
    link = tmp_path / "live_summary.json"
    link.symlink_to(real)
    assert load_live_draft(tmp_path) == ""


def test_malformed_json_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "live_summary.json").write_text("not json!!!", encoding="utf-8")
    assert load_live_draft(tmp_path) == ""


def test_empty_sections_returns_empty(tmp_path: Path) -> None:
    data = {
        "schema": 2,
        "sections": {
            "overview": "",
            "key_points": [],
            "decisions": [],
            "action_items": [],
            "open_questions": [],
        },
    }
    _write_sidecar(tmp_path, data)
    assert load_live_draft(tmp_path) == ""


def test_oversized_rendered_block_returns_empty(tmp_path: Path) -> None:
    # Build a sidecar that produces > 24 000 chars when rendered.
    long_text = "x" * 200
    items = [{"text": long_text, "t": float(i)} for i in range(200)]
    data = {
        "schema": 2,
        "sections": {
            "overview": long_text,
            "key_points": items,
            "decisions": items,
            "action_items": items,
            "open_questions": items,
        },
    }
    _write_sidecar(tmp_path, data)
    assert load_live_draft(tmp_path) == ""


def test_oversized_raw_file_returns_empty(tmp_path: Path) -> None:
    # Write > 256 KiB of valid JSON.
    huge = {"schema": 2, "sections": {"overview": "x" * (256 * 1024 + 1)}}
    (tmp_path / "live_summary.json").write_text(json.dumps(huge), encoding="utf-8")
    assert load_live_draft(tmp_path) == ""


def test_malformed_schema2_items_skipped(tmp_path: Path) -> None:
    data = {
        "schema": 2,
        "sections": {
            "overview": "Good overview.",
            "key_points": [
                "not a dict",
                {"text": "", "t": 10.0},  # empty text
                {"text": "Valid point.", "t": 30.0},
                None,
                {"t": 10.0},  # missing text
            ],
            "decisions": [],
            "action_items": [],
            "open_questions": [],
        },
    }
    _write_sidecar(tmp_path, data)
    draft = load_live_draft(tmp_path)
    assert "Valid point." in draft
    assert "not a dict" not in draft


def test_non_finite_stamps_render_without_a_time(tmp_path: Path) -> None:
    data = {
        "schema": 2,
        "sections": {
            "key_points": [
                {"text": "Nan point.", "t": float("nan")},
                {"text": "Inf point.", "t": float("inf")},
            ],
        },
    }
    _write_sidecar(tmp_path, data)
    draft = load_live_draft(tmp_path)
    assert "- Nan point." in draft
    assert "- Inf point." in draft


# ---------------------------------------------------------------------------
# Admission: no live_draft -> no "live_draft" key; same digest as explicit ""
# ---------------------------------------------------------------------------


def test_admission_without_draft_has_no_live_draft_key(tmp_path: Path) -> None:
    store, _session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="nodraft", context_budget=4096
    )
    value = admission.to_dict()
    assert "live_draft" not in value


def test_admission_empty_draft_same_digest_as_no_draft(tmp_path: Path) -> None:
    store, _session, job = synthetic(tmp_path)
    a = admit_generation(
        store, "synthetic", 0, job, admission_id="a1", context_budget=4096
    )
    b = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="a1",
        context_budget=4096,
        live_draft="",
    )
    # Canonical bytes must be identical since both have no live_draft key.
    assert a.canonical_json == b.canonical_json
    assert a.sha256 == b.sha256


def test_admission_with_draft_contains_draft_key(tmp_path: Path) -> None:
    store, _session, job = synthetic(tmp_path)
    draft = "Live notes draft:\nOverview: hi\n\nUse this draft as your starting point."
    admission = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="withdraft",
        context_budget=4096,
        live_draft=draft,
    )
    value = admission.to_dict()
    assert value.get("live_draft") == draft


# ---------------------------------------------------------------------------
# Admission with draft: draft appears in system prompts and synthesis_prompt
# ---------------------------------------------------------------------------


def test_single_request_admission_keeps_draft_in_its_prompt(tmp_path: Path) -> None:
    """One request has no synthesis pass, so its own prompt carries the draft."""
    store, _session, job = synthetic(tmp_path)
    draft = "Live notes draft test content unique sentinel XYZ."
    admission = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="sysprompt",
        context_budget=4096,
        live_draft=draft,
    )
    value = admission.to_dict()
    assert len(admission_prompts(value)) == 1
    assert draft in admission_prompts(value)[0]["system"]


def test_segment_prompts_leave_the_draft_to_synthesis(tmp_path: Path) -> None:
    """Audit C11: several requests read the draft once, in synthesis only."""
    store, _session, job = synthetic(tmp_path, segments=True)
    draft = "Live notes draft segment sentinel QRS."
    value = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="segments",
        context_budget=4096,
        live_draft=draft,
    ).to_dict()
    plain = admit_generation(
        store, "synthetic", 0, job, admission_id="plain", context_budget=4096
    ).to_dict()
    assert len(admission_prompts(value)) == 2
    assert not any(draft in p["system"] for p in admission_prompts(value))
    assert admission_prompts(value) == admission_prompts(plain)
    assert draft in value["synthesis_prompt"]


def test_admission_draft_appears_in_synthesis_prompt(tmp_path: Path) -> None:
    store, _session, job = synthetic(tmp_path)
    draft = "Live notes draft synthesis sentinel ABC."
    admission = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="synthprompt",
        context_budget=4096,
        live_draft=draft,
    )
    value = admission.to_dict()
    assert draft in value["synthesis_prompt"]


# ---------------------------------------------------------------------------
# input_digest is unchanged by draft
# ---------------------------------------------------------------------------


def test_input_digest_unchanged_by_draft(tmp_path: Path) -> None:
    store, _session, job = synthetic(tmp_path)
    a = admit_generation(
        store, "synthetic", 0, job, admission_id="nd", context_budget=4096
    )
    b = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="wd",
        context_budget=4096,
        live_draft="some draft content",
    )
    snapshot_a = a.to_dict()["snapshot"]
    snapshot_b = b.to_dict()["snapshot"]
    assert snapshot_a["input_digest"] == snapshot_b["input_digest"]


# ---------------------------------------------------------------------------
# Targeted edit child admission records the draft but edits the parent only
# ---------------------------------------------------------------------------


def test_targeted_edit_records_draft_without_reseeding(tmp_path: Path) -> None:
    store, session, job = synthetic(tmp_path)
    parent = session / "summary.md"
    parent.write_text("## Summary\ninitial body\n")
    draft = "Live notes draft targeted edit sentinel DEF."
    child = admit_targeted_edit(
        store,
        "synthetic",
        0,
        job,
        ["fix this"],
        parent_path=parent,
        admission_id="child1",
        context_budget=4096,
        live_draft=draft,
    )
    value = child.to_dict()
    assert value["live_draft"] == draft
    assert not any(draft in p["system"] for p in admission_prompts(value))


def test_targeted_edit_without_draft_no_live_draft_key(tmp_path: Path) -> None:
    store, session, job = synthetic(tmp_path)
    parent = session / "summary.md"
    parent.write_text("## Summary\nbody\n")
    child = admit_targeted_edit(
        store,
        "synthetic",
        0,
        job,
        ["fix"],
        parent_path=parent,
        admission_id="child2",
        context_budget=4096,
    )
    value = child.to_dict()
    assert "live_draft" not in value


def test_bounded_seed_survives_large_full_history(tmp_path):
    """Long sessions keep full disk history and still seed the post-stop model."""
    from scarecrow.live_summary_requests import bounded_seed
    from tests.test_live_summary import sections

    state = sections("Long meeting")
    state["key_points"] = [
        {"text": f"Point {n}: " + "x" * 230, "t": n} for n in range(2000)
    ]
    state["action_items"] = [{"text": "Keep commitment", "t": 5}]
    full = {"schema": 2, "sections": state}
    (tmp_path / "live_summary.json").write_text(json.dumps(full))
    assert (tmp_path / "live_summary.json").stat().st_size > 256 * 1024
    (tmp_path / "live_summary_seed.json").write_text(
        json.dumps({"schema": 2, "sections": bounded_seed(state)})
    )
    draft = load_live_draft(tmp_path)
    assert "Keep commitment" in draft
    assert "Point 1999" in draft
    assert len(draft) <= 24000
    assert json.loads((tmp_path / "live_summary.json").read_text()) == full
