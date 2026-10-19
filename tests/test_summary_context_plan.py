"""Context planning: overflow first, lossless chunks, hierarchical synthesis."""

import json

import pytest

from scarecrow.summarizer.context_plan import (
    estimate_tokens,
    group_outputs,
    plan_prompts,
    split_text,
)
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.inspection import page_request, read_version_requests
from scarecrow.summarizer.stored_snapshot import admission_prompts
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def transcript(session, lines):
    (session / "transcript.jsonl").write_text(
        "".join(
            json.dumps({"type": "transcript", "text": text, "source": "sys"}) + "\n"
            for text in lines
        )
    )


def test_estimate_counts_codepoints_not_bytes():
    assert estimate_tokens("\U0001f600" * 8, 4) == 2
    assert estimate_tokens("", 4) == 0


def test_split_is_lossless_unicode_and_handles_overlong_lines():
    text = "a\n" + "\U0001f600é" * 50 + "\n\ntail☃"
    for capacity in (1, 3, 7, 40, 500):
        chunks = split_text(text, capacity)
        assert "".join(chunks) == text and text.endswith(chunks[-1])
        assert all(len(c) <= capacity for c in chunks)
    assert split_text("", 4) == [""]


def test_overflow_rejected_before_any_chunking():
    big = [{"system": "s" * 4000, "user": "u" * 10**6}]
    with pytest.raises(ValueError, match="context_overflow"):
        plan_prompts(
            big, "syn", context_budget=1000, output_budget=100, chars_per_token=4
        )
    with pytest.raises(ValueError, match="context_overflow"):
        plan_prompts(
            [{"system": "s", "user": "u"}],
            "syn",
            context_budget=100,
            output_budget=100,
            chars_per_token=4,
        )


def test_plan_is_deterministic_and_synthesis_feasibility_checked():
    prompts = [{"system": "s" * 40, "user": "line\n" * 500}]
    args = {"context_budget": 400, "output_budget": 50, "chars_per_token": 4}
    first = plan_prompts(prompts, "syn", **args)
    assert first == plan_prompts(prompts, "syn", **args)
    assert len(first[0]) > 1 and "".join(p["user"] for p in first[0]) == "line\n" * 500
    with pytest.raises(ValueError, match="synthesis_overflow"):
        plan_prompts(
            prompts,
            "s" * 1200,
            context_budget=400,
            output_budget=50,
            chars_per_token=4,
        )


def test_group_outputs_never_truncates_and_fails_without_progress():
    kw = {"context_budget": 200, "output_budget": 20, "chars_per_token": 4}
    outs = [f"o{i}" * 20 for i in range(6)]
    groups = group_outputs(outs, "syn", **kw)
    assert [t for g in groups for t in g] == outs and len(groups) < len(outs)
    with pytest.raises(ValueError, match="synthesis_overflow"):
        group_outputs(["x" * 1000], "syn", **kw)
    with pytest.raises(ValueError, match="synthesis_overflow"):
        group_outputs(["x" * 400, "y" * 400], "syn", **kw)


def chunked_run(tmp_path, budget=900, lines=200):
    store, session, job = synthetic(tmp_path)
    marks = [f"line-{i:03d} \U0001f600 unicode payload text here" for i in range(lines)]
    transcript(session, marks)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="big", context_budget=budget
    )
    llm = FakeCompletion(
        outputs=[f"## Summary\n\nOUT-{i:03d}" for i in range(60)]
        + ["## Summary\n\nEND"]
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
    )
    return store, session, admission, llm, outcome, marks


def test_oversized_transcript_is_chunked_then_synthesized_without_losing_tail(
    tmp_path,
):
    _store, session, admission, _llm, outcome, marks = chunked_run(tmp_path)
    value = admission.to_dict()
    prompts = admission_prompts(value)
    assert len(prompts) > 1
    assert "\n".join(marks) == "".join(p["user"] for p in prompts)
    assert prompts[-1]["user"].endswith(marks[-1])
    assert value["context_plan"]["requests"][-1]["chunk"] == len(prompts) - 1
    assert outcome.code == "ok"
    entries = read_version_requests(session, outcome.version.version_id)
    phases = [e["phase"] for e in entries]
    assert phases[: len(prompts)] == [f"segment-{i}" for i in range(len(prompts))]
    assert any(p.startswith("synthesis") for p in phases)
    synthesis_users = "".join(
        e["messages"][1]["content"] for e in entries if e["phase"].startswith("synth")
    )
    # every chunk output reached a synthesis request
    for i in range(len(prompts)):
        assert f"OUT-{i:03d}" in synthesis_users


def test_stored_requests_equal_fake_backend_invocations(tmp_path):
    _store, session, _admission, llm, outcome, _ = chunked_run(tmp_path)
    entries = read_version_requests(session, outcome.version.version_id)
    assert [e["messages"] for e in entries] == [c["messages"] for c in llm.calls]
    for entry, call in zip(entries, llm.calls, strict=True):
        assert entry["settings"] == {k: v for k, v in call.items() if k != "messages"}
        assert entry["context_budget"] == 900


def test_old_versions_remain_inspectable_after_newer_generation(tmp_path):
    store, session, job = synthetic(tmp_path)
    versions = []
    for name in ("first", "second"):
        admission = admit_generation(
            store, session.name, 0, job, admission_id=name, context_budget=4096
        )
        llm = FakeCompletion(outputs=[f"## Summary\n\n{name}"])
        versions.append(
            generate_summary_version(
                store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
            ).version
        )
    old = read_version_requests(session, "first")
    assert old and old[0]["phase"] == "initial"
    assert read_version_requests(session, "second")[0]["request_digest"] != "x"
    assert old == read_version_requests(session, "first")


def test_oversized_unicode_request_pages_reassemble_exactly():
    entry = {"phase": "initial", "messages": [{"content": "\U0001f600é" * 9000}]}
    text, cursor, parts = "", 0, 0
    while True:
        chunk, cursor, more = page_request(entry, cursor)
        text += chunk
        parts += 1
        if not more:
            break
    assert parts > 2 and text == json.dumps(
        entry, ensure_ascii=False, sort_keys=True, indent=1
    )
    with pytest.raises(ValueError, match="invalid_summary_cursor"):
        page_request(entry, len(text) + 1)
    with pytest.raises(ValueError, match="invalid_summary_cursor"):
        page_request(entry, -1)


def test_synthesis_feasibility_counts_the_join_separator():
    prompts = [{"system": "s" * 40, "user": "line\n" * 500}]
    args = {"context_budget": 400, "output_budget": 50, "chars_per_token": 4}
    # room 400 == two max outputs but leaves no space for the "\n\n" join
    with pytest.raises(ValueError, match="synthesis_overflow"):
        plan_prompts(prompts, "s" * 1000, **args)
    expanded, _ = plan_prompts(prompts, "s" * 996, **args)  # room 404
    assert len(expanded) > 1
    groups = group_outputs(["a" * 200, "b" * 200], "s" * 996, **args)
    assert groups == [["a" * 200, "b" * 200]]
