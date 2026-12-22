"""Runtime command names and bridge command groups."""

from __future__ import annotations

from enum import StrEnum


class CommandName(StrEnum):
    """Commands understood by the owner."""

    START = "start"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    STOP_WITHOUT_SUMMARY = "stop_without_summary"
    SKIP_PROCESSING = "skip_processing"
    DISCARD_PROCESSING = "discard_processing"
    DISCARD = "discard"
    STATUS = "status"
    SHUTDOWN = "shutdown"
    NAME = "name"
    NOTE = "note"
    CONTEXT = "context"
    TASK = "task"
    MEETING_TYPE = "meeting_type"
    SPEAKER = "speaker"
    ANNOTATION_UPDATE = "annotation_update"
    ANNOTATION_DELETE = "annotation_delete"
    ANNOTATIONS = "annotations"
    SPEAKER_RECALL = "speaker_recall"
    FLUSH = "flush"
    MUTE = "mute"
    GAIN = "gain"
    COMPONENT_LIST = "component_list"
    COMPONENT_STATUS = "component_status"
    COMPONENT_SETTINGS = "component_settings"
    COMPONENT_SELECT = "component_select"
    COMPONENT_INSPECT = "component_inspect"
    COMPONENT_CLEAR = "component_clear"
    CAPTURE_SNAPSHOT = "capture_snapshot"
    CAPTURE_PREFERENCES = "capture_preferences"
    CAPTURE_PREFERENCES_UPDATE = "capture_preferences_update"
    CAPTURE_INVENTORY = "capture_inventory"
    INPUT_DEVICES = "input_devices"
    SWITCH_INPUT = "switch_input"
    DECISION = "decision"
    RECORDING_DOCUMENT = "recording_document"
    RECORDING_READ = "recording_read"
    RECORDING_EDIT = "recording_edit"
    RECORDING_UNDO = "recording_undo"
    RECORDING_SEARCH = "recording_search"
    RECORDING_VOICE_READ = "recording_voice_read"
    RECORDING_VOICE_ASSIGN = "recording_voice_assign"
    RECORDING_VOICE_PREVIEW = "recording_voice_preview"
    RECORDING_VOICE_BULK_ASSIGN = "recording_voice_bulk_assign"
    RECORDING_SNAPSHOT = "recording_snapshot"
    PHONE_RESULT_SNAPSHOT = "phone_result_snapshot"
    RECORDING_EXPORT = "recording_export"
    RECORDING_TRASH_PREPARE = "recording_trash_prepare"
    RECORDING_TRASH_STATUS = "recording_trash_status"
    RECORDING_TRASH_MOVE = "recording_trash_move"
    RECORDING_TRASH_RESULT = "recording_trash_result"
    RECORDING_TRASH_RECONCILE = "recording_trash_reconcile"
    RECORDING_REPORT_TEMPLATES = "recording_report_templates"
    RECORDING_REPORT_SUBMIT = "recording_report_submit"
    RECORDING_REPORT_STATUS = "recording_report_status"
    RECORDING_REPORT_CANCEL = "recording_report_cancel"
    RECORDING_SUMMARY_SELECT = "recording_summary_select"
    RECORDING_SUMMARY_ADMIT = "recording_summary_admit"
    RECORDING_SUMMARY_REGENERATE = "recording_summary_regenerate"
    RECORDING_SUMMARY_LIST = "recording_summary_list"
    RECORDING_SUMMARY_READ = "recording_summary_read"
    RECORDING_ENRICHMENT = "recording_enrichment"
    RECORDING_AGENDA = "recording_agenda"
    PRIOR_CONTEXT = "prior_context"
    ARCHIVE_JOB_ADMIT = "archive_job_admit"
    ARCHIVE_JOB_START = "archive_job_start"
    ARCHIVE_JOB_STATUS = "archive_job_status"
    ARCHIVE_JOB_CANCEL = "archive_job_cancel"
    IMPORT_AUDIO_BEGIN = "import_audio_begin"
    IMPORT_AUDIO_STATUS = "import_audio_status"
    IMPORT_AUDIO_CANCEL = "import_audio_cancel"
    IMPORT_AUDIO_RESUME = "import_audio_resume"
    PHONE_IMPORT_ADMIT = "phone_import_admit"
    PHONE_IMPORT_STATUS = "phone_import_status"
    PHONE_IMPORT_HOLD = "phone_import_hold"
    PHONE_IMPORT_RESUME = "phone_import_resume"
    PHONE_IMPORT_RECONCILE = "phone_import_reconcile"
    VOICE_CLIP_OPEN = "voice_clip_open"
    VOICE_CLIP_PAGE = "voice_clip_page"
    VOICE_CLIP_CANCEL = "voice_clip_cancel"
    VOICE_INFERENCE_SUBMIT = "voice_inference_submit"
    VOICE_INFERENCE_STATUS = "voice_inference_status"
    VOICE_INFERENCE_CANCEL = "voice_inference_cancel"
    VOICE_INFERENCE_STOP = "voice_inference_stop"
    RECORDING_VOICE_REFERENCE = "recording_voice_reference"
    HEARTBEAT = "heartbeat"
    RECOVER = "recover"
    LIVE_SPEAKER_OP = "live_speaker_op"
    LIVE_SUMMARY_SNAPSHOT = "live_summary_snapshot"
    AGENDA_SET = "agenda_set"
    AGENDA_SNAPSHOT = "agenda_snapshot"
    RECORDING_ATTACHMENTS = "recording_attachments"


VOICE_CLIP_COMMANDS = frozenset(
    {
        CommandName.VOICE_CLIP_OPEN,
        CommandName.VOICE_CLIP_PAGE,
        CommandName.VOICE_CLIP_CANCEL,
    }
)

VOICE_INFERENCE_COMMANDS = frozenset(
    {
        CommandName.VOICE_INFERENCE_SUBMIT,
        CommandName.VOICE_INFERENCE_STATUS,
        CommandName.VOICE_INFERENCE_CANCEL,
        CommandName.VOICE_INFERENCE_STOP,
        CommandName.RECORDING_VOICE_REFERENCE,
    }
)

ARCHIVE_COMMANDS = frozenset(
    {
        CommandName.ARCHIVE_JOB_ADMIT,
        CommandName.ARCHIVE_JOB_START,
        CommandName.ARCHIVE_JOB_STATUS,
        CommandName.ARCHIVE_JOB_CANCEL,
        CommandName.IMPORT_AUDIO_BEGIN,
        CommandName.IMPORT_AUDIO_STATUS,
        CommandName.IMPORT_AUDIO_CANCEL,
        CommandName.IMPORT_AUDIO_RESUME,
        CommandName.PHONE_IMPORT_ADMIT,
        CommandName.PHONE_IMPORT_STATUS,
        CommandName.PHONE_IMPORT_HOLD,
        CommandName.PHONE_IMPORT_RESUME,
        CommandName.PHONE_IMPORT_RECONCILE,
        CommandName.RECORDING_DOCUMENT,
        CommandName.RECORDING_READ,
        CommandName.RECORDING_EDIT,
        CommandName.RECORDING_UNDO,
        CommandName.RECORDING_SEARCH,
        CommandName.RECORDING_VOICE_READ,
        CommandName.RECORDING_VOICE_ASSIGN,
        CommandName.RECORDING_VOICE_PREVIEW,
        CommandName.RECORDING_VOICE_BULK_ASSIGN,
        CommandName.RECORDING_SNAPSHOT,
        CommandName.PHONE_RESULT_SNAPSHOT,
        CommandName.RECORDING_EXPORT,
        CommandName.RECORDING_TRASH_PREPARE,
        CommandName.RECORDING_TRASH_STATUS,
        CommandName.RECORDING_TRASH_MOVE,
        CommandName.RECORDING_TRASH_RESULT,
        CommandName.RECORDING_TRASH_RECONCILE,
        CommandName.RECORDING_REPORT_TEMPLATES,
        CommandName.RECORDING_REPORT_SUBMIT,
        CommandName.RECORDING_REPORT_STATUS,
        CommandName.RECORDING_REPORT_CANCEL,
        CommandName.RECORDING_SUMMARY_SELECT,
        CommandName.RECORDING_SUMMARY_ADMIT,
        CommandName.RECORDING_SUMMARY_REGENERATE,
        CommandName.RECORDING_SUMMARY_LIST,
        CommandName.RECORDING_SUMMARY_READ,
        CommandName.PRIOR_CONTEXT,
        CommandName.RECORDING_AGENDA,
        CommandName.RECORDING_ENRICHMENT,
        CommandName.RECORDING_ATTACHMENTS,
    }
)
