"""Human seals defer HTML/PDF; on-demand derivatives match eager rendering."""

import pytest

from scarecrow.summarizer.derivatives import (
    ensure_version_derivatives,
    has_deferred_derivatives,
)
from scarecrow.summarizer.postprocess import DERIVATIVE_NAMES
from scarecrow.summarizer.targeted_edits import publish_human_revision
from scarecrow.summarizer.versions import list_summary_versions, read_summary_version
from tests.test_recording_effective_snapshot import save, seal, seed


def _publish(store, session, admission_id, **kwargs):
    return publish_human_revision(
        store,
        "recording",
        session / "summary.md",
        "Edited body.",
        expected_revision=0,
        admission_id=admission_id,
        **kwargs,
    )


def _files(session, version_id):
    bundle = session / "summary_versions" / version_id
    return {name: (bundle / name).read_bytes() for name in DERIVATIVE_NAMES}


def _refuse(*_args, **_kwargs):
    raise AssertionError("a deferred publication must not render")


def test_human_revision_defers_every_derivative_and_still_verifies(tmp_path):
    store, session = seed(tmp_path)
    outcome = _publish(store, session, "human", html_renderer=_refuse)
    assert outcome.code == "ok"
    manifest = read_summary_version(session, "human").manifest
    assert has_deferred_derivatives(manifest)
    assert manifest["derivatives"]["summary.md"]["available"] is True
    for name in DERIVATIVE_NAMES:
        assert manifest["derivatives"][name] == {"available": False, "code": "deferred"}
        assert not (session / "summary_versions/human" / name).exists()


def test_inline_seal_publishes_without_rendering(tmp_path):
    store, session = seed(tmp_path)
    save(store)
    sealed = store.finish_human_draft(
        "recording",
        intent_id="human-1-test",
        draft_sequence=1,
        html_renderer=_refuse,
        pdf_adapter=_refuse,
    )
    version_id = store.load_document("recording").summary_selection["version_id"]
    assert sealed is not None
    assert has_deferred_derivatives(read_summary_version(session, version_id).manifest)


def test_ensured_derivatives_are_byte_identical_to_eager_rendering(tmp_path):
    """Real HTML renderer and real PDF worker, eager versus deferred-then-ensured."""
    store, session = seed(tmp_path)
    eager = _publish(store, session, "eager", defer_derivatives=False).version
    receipts = eager.manifest["derivatives"]
    if not receipts["summary.pdf"]["available"]:
        pytest.skip("PDF worker unavailable on this host")
    assert not has_deferred_derivatives(eager.manifest)
    _publish(store, session, "lazy")
    child = ensure_version_derivatives(store, "recording", "lazy").version
    assert child.version_id == "lazy-derivatives"
    assert child.manifest["origin"] == "export"
    assert child.manifest["parent"]["version_id"] == "lazy"
    assert child.summary_bytes == eager.summary_bytes
    assert _files(session, child.version_id) == _files(session, "eager")
    # A second eager render agrees too: the title no longer names staging.
    _publish(store, session, "eager-again", defer_derivatives=False)
    assert _files(session, "eager-again") == _files(session, "eager")
    assert b".generation-" not in _files(session, "eager")["summary.html"]


def test_ensure_is_idempotent_across_revisions_and_leaves_the_document(tmp_path):
    store, session = seed(tmp_path)
    _publish(store, session, "lazy")
    calls = []

    def renderer(directory, **kwargs):
        from scarecrow.html_report import render_session_report

        calls.append(kwargs["output_name"])
        return render_session_report(directory, **kwargs)

    def pdf(html, out):
        out.write_bytes(b"PDF:" + html.read_bytes())
        return True

    before = store.load_document("recording")
    first = ensure_version_derivatives(
        store, "recording", "lazy", html_renderer=renderer, pdf_adapter=pdf
    )
    after = store.load_document("recording")
    assert (after.revision, after.summary_selection) == (
        before.revision,
        before.summary_selection,
    )
    assert len(calls) == 2
    # Move the document on; a later call reuses the child without rendering.
    save(store)
    seal(store)
    assert store.load_document("recording").revision > before.revision
    again = ensure_version_derivatives(
        store, "recording", "lazy", html_renderer=_refuse, pdf_adapter=_refuse
    )
    assert again.version.version_id == first.version.version_id
    assert again.version.manifest_json == first.version.manifest_json
    assert len(calls) == 2


def test_an_eagerly_rendered_version_is_returned_as_is(tmp_path):
    store, session = seed(tmp_path)

    def pdf(html, out):
        out.write_bytes(b"PDF")
        return True

    _publish(store, session, "eager", defer_derivatives=False, pdf_adapter=pdf)
    count = len(list_summary_versions(session))
    outcome = ensure_version_derivatives(store, "recording", "eager")
    assert outcome.version.version_id == "eager"
    assert len(list_summary_versions(session)) == count
