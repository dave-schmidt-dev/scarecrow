"""Runtime owner for saved-speaker reads and assignments."""

from __future__ import annotations

import json

from scarecrow.recording_document import (
    DEFAULT_PAGE_BYTES,
    DocumentCapacityError,
    DocumentValidationError,
    validate_fields,
)
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeResponse


class RecordingSpeakerCorrectionsMixin:
    """Dispatch persistent speaker-assignment commands for the archive runtime."""

    def _save_recording_speaker_correction(
        self,
        session_id,
        payload,
        edits,
        mutation_id,
        expected_revision,
        expected_source_sha256,
    ):
        """Persist participant metadata or saved transcript speaker splits."""
        if "participant_metadata" in payload:
            if edits or "speaker_split" in payload:
                raise DocumentValidationError(
                    "participant metadata is a separate transaction"
                )
            return self.document_store.update_participants(
                session_id,
                payload["participant_metadata"],
                mutation_id=mutation_id,
                expected_revision=expected_revision,
                expected_source_sha256=expected_source_sha256,
            )
        if "speaker_split" not in payload:
            return None
        if edits:
            raise DocumentValidationError("speaker split is a separate transaction")
        split = payload["speaker_split"]
        validate_fields(split, {"items": list})
        receipt = self.document_store.save_speaker_splits(
            session_id,
            items=split["items"],
            expected_revision=expected_revision,
            expected_source_sha256=expected_source_sha256,
            mutation_id=mutation_id,
        )
        self.speaker_summary_refresh.request(session_id, receipt.revision)
        return receipt

    def _dispatch_recording_speaker_correction(
        self, command: RuntimeCommand
    ) -> RuntimeResponse | None:
        """Handle saved-speaker read and assign commands, if applicable."""
        name = command.name
        if name not in {
            CommandName.RECORDING_VOICE_READ,
            CommandName.RECORDING_VOICE_ASSIGN,
            CommandName.RECORDING_VOICE_PREVIEW,
            CommandName.RECORDING_VOICE_BULK_ASSIGN,
        }:
            return None

        payload = command.payload
        recording_id = payload.get(
            "recording_id",
            payload.get("session_id", payload.get("address", "")),
        )
        if name is CommandName.RECORDING_VOICE_READ:
            result = self.document_store.recording_voice_read(recording_id)
        elif name is CommandName.RECORDING_VOICE_PREVIEW:
            kwargs = {}
            if "expected_revision" in payload:
                kwargs["expected_revision"] = payload["expected_revision"]
            if "expected_source_sha256" in payload:
                kwargs["expected_source_sha256"] = payload["expected_source_sha256"]
            if "expected_projection_digest" in payload:
                kwargs["expected_projection_digest"] = payload[
                    "expected_projection_digest"
                ]
            if "speaker" in payload:
                kwargs["speaker"] = payload["speaker"]
            if "cursor" in payload or "page_cursor" in payload:
                kwargs["page_cursor"] = payload.get(
                    "cursor", payload.get("page_cursor", 0)
                )
            if "page_size" in payload:
                kwargs["page_size"] = payload["page_size"]
            result = self.document_store.recording_voice_preview(recording_id, **kwargs)
        elif name is CommandName.RECORDING_VOICE_BULK_ASSIGN:
            required = (
                "name",
                "entry_ids",
                "expected_revision",
                "expected_source_sha256",
                "expected_projection_digest",
                "mutation_id",
            )
            if any(key not in payload for key in required):
                raise DocumentValidationError(
                    "missing bulk voice assignment guards or entries"
                )
            kwargs = {key: payload[key] for key in required}
            result = self.document_store.recording_voice_bulk_assign(
                recording_id, **kwargs
            )
            self.speaker_summary_refresh.request(recording_id, result.revision)
            result = result.to_dict()
        else:
            required = (
                "run_id",
                "segment_id",
                "source",
                "cluster_label",
                "name",
                "expected_revision",
                "expected_source_sha256",
                "mutation_id",
            )
            if any(key not in payload for key in required):
                raise DocumentValidationError(
                    "missing voice assignment guards or scope"
                )
            kwargs = {key: payload[key] for key in required}
            for key in (
                "remember",
                "entry_id",
                "confirm_whole_entry",
                "library_person_id",
            ):
                if key in payload:
                    kwargs[key] = payload[key]
            result = self.document_store.recording_voice_assign(recording_id, **kwargs)
            self.speaker_summary_refresh.request(recording_id, result.revision)
            result = result.to_dict()

        if len(json.dumps(result).encode()) > DEFAULT_PAGE_BYTES:
            raise DocumentCapacityError("canonical payload exceeds frame budget")
        return RuntimeResponse(
            request_id=command.request_id,
            ok=True,
            state=self.state,
            payload=result,
            command=name.value,
        )
