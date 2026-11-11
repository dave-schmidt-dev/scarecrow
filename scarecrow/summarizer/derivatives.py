"""Create deferred HTML and PDF derivatives of a published summary version on demand.

Sealing a human edit publishes ``summary.md`` alone (see
``postprocess.deferred_version_exports``) because rendering the HTML and PDF takes
seconds. A caller that needs those files asks here; the result is the existing
verified re-export child, so no completed bundle is ever modified.
"""

from __future__ import annotations

from scarecrow.session_layout import SUMMARY_VERSIONS

from .generation import GenerationOutcome
from .postprocess import DERIVATIVE_NAMES
from .targeted_edits import reexport_summary_version
from .versions import read_summary_version

SUFFIX = "-derivatives"


def has_deferred_derivatives(manifest: dict) -> bool:
    """Whether the bundle recorded any derivative as deferred rather than rendered."""
    receipts = manifest.get("derivatives", {})
    return any(
        receipts.get(name, {}).get("code") == "deferred" for name in DERIVATIVE_NAMES
    )


def ensure_version_derivatives(
    store,
    recording_id: str,
    version_id: str,
    *,
    expected_revision: int | None = None,
    html_renderer=None,
    pdf_adapter=None,
) -> GenerationOutcome:
    """Return a version carrying rendered derivatives for ``version_id``.

    A bundle whose derivatives were rendered at publication is returned as is.
    A bundle with deferred derivatives gets one export child under the stable
    admission id ``<version_id>-derivatives``, so repeating the call reconciles to
    the same child instead of rendering again. The child keeps the parent's
    summary text and frozen input, so its derivatives are byte-identical to what
    an eager publication would have rendered.
    """
    session = store.validate_address(recording_id)
    version = read_summary_version(session, version_id)
    if not has_deferred_derivatives(version.manifest):
        return GenerationOutcome(version, "unselected", "ok")
    child_id = version_id[: 128 - len(SUFFIX)] + SUFFIX
    if (SUMMARY_VERSIONS.at(session) / child_id).is_dir():
        # A later call (perhaps at a newer document revision) reuses the
        # verified child; re-admitting would collide on ``expected_revision``.
        child = read_summary_version(session, child_id)
        if child.manifest.get("parent", {}).get("version_id") != version_id:
            raise ValueError("admission_collision")
        return GenerationOutcome(child, "unselected", "ok")
    if expected_revision is None:
        expected_revision = store.load_document(recording_id).revision
    return reexport_summary_version(
        store,
        recording_id,
        version_id,
        expected_revision=expected_revision,
        admission_id=child_id,
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
    )
