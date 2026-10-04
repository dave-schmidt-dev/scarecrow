"""Immutable source-span evidence for the synthetic capture-control fixture."""

from scarecrow.system_routing_boundary import SourceSpan


class CallbackProvenance:
    """Immutable spans from the explicit synthetic callback fixture only."""

    position = 0

    def __init__(self, revision_getter):
        self._revision_getter = revision_getter

    def fresh_span(self, epoch):
        return SourceSpan(
            "callback-fixture",
            1,
            self.position,
            0,
            48000,
            1,
            self._revision_getter(),
            epoch,
        )

    def callback_span(self, count, epoch):
        span = SourceSpan(
            "callback-fixture",
            1,
            self.position,
            count,
            48000,
            1,
            self._revision_getter(),
            epoch,
        )
        self.position += count
        return span
