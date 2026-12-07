"""Capture-owned callbacks for the single live summary/format scheduler."""

from scarecrow.runtime_protocol import EventName

from .primitives import log


class LiveSummaryCaptureMixin:
    def _begin_live_summary(self) -> None:
        """Start the running summary for the session being opened."""
        scheduler = self.live_summary_scheduler
        session = self._session
        if scheduler is None or session is None:
            return
        try:
            scheduler.begin(
                session.session_dir, lambda payload: self._emit_live_summary(payload)
            )
        except Exception:
            log.warning("Live summary did not start", exc_info=True)

    def _emit_live_summary(self, payload: dict) -> None:
        """Publish one scheduler payload on the runtime's bounded event lane."""
        runtime = self._runtime
        emit = getattr(runtime, "_emit", None)
        if not callable(emit):
            return
        try:
            emit(EventName.LIVE_SUMMARY, **payload)
        except Exception:
            log.debug("Live summary emit skipped", exc_info=True)

    def _end_live_summary(self) -> None:
        """Stop the running summary; never raises into capture teardown."""
        scheduler = self.live_summary_scheduler
        if scheduler is None:
            return
        try:
            scheduler.end()
        except Exception:
            log.warning("Live summary teardown failed", exc_info=True)

    def _end_agenda(self) -> None:
        """Stop the per-recording agenda runtime; never raises into teardown."""
        agenda = getattr(self, "agenda_runtime", None)
        self.agenda_runtime = None
        if agenda is None:
            return
        try:
            agenda.stop()
        except Exception:
            log.warning("Agenda teardown failed", exc_info=True)

    def _emit_transcript_format(self, payload: dict) -> None:
        """Separate bounded display event; no cumulative transcript in activity."""
        emit = getattr(self._runtime, "_emit", None)
        if callable(emit):
            emit(EventName.TRANSCRIPT_FORMAT, **payload)
