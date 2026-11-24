"""Bridge command surface and metadata validation for file imports."""

from __future__ import annotations

from typing import Any

from scarecrow.audio_import_receipt import MAX_AUDIO_BYTES, SAMPLE_FORMAT, SAMPLE_RATE
from scarecrow.native_runtime.audio_import_storage import (
    DURATION_FRAME_LIMIT,
    FORMATS,
    safe_digest,
    safe_uuid,
)
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeResponse,
)


class AudioImportCommandMixin:
    """Expose bounded, path-free import commands to native bridge clients."""

    def dispatch_import_audio_command(self, command: RuntimeCommand) -> RuntimeResponse:
        """Validate and dispatch one generic audio import command."""
        try:
            payload = dict(command.payload)
            if command.name is CommandName.IMPORT_AUDIO_BEGIN:
                result = self.begin_import_audio(**payload)
            else:
                validate = {"intent_id": str, "intent_digest": str}
                if set(payload) != set(validate):
                    raise ValueError("invalid_audio_import_command_fields")
                if any(
                    type(payload[key]) is not value for key, value in validate.items()
                ):
                    raise ValueError("invalid_audio_import_command_types")
                result = {
                    CommandName.IMPORT_AUDIO_STATUS: self.import_audio_status,
                    CommandName.IMPORT_AUDIO_CANCEL: self.cancel_import_audio,
                    CommandName.IMPORT_AUDIO_RESUME: self.resume_import_audio,
                }[command.name](payload["intent_id"], payload["intent_digest"])
            return RuntimeResponse(
                request_id=command.request_id,
                ok=True,
                state=self.state,
                payload=result,
                command=command.name.value,
            )
        except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
            detail = str(exc)
            code = RuntimeErrorCode.INVALID_COMMAND
            if "busy" in detail or "capture" in detail or "stop" in detail:
                code = RuntimeErrorCode.BUSY
                error = "audio_import_busy"
            elif "unavailable" in detail:
                code = RuntimeErrorCode.UNAVAILABLE
                error = "audio_import_unavailable"
            elif (
                detail.startswith("audio_import_") and detail.replace("_", "").isalnum()
            ):
                error = detail[:100]
            else:
                error = "audio_import_request_rejected"
            return RuntimeResponse(
                request_id=command.request_id,
                ok=False,
                state=self.state,
                error_code=code,
                error=error,
                command=command.name.value,
            )

    def _validate_begin_metadata(
        self,
        *,
        stage_id: object,
        source_sha256: object,
        source_bytes: object,
        source_format: object,
        audio_sha256: object,
        audio_bytes: object,
        sample_rate: object,
        channels: object,
        sample_format: object,
        frames: object,
    ) -> dict[str, Any]:
        """Validate the attested Mac manifest without accepting file paths."""
        source_sha256 = safe_digest(source_sha256, "invalid_audio_import_source_digest")
        audio_sha256 = safe_digest(audio_sha256, "invalid_audio_import_audio_digest")
        stage_id = safe_uuid(stage_id)
        if (
            type(source_bytes) is not int
            or not 0 < source_bytes <= 2 * 1024**3
            or type(audio_bytes) is not int
            or not 44 < audio_bytes <= MAX_AUDIO_BYTES
            or type(sample_rate) is not int
            or sample_rate != SAMPLE_RATE
            or type(channels) is not int
            or channels != 1
            or type(sample_format) is not str
            or sample_format != SAMPLE_FORMAT
            or type(frames) is not int
            or not 1 <= frames <= DURATION_FRAME_LIMIT
            or audio_bytes != 44 + frames * 2
            or type(source_format) is not str
            or source_format not in FORMATS
        ):
            raise ValueError("invalid_audio_import_metadata")
        return {
            "source": {
                "sha256": source_sha256,
                "bytes": source_bytes,
                "format": source_format,
                "verification": "mac-attested",
            },
            "audio_sha256": audio_sha256,
            "audio_bytes": audio_bytes,
            "sample_rate": sample_rate,
            "channels": channels,
            "sample_format": sample_format,
            "frames": frames,
        }


__all__ = ["AudioImportCommandMixin"]
