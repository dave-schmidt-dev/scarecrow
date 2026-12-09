"""RuntimeCoordinator mixin for bounded archive recording documents and search."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from scarecrow.recording_document import (
    DEFAULT_PAGE_BYTES,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
    validate_fields,
)
from scarecrow.recording_document_history import (
    NonUndoableAcknowledgementRequiredError,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeResponse,
)
from scarecrow.session.rename_handoff import AddressBook

from .archive_executor import ArchiveExecutor
from .live_publication import LivePublisher
from .recording_speaker_corrections import RecordingSpeakerCorrectionsMixin

log = logging.getLogger("scarecrow.native_runtime.recording_documents")


class RecordingDocumentsMixin(RecordingSpeakerCorrectionsMixin):
    """Bounded library/archive operations independent of live capture lifecycle."""

    def _init_recording_documents(
        self,
        recordings_root: Path | str | None = None,
        max_workers: int = 2,
    ) -> None:
        if recordings_root is None:
            from scarecrow import config

            recordings_root = config.config.DEFAULT_RECORDINGS_DIR
        root = Path(recordings_root).expanduser().resolve()
        self.document_store = RecordingDocumentStore(root)
        self._archive_executor = ArchiveExecutor(max_workers=max_workers)
        self._archive_shutting_down = False
        self._archive_pending = 0
        self._archive_pending_lock = threading.Lock()
        self._archive_max_pending = 16
        self.live_publisher = LivePublisher(
            lambda **event: self.emit_recording_live(**event)
        )
        from .speaker_summary_refresh import SpeakerSummaryRefresh

        self.speaker_summary_refresh = SpeakerSummaryRefresh(self)

    def build_address_book(self) -> AddressBook:
        """Fenced rename handoff bound to this runtime's store and live stream."""
        store = self.document_store

        def publish(address: str) -> None:
            rid = book.resolve(address).recording_id
            if rid is not None:
                self.live_publisher.rebind(rid, address)

        book = AddressBook(
            store.recordings_root,
            drain=self.live_publisher.drain,
            publish=publish,
            store_lock=store.session_lock,
        )
        return book

    def fence_recording_documents(self) -> None:
        """Stop admission and publication before capture durable close."""
        self._archive_shutting_down = True
        self.speaker_summary_refresh.close()
        if not self.document_store.close():
            log.warning("Publication already in flight; reconcile its durable receipt")

    def shutdown_recording_documents(self, wait_timeout: float = 5.0) -> None:
        """Finitely drain workers after capture has durably closed."""
        self.fence_recording_documents()
        self._archive_executor.shutdown(wait_timeout)

    def dispatch_archive_command(self, command: RuntimeCommand) -> RuntimeResponse:
        """Validate and dispatch one archive command synchronously or via executor."""
        if self._archive_shutting_down:
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.SHUTTING_DOWN,
                error="archive service is shutting down",
                command=command.name.value,
            )

        name = command.name
        payload = command.payload

        try:
            if name is CommandName.RECORDING_EXPORT or name.value.startswith(
                "recording_trash_"
            ):
                from .recording_trash import archive_file_response

                return archive_file_response(self.document_store, command, self.state)
            if name is CommandName.PHONE_RESULT_SNAPSHOT:
                from .phone_results import result_response

                return result_response(self.document_store, command, self.state)
            if name is CommandName.RECORDING_SEARCH:
                validate_fields(
                    payload, {"query": str}, {"cursor": str, "batch_size": int}
                )
            else:
                validate_fields(
                    payload,
                    {},
                    {
                        "session_id": str,
                        "address": str,
                        "mutation_id": str,
                        "cursor": int,
                        "byte_budget": int,
                        "expected_revision": int,
                        "target_revision": int,
                        "expected_source_sha256": str,
                        "edits": list,
                        "human_draft": dict,
                        "speaker_split": dict,
                        "participant_metadata": dict,
                        "participant_metadata_context": bool,
                        "acknowledge_nonundoable": bool,
                        "recording_id": str,
                        "run_id": str,
                        "segment_id": str,
                        "source": str,
                        "cluster_label": str,
                        "name": str,
                        "remember": bool,
                        "entry_id": str,
                        "confirm_whole_entry": bool,
                        "library_person_id": str,
                        "version_id": str,
                        "pair_id": str,
                        "manifest_digest": str,
                    },
                )
            speaker_response = self._dispatch_recording_speaker_correction(command)
            if speaker_response is not None:
                return speaker_response
            if name in {
                CommandName.RECORDING_SNAPSHOT,
                CommandName.RECORDING_SUMMARY_SELECT,
            }:
                recording_id = payload.get(
                    "recording_id",
                    payload.get("session_id", payload.get("address", "")),
                )
                if name is CommandName.RECORDING_SNAPSHOT:
                    from scarecrow.recording_effective_snapshot import (
                        snapshot_wire_identity,
                    )

                    result = snapshot_wire_identity(
                        self.document_store.snapshot_for_job(
                            recording_id, payload.get("expected_revision")
                        )
                    )
                else:
                    result = self.document_store.select_summary_version(
                        recording_id,
                        payload.get("version_id"),
                        payload.get("expected_revision"),
                        payload.get("mutation_id"),
                        payload.get("expected_source_sha256"),
                    ).to_dict()
                if len(json.dumps(result).encode()) > DEFAULT_PAGE_BYTES:
                    raise DocumentCapacityError(
                        "canonical payload exceeds frame budget"
                    )
                return RuntimeResponse(
                    request_id=command.request_id,
                    ok=True,
                    state=self.state,
                    payload=result,
                    command=name.value,
                )

            if name in {CommandName.RECORDING_DOCUMENT, CommandName.RECORDING_READ}:
                session_id = str(payload.get("session_id", payload.get("address", "")))
                cursor = int(payload.get("cursor", 0))
                byte_budget = int(payload.get("byte_budget", DEFAULT_PAGE_BYTES))
                if cursor == 0:
                    self.speaker_summary_refresh.recover_pending_release(session_id)
                doc = self.document_store.load_document(session_id)
                from scarecrow.recording_effective_snapshot import (
                    document_page_payload,
                    effective_snapshot_for_document,
                    overlay_document,
                )

                effective = effective_snapshot_for_document(
                    doc, self.document_store.validate_address(session_id)
                )
                latest_history = doc.history[-1] if doc.history else None
                refresh_action = latest_history.action if latest_history else None
                if latest_history is not None and latest_history.action == "undo":
                    reverted_revision = latest_history.reverted_revision
                    if reverted_revision is None:
                        refresh_action = None
                    else:
                        # An undo may span several revisions; any undone
                        # speaker action changes the summary's speaker labels.
                        undone = {
                            entry.action
                            for entry in doc.history
                            if reverted_revision
                            < entry.revision
                            < latest_history.revision
                        }
                        refresh_action = next(
                            (
                                action
                                for action in ("assign_voice", "publish_live_speakers")
                                if action in undone
                            ),
                            None,
                        )
                if (
                    cursor == 0
                    and refresh_action in {"assign_voice", "publish_live_speakers"}
                    and (
                        not effective.selected_summary_version_id
                        or effective.to_dict().get("selected_summary_stale")
                    )
                ):
                    self.speaker_summary_refresh.request(session_id, doc.revision)
                from scarecrow.recording_recovered_intervals import (
                    read_recording_recovered_intervals,
                )

                recovered = read_recording_recovered_intervals(
                    self.document_store.validate_address(session_id)
                )
                from scarecrow.recording_audio_seek import RecordingAudioSeekProjector

                audio_seek_projector = RecordingAudioSeekProjector(
                    self.document_store.validate_address(session_id),
                    doc.session_id,
                    doc.source_sha256,
                )

                def enrich_audio_seek(entry):
                    return audio_seek_projector.for_entry(entry)

                doc, human_draft = overlay_document(
                    doc, self.document_store.validate_address(session_id)
                )
                if cursor == 0:
                    self.live_publisher.resync_for_read(session_id)
                if cursor > 0 and (
                    payload.get("expected_revision") != doc.revision
                    or payload.get("expected_source_sha256") != doc.source_sha256
                ):
                    raise DocumentConflictError("document cursor identity changed")
                response_payload = document_page_payload(
                    doc,
                    effective,
                    human_draft,
                    cursor=cursor,
                    byte_budget=byte_budget,
                    request_id=command.request_id,
                    command_name=name.value,
                    state=self.state,
                    recovered_intervals=recovered.page_rows(),
                    recovered_intervals_identity=recovered.identity,
                    entry_enrichment=enrich_audio_seek,
                )
                if payload.get("participant_metadata_context") is True:
                    if (
                        payload.get("expected_revision") != doc.revision
                        or payload.get("expected_source_sha256") != doc.source_sha256
                    ):
                        raise DocumentConflictError(
                            "participant metadata context identity changed"
                        )
                    from scarecrow.recording_document_participants import (
                        source_participants,
                    )

                    members, roster_revision, note_digest, _ = source_participants(
                        doc, self.document_store.validate_address(session_id)
                    )
                    response_payload["document_feature_version"] = 3
                    response_payload["participant_metadata_context"] = {
                        "version": 1,
                        "note_sha256": note_digest,
                        "roster_revision": roster_revision,
                    }
                    response_payload["participant_roster"] = members
                    response_payload["participant_metadata"] = doc.participant_metadata
                response = RuntimeResponse(
                    request_id=command.request_id,
                    ok=True,
                    state=self.state,
                    payload=response_payload,
                    command=name.value,
                )
                from scarecrow.native_bridge.framing import (
                    BRIDGE_PROTOCOL,
                    encode_frame,
                )
                from scarecrow.recording_document import (
                    MAX_DOCUMENT_BYTES,
                    MAX_FRAME_BYTES,
                )

                try:
                    encoded = encode_frame(
                        {"protocol": BRIDGE_PROTOCOL, **response.to_message()},
                        max_bytes=MAX_DOCUMENT_BYTES * 2,
                    )
                except ValueError as exc:
                    raise DocumentCapacityError(
                        "document response exceeds frame capacity"
                    ) from exc
                if len(encoded) > min(byte_budget, MAX_FRAME_BYTES):
                    raise DocumentCapacityError(
                        "document response exceeds requested byte budget"
                    )
                return response

            if name in {CommandName.RECORDING_EDIT, CommandName.RECORDING_UNDO}:
                if (
                    "expected_revision" not in payload
                    or "expected_source_sha256" not in payload
                ):
                    raise DocumentValidationError(
                        "revision and source SHA guards are required"
                    )
                source_sha = payload["expected_source_sha256"]
                if (
                    not isinstance(source_sha, str)
                    or len(source_sha) != 64
                    or any(c not in "0123456789abcdef" for c in source_sha)
                ):
                    raise DocumentValidationError("invalid expected source SHA")
            if name is CommandName.RECORDING_EDIT:
                session_id = str(payload.get("session_id", payload.get("address", "")))
                mutation_id = str(payload.get("mutation_id", ""))
                edits = list(payload.get("edits", []))
                expected_rev = payload.get("expected_revision")
                expected_hash = payload.get("expected_source_sha256")
                exp_rev_int = int(expected_rev) if expected_rev is not None else None
                exp_hash_str = str(expected_hash) if expected_hash is not None else None
                if "human_draft" in payload:
                    draft = dict(payload["human_draft"])
                    operation = draft.pop("operation", None)
                    if edits or any(
                        key in payload
                        for key in ("participant_metadata", "speaker_split")
                    ):
                        raise DocumentValidationError(
                            "human draft is a separate transaction"
                        )
                    if operation == "save":
                        validate_fields(
                            draft,
                            {
                                "kind": str,
                                "payload": dict,
                                "intent_id": str,
                                "draft_sequence": int,
                                "expected_input_digest": str,
                            },
                        )
                        result = self.document_store.save_human_draft(
                            session_id,
                            **draft,
                            expected_revision=exp_rev_int,
                            expected_source_sha256=exp_hash_str,
                        )
                    elif operation in {"seal", "cancel"}:
                        validate_fields(
                            draft, {"intent_id": str, "draft_sequence": int}
                        )
                        result = self.document_store.finish_human_draft(
                            session_id,
                            **draft,
                            cancel=operation == "cancel",
                            expected_revision=exp_rev_int,
                            expected_source_sha256=exp_hash_str,
                            acknowledge_nonundoable=payload.get(
                                "acknowledge_nonundoable", False
                            ),
                        )
                    else:
                        raise DocumentValidationError("invalid human draft operation")
                    if len(json.dumps(result).encode()) > DEFAULT_PAGE_BYTES:
                        # Persistence is proven even if text cannot fit the frame.
                        result = {k: v for k, v in result.items() if k != "payload"}
                    return RuntimeResponse(
                        command.request_id,
                        True,
                        self.state,
                        payload=result,
                        command=name.value,
                    )
                receipt = self._save_recording_speaker_correction(
                    session_id,
                    payload,
                    edits,
                    mutation_id,
                    exp_rev_int,
                    exp_hash_str,
                )
                if receipt is None:
                    receipt = self.document_store.apply_edits(
                        session_id,
                        edits=edits,
                        mutation_id=mutation_id,
                        expected_revision=exp_rev_int,
                        expected_source_sha256=exp_hash_str,
                        acknowledge_nonundoable=payload.get(
                            "acknowledge_nonundoable", False
                        ),
                    )
                return RuntimeResponse(
                    request_id=command.request_id,
                    ok=True,
                    state=self.state,
                    payload=receipt.to_dict(),
                    command=name.value,
                )

            if name is CommandName.RECORDING_UNDO:
                session_id = str(payload.get("session_id", payload.get("address", "")))
                mutation_id = str(payload.get("mutation_id", ""))
                expected_rev = payload.get("expected_revision")
                target_rev = payload.get("target_revision")
                exp_rev_int = int(expected_rev) if expected_rev is not None else None
                tgt_rev_int = int(target_rev) if target_rev is not None else None
                before_voices = self.document_store.recording_voice_read(session_id)
                receipt = self.document_store.undo(
                    session_id,
                    mutation_id=mutation_id,
                    expected_revision=exp_rev_int,
                    target_revision=tgt_rev_int,
                    expected_source_sha256=payload["expected_source_sha256"],
                    acknowledge_nonundoable=payload.get(
                        "acknowledge_nonundoable", False
                    ),
                )
                after_voices = self.document_store.recording_voice_read(session_id)
                if any(
                    before_voices[key] != after_voices[key]
                    for key in ("effective_mapping", "entry_overrides")
                ):
                    self.speaker_summary_refresh.request(session_id, receipt.revision)
                return RuntimeResponse(
                    request_id=command.request_id,
                    ok=True,
                    state=self.state,
                    payload=receipt.to_dict(),
                    command=name.value,
                )

            if name is CommandName.RECORDING_SEARCH:
                query = str(payload.get("query", ""))
                cursor = payload.get("cursor")
                batch_size = int(payload.get("batch_size", 10))
                result = self.document_store.search(
                    query,
                    cursor=str(cursor) if cursor is not None else None,
                    batch_size=batch_size,
                )
                return RuntimeResponse(
                    request_id=command.request_id,
                    ok=True,
                    state=self.state,
                    payload=result.to_dict() if hasattr(result, "to_dict") else result,
                    command=name.value,
                )

            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.INVALID_COMMAND,
                error=f"unsupported archive command {name.value}",
                command=name.value,
            )

        except DocumentConflictError as exc:
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.STALE,
                error=str(exc),
                command=name.value,
            )
        except DocumentNotFoundError as exc:
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.UNAVAILABLE,
                error=str(exc),
                command=name.value,
            )
        except DocumentReadOnlyError as exc:
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.INVALID_STATE,
                error=str(exc),
                command=name.value,
            )
        except (DocumentValidationError, DocumentCorruptError) as exc:
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.DOCUMENT_VALIDATION,
                error=str(exc),
                command=name.value,
            )
        except NonUndoableAcknowledgementRequiredError as exc:
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.NONUNDOABLE_ACKNOWLEDGEMENT_REQUIRED,
                error=str(exc),
                command=name.value,
            )
        except DocumentCapacityError as exc:
            # Content-free: a silent capacity refusal hid a broken feature for weeks.
            log.warning("archive command %s refused: capacity", name.value)
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.DOCUMENT_CAPACITY,
                error=str(exc),
                command=name.value,
            )
        except Exception as exc:
            log.exception("archive command %s failed", name.value)
            # Never set self._state to ERROR on archive operation failures.
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                error=str(exc),
                command=name.value,
            )
