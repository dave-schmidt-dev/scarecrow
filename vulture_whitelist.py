"""Whitelist dynamic entry points and test-only compatibility shims for vulture."""

from scarecrow.app import InfoBar, ScarecrowApp
from scarecrow.audio_tap import TapHandle, create_system_tap, destroy_system_tap
from scarecrow.diarizer import (
    SpeakersInfo,
    diarize_session,
    extract_speaker_samples,
    format_speakers_confirmation,
    label_events,
    parse_speakers_note,
    save_speaker_overrides,
)
from scarecrow.recorder import AudioRecorder
from scarecrow.speaker_review import prompt_for_speaker_review
from scarecrow.sys_audio import SystemAudioCapture, find_system_audio_device

_ = (
    InfoBar.render,
    ScarecrowApp.TITLE,
    ScarecrowApp.CSS_PATH,
    ScarecrowApp.ENABLE_COMMAND_PALETTE,
    ScarecrowApp.BINDINGS,
    ScarecrowApp.compose,
    ScarecrowApp.on_mount,
    ScarecrowApp.watch_state,
    ScarecrowApp.action_pause,
    ScarecrowApp.action_quit,
    ScarecrowApp.on_input_submitted,
    ScarecrowApp._NOTE_PREFIXES,
    ScarecrowApp.on_unmount,
    ScarecrowApp.on_resize,
    ScarecrowApp.action_clear_overlay,
    AudioRecorder.is_recording,
    AudioRecorder.is_paused,
    AudioRecorder.peak_level,
    SystemAudioCapture,
    find_system_audio_device,
    TapHandle,
    create_system_tap,
    destroy_system_tap,
    SpeakersInfo,
    diarize_session,
    extract_speaker_samples,
    format_speakers_confirmation,
    label_events,
    parse_speakers_note,
    prompt_for_speaker_review,
    save_speaker_overrides,
)
