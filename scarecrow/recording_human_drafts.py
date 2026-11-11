"""One durable editing transaction per recording, outside formal Undo history."""

from __future__ import annotations

import contextlib
import copy
import json

from .atomic_io import atomic_write_bytes
from .recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentSourceConflictError,
    DocumentValidationError,
    _read_file_safe,
    compute_digest,
    compute_entry_digest,
)
from .recording_document_history import build_history_payload, state_at
from .recording_document_mutations import (
    build_corrections,
    human_draft_candidate,
    require_guards,
)
from .recording_document_mutations import human_draft_request_digest as _receipt_digest
from .recording_document_projection import project_recording_document
from .recording_root_summary import legacy_root_summary, publish_root_summary
from .recording_summary_selection import reconcile
from .session_layout import RECORDING_HUMAN_DRAFT, SUMMARY_VERSIONS

DRAFT_FILENAME = RECORDING_HUMAN_DRAFT.name
MAX_DRAFT_BYTES = 256 * 1024


def read_draft(session) -> dict | None:
    """Read a bounded regular draft; future schemas fail closed."""
    path = RECORDING_HUMAN_DRAFT.at(session)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        value = json.loads(_read_file_safe(path, max_bytes=MAX_DRAFT_BYTES))
        if (
            type(value.get("version")) is not int
            or value["version"] != 1
            or type(value.get("draft_sequence")) is not int
            or value["draft_sequence"] < 1
            or value.get("kind") not in {"transcript", "summary", "tasks"}
            or value.get("state") not in {"saved", "sealing", "committed", "cancelled"}
            or not isinstance(value.get("intent_id"), str)
            or not isinstance(value.get("payload"), dict)
            or not isinstance(value.get("binding"), dict)
        ):
            raise ValueError("invalid human draft envelope")
        if value["binding_digest"] != compute_entry_digest(value["binding"]):
            raise ValueError("human draft binding mismatch")
        if value.get("payload_digest") != compute_entry_digest(
            value["payload"]
        ) or value.get("request_digest") != _receipt_digest(value):
            raise ValueError("human draft payload or request mismatch")
        if value.get("target_entry_ids") != [
            edit.get("entry_id", "") for edit in value["payload"].get("edits", [])
        ]:
            raise ValueError("human draft target descriptor mismatch")
        return value
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise DocumentCorruptError("invalid durable human draft") from exc


def _write(store, session, draft):
    draft["payload_digest"] = compute_entry_digest(draft["payload"])
    draft["request_digest"] = _receipt_digest(draft)
    draft["target_entry_ids"] = [
        edit.get("entry_id", "") for edit in draft["payload"].get("edits", [])
    ]
    raw = json.dumps(draft, sort_keys=True, allow_nan=False).encode()
    if len(raw) > MAX_DRAFT_BYTES:
        raise DocumentCapacityError("human draft exceeds byte budget")
    path = RECORDING_HUMAN_DRAFT.at(session)
    if path.is_symlink():
        raise DocumentValidationError("symlink human draft")

    @contextlib.contextmanager
    def publish():
        with store._publish():
            if (
                compute_digest(_read_file_safe(session / "transcript.jsonl"))
                != draft["binding"]["source_sha256"]
            ):
                raise DocumentConflictError("human draft source changed")
            yield

    atomic_write_bytes(path, raw, mode=0o600, publish=publish)


def _editable(doc):
    if doc.has_conflict:
        raise DocumentSourceConflictError(
            doc.conflict_reason or "human draft source changed"
        )
    if doc.is_read_only:
        raise DocumentReadOnlyError("human draft requires an editable recording")


def _validate_payload(doc, kind, payload):
    if not isinstance(payload, dict):
        raise DocumentValidationError("draft payload must be an object")
    if kind == "transcript":
        if (
            set(payload) != {"edits"}
            or not isinstance(payload["edits"], list)
            or not 1 <= len(payload["edits"]) <= 256
        ):
            raise DocumentValidationError("draft edits must be bounded")
        build_corrections(
            payload["edits"],
            {e.entry_id: e for e in doc.entries},
            state_at(
                doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
            ),
            "draft",
        )
    elif kind == "summary":
        from .summary_compose import summary_body

        # Only the body is editable: the footer and Action Items belong to the
        # parent version and are recomposed at publication.
        if (
            set(payload) != {"text"}
            or not isinstance(payload["text"], str)
            or not summary_body(payload["text"])
        ):
            raise DocumentValidationError("draft summary must contain text")
    elif kind == "tasks":
        from .summary_compose import normalize_done

        tasks = payload.get("tasks")
        if (
            not {"tasks"} <= set(payload) <= {"tasks", "done"}
            or not isinstance(tasks, list)
            or len(tasks) > 256
            or any(
                not isinstance(t, str) or not t.strip() or "\n" in t or "\r" in t
                for t in tasks
            )
        ):
            raise DocumentValidationError("draft tasks must be bounded single lines")
        try:
            normalize_done(payload.get("done"), len(tasks))
        except ValueError as exc:
            raise DocumentValidationError(
                "draft done must list unique task indices"
            ) from exc
    else:
        raise DocumentValidationError("unsupported human draft kind")
    if len(json.dumps(payload).encode()) > 128 * 1024:
        raise DocumentCapacityError("human draft payload exceeds limit")


def save_draft(
    store,
    recording_id,
    *,
    kind,
    payload,
    intent_id,
    draft_sequence,
    expected_revision,
    expected_source_sha256,
    expected_input_digest,
):
    """Persist a debounce atomically without a formal mutation or model call.

    New IDs start ``human-<first draft_sequence>-``. A monotonically increasing
    recording sequence makes an expired/cancelled ID impossible to remint.
    """
    from .summarizer.requests import safe_id
    from .summarizer.targeted_edits import freeze_parent

    safe_id(intent_id)
    if type(draft_sequence) is not int or draft_sequence < 1:
        raise DocumentValidationError("invalid draft sequence")
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        _editable(doc)
        previous = read_draft(session)
        if previous and previous["intent_id"] == intent_id:
            binding = previous["binding"]
            if (
                binding["revision"] != expected_revision
                or binding["source_sha256"] != expected_source_sha256
                or binding["input_digest"] != expected_input_digest
            ):
                raise DocumentConflictError("draft guard intent collision")
            if previous["state"] != "saved":
                raise DocumentConflictError("reconcile the original sealed intent")
            if draft_sequence == previous["draft_sequence"]:
                if previous["payload"] != payload or previous["kind"] != kind:
                    raise DocumentConflictError("draft sequence collision")
                _require_binding(doc, previous, session)
                return previous
        if draft_sequence != (previous["draft_sequence"] if previous else 0) + 1:
            raise DocumentConflictError("stale draft sequence; reload durable draft")
        if (
            previous
            and previous["state"] in {"saved", "sealing"}
            and previous["intent_id"] != intent_id
        ):
            raise DocumentConflictError("reconcile the pending human draft first")
        require_guards(doc, expected_revision, expected_source_sha256)
        projection = project_recording_document(doc)
        if projection["input_digest"] != expected_input_digest:
            raise DocumentConflictError("human draft input changed")
        _validate_payload(doc, kind, payload)
        if previous and previous["intent_id"] == intent_id:
            binding = previous["binding"]
            if kind != previous["kind"]:
                raise DocumentConflictError("draft kind collision")
            _require_binding(doc, previous, session)
        else:
            if not intent_id.startswith(f"human-{draft_sequence}-"):
                raise DocumentConflictError("expired draft nonce; do not remint")
            parent = None
            if kind in {"summary", "tasks"}:
                path = summary_parent_path(session, doc)
                _, parent = freeze_parent(session, path)
            binding = {
                "recording_id": recording_id,
                "revision": doc.revision,
                "source_sha256": doc.source_sha256,
                "input_digest": expected_input_digest,
                "parent": parent,
                "intent_id": intent_id,
                "kind": kind,
            }
        draft = {
            "version": 1,
            "draft_sequence": draft_sequence,
            "intent_id": intent_id,
            "kind": kind,
            "state": "saved",
            "payload": copy.deepcopy(payload),
            "binding": binding,
            "binding_digest": compute_entry_digest(binding),
        }
        if doc.document_version < 3:
            # Advertise the durable feature boundary before publishing text that
            # a prior v2 reader cannot resolve. The normal atomic writer retains
            # the exact verified predecessor; no human history/receipt is added.
            payload = build_history_payload(
                doc,
                None,
                None,
                state_at(
                    doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
                ),
                max_bytes=store.history_byte_budget,
            )
            payload["version"] = 3
            store._commit(session, payload)
        _write(store, session, draft)
        return draft


def summary_parent_path(session, doc):
    """Resolve the selected immutable parent, retaining legacy originals.

    Raises:
        FileNotFoundError: Nothing is selected and no legacy original exists
            (an owned root copy is not one).
    """
    if doc.summary_selection:
        return (
            SUMMARY_VERSIONS.at(session)
            / doc.summary_selection["version_id"]
            / "summary.md"
        )
    legacy = legacy_root_summary(session)
    if legacy is None:
        raise FileNotFoundError("no legacy summary original")
    return legacy


def _require_binding(doc, draft, session=None):
    binding = draft["binding"]
    if binding["recording_id"] != doc.session_id:
        raise DocumentConflictError("foreign human draft")
    require_guards(doc, binding["revision"], binding["source_sha256"])
    if project_recording_document(doc)["input_digest"] != binding["input_digest"]:
        raise DocumentConflictError("human draft input changed")
    if binding["parent"] is not None and doc.summary_selection.get(
        "version_id"
    ) != binding["parent"].get("version_id"):
        raise DocumentConflictError("human draft parent changed")
    if session is not None and binding["parent"] is not None:
        from .summarizer.targeted_edits import freeze_parent

        _, parent = freeze_parent(session, summary_parent_path(session, doc))
        if parent != binding["parent"]:
            raise DocumentConflictError("human draft parent drift")


def finish_draft(
    store,
    recording_id,
    *,
    intent_id,
    draft_sequence,
    cancel=False,
    acknowledge_nonundoable=False,
    html_renderer=None,
    pdf_adapter=None,
    expected_revision=None,
    expected_source_sha256=None,
):
    """Seal exactly one transaction; capacity leaves the same durable intent.

    Acknowledgement changes no identity. An unknown publication is reconciled
    through the shared immutable publisher journal before any retry.
    """
    from .summarizer.targeted_edits import freeze_parent, publish_human_revision
    from .task_review import publish_reviewed_tasks

    if type(cancel) is not bool or type(acknowledge_nonundoable) is not bool:
        raise DocumentValidationError("invalid draft disposition")
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        draft = read_draft(session)
        if (
            not draft
            or draft["intent_id"] != intent_id
            or draft["draft_sequence"] != draft_sequence
        ):
            raise DocumentConflictError("human draft identity changed")
        if (
            expected_revision is not None
            and expected_revision != draft["binding"]["revision"]
        ) or (
            expected_source_sha256 is not None
            and expected_source_sha256 != draft["binding"]["source_sha256"]
        ):
            raise DocumentConflictError("draft seal guard intent collision")
        doc = store.load_document(recording_id)
        request_digest = _receipt_digest(draft)
        prior = reconcile(doc, intent_id, request_digest)
        if prior:
            draft.update(state="committed", receipt=prior.to_dict())
            _write(store, session, draft)
            return prior.to_dict()
        if draft["state"] == "committed":
            raise DocumentCapacityError("original draft receipt expired; do not retry")
        if draft["state"] == "cancelled":
            if cancel:
                return draft
            raise DocumentConflictError("draft was cancelled")
        _editable(doc)
        _require_binding(doc, draft, session)
        if not cancel:
            # An older stored draft that no longer validates must stay cancellable.
            _validate_payload(doc, draft["kind"], draft["payload"])
        if cancel:
            if draft["state"] == "sealing" and draft["kind"] != "transcript":
                # A complete unselected child is safe to abandon; an unknown
                # publisher outcome must be reconciled first, never retried.
                from .summarizer.versions import read_summary_version

                try:
                    read_summary_version(session, intent_id)
                except (ValueError, OSError) as exc:
                    raise DocumentConflictError(
                        "reconcile publication before cancellation"
                    ) from exc
            draft["state"] = "cancelled"
            _write(store, session, draft)
            return draft
        if draft["kind"] == "transcript":
            try:
                human_draft_candidate(
                    store, doc, draft, acknowledge_nonundoable=acknowledge_nonundoable
                )
            except DocumentCapacityError as exc:
                draft["capacity_explanation"] = str(exc)
                _write(store, session, draft)
                raise
        draft.pop("capacity_explanation", None)
        draft["state"] = "sealing"
        _write(store, session, draft)
    # The shared publisher acquires recording locks itself. Do not nest flock.
    version = None
    if draft["kind"] != "transcript":
        path = summary_parent_path(session, doc)
        _, parent = freeze_parent(session, path)
        if parent != draft["binding"]["parent"]:
            raise DocumentConflictError("human draft parent drift")
        kwargs = dict(
            expected_revision=doc.revision,
            admission_id=intent_id,
            parent_identity=parent,
            admitted_input_digest=draft["binding"]["input_digest"],
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
        )

        def preflight(candidate):
            with store._lock_session(session):
                current = store.load_document(recording_id)
                if read_draft(session) != draft:
                    raise DocumentConflictError(
                        "human draft changed before publication"
                    )
                _editable(current)
                _require_binding(current, draft, session)
                human_draft_candidate(
                    store,
                    current,
                    draft,
                    candidate,
                    acknowledge_nonundoable=acknowledge_nonundoable,
                )

        kwargs["publication_guard"] = preflight
        try:
            if draft["kind"] == "tasks":
                outcome = publish_reviewed_tasks(
                    store,
                    recording_id,
                    path,
                    draft["payload"]["tasks"],
                    done=draft["payload"].get("done"),
                    **kwargs,
                )
            else:
                outcome = publish_human_revision(
                    store, recording_id, path, draft["payload"]["text"], **kwargs
                )
        except DocumentCapacityError as exc:
            with store._lock_session(session):
                if read_draft(session) == draft:
                    draft["state"] = "saved"
                    draft["capacity_explanation"] = str(exc)
                    _write(store, session, draft)
            raise
        version = outcome.version
        if version is None or outcome.code != "ok":
            raise DocumentConflictError(
                "human publication outcome unresolved; reconcile same intent"
            )
    with store._lock_session(session):
        current = read_draft(session)
        if current != draft:
            raise DocumentConflictError("human draft changed during publication")
        doc = store.load_document(recording_id)
        prior = reconcile(doc, intent_id, request_digest)
        if prior:
            publish_root_summary(session)  # a retry heals a failed publish
            return prior.to_dict()
        _editable(doc)
        _require_binding(doc, draft, session)
        corrections, history, receipt = human_draft_candidate(
            store, doc, draft, version, acknowledge_nonundoable=acknowledge_nonundoable
        )
        store._persist_revision(
            session,
            doc,
            history,
            receipt,
            corrections,
            acknowledge_nonundoable=acknowledge_nonundoable,
        )
        draft.update(state="committed", receipt=receipt.to_dict())
        _write(store, session, draft)
        # A publish failure never fails or rolls back the committed draft.
        publish_root_summary(session)
        return receipt.to_dict()
