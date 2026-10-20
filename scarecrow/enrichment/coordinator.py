"""Small coordinator hooks for default-off catalog-reference enrichment."""

from scarecrow.enrichment.runtime import EnrichmentRuntime
from scarecrow.runtime_protocol import CommandName, EventName, RuntimeState

from .configuration import CONFIGURATION_ACTIONS, EnrichmentConfiguration
from .settings import EnrichmentSettings


def initialize(
    runtime,
    *,
    enrichment_settings=None,
    enrichment_catalog=None,
    enrichment_executor=None,
):
    """Load bounded local configuration once; Start uses cached immutable inputs."""
    configuration = EnrichmentConfiguration(runtime.document_store.recordings_root)
    if enrichment_settings is None and enrichment_catalog is None:
        state = configuration.read()
        enrichment_settings = EnrichmentSettings(state[0]["mode"])
        enrichment_catalog = state[1]
    runtime.enrichment = EnrichmentRuntime(
        runtime.document_store,
        runtime.build_address_book,
        lambda **payload: runtime._emit(EventName.ENRICHMENT, **payload),
        settings=enrichment_settings,
        catalog=enrichment_catalog,
        executor=enrichment_executor,
    )
    runtime.enrichment.configuration = configuration
    runtime.document_store.enrichment_export_catalog = lambda: (
        runtime.enrichment.catalog
    )


def before_start(runtime):
    """Bind enrichment work to the coordinator's already admitted Start token."""
    lease = runtime.lifecycle.active
    token = lease.token if lease is not None else None
    runtime.enrichment.admit_start(
        token.operation_id if token else "start",
        token.generation if token else runtime.lifecycle.generation,
    )


class EnrichmentMixin:
    """Route the bounded reference command without holding capture admission."""

    def _call_capture(self, action, payload=None):
        if action == "start":
            before_start(self)
            try:
                result = super()._call_capture(action, payload)
            except Exception:
                self.enrichment.cancel()
                raise
            return result
        if action == "discard":
            self.enrichment.cancel()
        return super()._call_capture(action, payload)

    def _transition(self, state, **payload):
        super()._transition(state, **payload)
        if state is RuntimeState.RECORDING and self.enrichment.start_pending:
            self.enrichment.started()

    def _call_capture_with(self, action, *args, **kwargs):
        if action == "request_processing_control" and args and args[0] == "discard":
            self.enrichment.cancel()
        return super()._call_capture_with(action, *args, **kwargs)

    def shutdown(self):
        self.enrichment.close()
        return super().shutdown()

    def archive_command_address(self, command):
        if command.name is CommandName.RECORDING_ENRICHMENT:
            p = command.payload
            if isinstance(p.get("action"), str) and p[
                "action"
            ] in CONFIGURATION_ACTIONS | {"capabilities"}:
                return None
            try:
                return self.enrichment.resolve(p.get("recording_id"), p.get("address"))
            except Exception:
                return None  # handler returns the typed validation/fencing failure
        return super().archive_command_address(command)

    def dispatch_archive_command(self, command):
        if command.name is CommandName.RECORDING_ENRICHMENT:
            from .commands import dispatch

            return dispatch(self, command)
        return super().dispatch_archive_command(command)
