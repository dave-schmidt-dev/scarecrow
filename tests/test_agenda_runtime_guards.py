"""Guards on the agenda event frame and on emits that race Stop."""

from scarecrow import session_layout as layout
from scarecrow.agenda import AgendaStore, CoverageStore
from scarecrow.native_runtime.agenda_runtime import (
    MAX_ENTRY_ID_CHARS,
    MAX_REASONS,
    AgendaRuntime,
    agenda_event,
)

_DOC = {"items": [{"id": "a", "text": "Budget", "priority": True}]}


class _Coordinator:
    """Records emitted events like the runtime's bounded event lane."""

    def __init__(self):
        self.events = []

    def _emit(self, name, **payload):
        self.events.append((name, payload))


def test_event_caps_reasons_and_drops_oversized_entry_ids():
    coverage = {
        "horizon_elapsed": 10.0,
        "citations": {
            "a": [
                {
                    "entry_id": "x" * (MAX_ENTRY_ID_CHARS + 1),
                    "elapsed": 1,
                    "seconds": 5,
                },
                {"entry_id": "line_1", "elapsed": 2, "seconds": 5},
            ]
        },
        "reasons_fired": [f"r{index}" for index in range(40)] + ["y" * 65],
    }
    frame = agenda_event("s", _DOC, coverage, None, 12.0)
    assert len(frame["wrap_up"]["reasons_fired"]) == MAX_REASONS
    assert frame["items"][0]["cited_count"] == 1
    assert frame["items"][0]["evidence"] == [{"entry_id": "line_1", "elapsed": 2.0}]


def test_emit_publishes_nothing_when_the_file_vanishes_mid_build(tmp_path):
    AgendaStore(tmp_path).replace(_DOC, 0)
    coordinator = _Coordinator()
    runtime = AgendaRuntime(tmp_path, coordinator=coordinator, session_id="s")
    real_load = runtime.coverage_store.load

    def load_then_move():
        state = real_load()
        layout.AGENDA.at(tmp_path).unlink()  # Stop moved the session directory
        return state

    runtime.coverage_store.load = load_then_move
    assert runtime.emit(now=1.0) is None
    assert coordinator.events == []


def test_emit_publishes_once_while_the_file_exists(tmp_path):
    AgendaStore(tmp_path).replace(_DOC, 0)
    coordinator = _Coordinator()
    runtime = AgendaRuntime(tmp_path, coordinator=coordinator, session_id="s")
    frame = runtime.emit(now=1.0)
    assert frame["revision"] == 1
    assert len(coordinator.events) == 1
    assert CoverageStore(tmp_path).load()["reasons_fired"] == []
