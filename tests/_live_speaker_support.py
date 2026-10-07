"""Shared synthetic fixtures for live shadow speaker tests (no model, no network)."""

from types import SimpleNamespace

from scarecrow.native_runtime.live_publication import LivePublisher
from scarecrow.recording_document_live import LiveRecording
from scarecrow.voice_inference_supervisor import VoiceInferenceSupervisor
from tests._voice_inference_support import make_pcm, make_pin
from tests.test_recording_document_live import clock, fill

RID = "synthetic"


def fake_turn(i=0, source="mic", available=True):
    """Batch-turn stand-in exposing only what ``clock_of`` reads."""
    spans = []
    if available:
        value = clock(i)
        spans.append(
            SimpleNamespace(availability="available", to_dict=lambda v=value: v)
        )
    return SimpleNamespace(
        source=source, text=f"turn {i}", span_map=SimpleNamespace(spans=spans)
    )


class Rig:
    """One live recording, publisher and shared supervisor, all synthetic."""

    def __init__(self, turns=3, **pin_params):
        self.events: list[dict] = []
        self.live = fill(turns)
        self.publisher = LivePublisher(lambda **p: self.events.append(p))
        self.publisher.attach(self.live, "addr")
        self.sup = VoiceInferenceSupervisor(
            make_pin(**pin_params), job_deadline_s=10, load_deadline_s=20, max_queue=8
        )

    def pcm(self, _turn=None):
        return make_pcm()

    def close(self):
        self.sup.stop()

    def effective_fields(self):
        """(speaker, is_deleted, text) per entry: what a shadow must never change."""
        return [
            (e.get("speaker"), e["is_deleted"], e["text"])
            for e in self.live.project()["entries"]
        ]


__all__ = ["RID", "LiveRecording", "Rig", "fake_turn", "make_pcm"]
