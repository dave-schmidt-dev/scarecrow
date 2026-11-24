"""Typed failures shared by the staged audio import worker."""


class AudioImportTranscriptionError(RuntimeError):
    """The staged audio or its transcription checkpoint failed validation."""


class AudioImportCancelledError(AudioImportTranscriptionError):
    """The caller cancelled the import while this worker was active."""


class AudioImportCheckpointError(AudioImportTranscriptionError):
    """The stage contains a mismatched or corrupt transcription checkpoint."""
