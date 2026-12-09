"""
CaptureExecutor: resource-graph base with operation-local storage and no admission or
lease authority.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping

from scarecrow.capture_resources import ResourceGraph, ResourceSnapshot
from scarecrow.runtime_protocol import RuntimeErrorCode

from .controls import CaptureControlsMixin
from .primitives import (
    _UNSET,
    CaptureResourceView,
    RuntimeCommandError,
    _null_speaker_recall,
)


class CaptureExecutor:
    """Own one committed resource graph behind an owner-issued operation token.

    Concrete adapters retain their existing construction and teardown methods;
    this base provides only resource projection and operation-local storage.
    It deliberately has no admission, generation, or lease authority.
    """

    # Keep the established base contract for adapters and source consumers.
    # All control behavior lives in the dedicated mixin, without another owner.
    _init_capture_controls = CaptureControlsMixin._init_capture_controls
    bind_runtime = CaptureControlsMixin.bind_runtime
    capture_preferences = CaptureControlsMixin.capture_preferences
    capture_inventory = CaptureControlsMixin.capture_inventory
    refresh_capture_inventory = CaptureControlsMixin.refresh_capture_inventory
    update_capture_preferences = CaptureControlsMixin.update_capture_preferences
    capture_controls_snapshot = CaptureControlsMixin.capture_controls_snapshot
    app_routing_available = CaptureControlsMixin.app_routing_available
    close_capture_controls = CaptureControlsMixin.close_capture_controls

    def __init__(
        self,
        *,
        start: Callable[..., object] | None = None,
        pause: Callable[..., object] | None = None,
        resume: Callable[..., object] | None = None,
        stop: Callable[..., object] | None = None,
        discard: Callable[..., object] | None = None,
        append_annotation: Callable[..., object] | None = None,
        set_meeting_type: Callable[..., object] | None = None,
        force_flush: Callable[..., object] | None = None,
        set_muted: Callable[..., object] | None = None,
        set_gain: Callable[..., object] | None = None,
        input_devices: Callable[..., object] | None = None,
        switch_input: Callable[..., object] | None = None,
        operation_dispatcher: Callable[[Callable[[], object]], object] | None = None,
        preferences_store=None,
        app_inventory=None,
        aggregate: object | None = None,
        mic_tap: object | None = None,
    ) -> None:
        self._init_capture_controls(preferences_store, app_inventory)
        self._resource_view = CaptureResourceView(
            aggregate=aggregate,
            mic_tap=mic_tap,
        )
        self._resource_graph = ResourceGraph()
        self._operation_tokens: dict[str, object] = {}
        self._operation_context = threading.local()
        self._terminal_condition = threading.Condition(threading.RLock())
        self._terminal_action: str | None = None
        self._terminal_result: object | None = None
        self._terminal_error: BaseException | None = None
        self._terminal_done = False
        self._terminal_admitted_deadline = None
        if not isinstance(getattr(type(self), "skip_summary", None), property):
            self.skip_summary = False
        if not isinstance(getattr(type(self), "word_count", None), property):
            self.word_count = 0
        # A presentation surface may provide already-owned capture effects
        # through this same executor.  These are direct operation callbacks,
        # not a second owner or lifecycle router.
        self._operation_callbacks = {
            "start": start,
            "pause": pause,
            "resume": resume,
            "stop": stop,
            "discard": discard or stop,
            "append_annotation": append_annotation,
            "set_meeting_type": set_meeting_type,
            "force_flush": force_flush,
            "set_muted": set_muted,
            "set_gain": set_gain,
            "input_devices": input_devices,
            "switch_input": switch_input,
        }
        self._operation_dispatcher = operation_dispatcher

    def reset_terminal_latch_for_new_session(self) -> bool:
        """Forget a completed terminal action before a newly admitted start.

        The coordinator invokes this only from an admitted START operation.
        A direct terminal teardown can still be in progress outside that
        lifecycle, so retain its latch until it has published an outcome.
        """
        with self._terminal_condition:
            if self._terminal_action is not None and not self._terminal_done:
                return False
            self._terminal_action = None
            self._terminal_result = None
            self._terminal_error = None
            self._terminal_done = False
            self._terminal_admitted_deadline = None
            return True

    def _invoke_operation_callback(self, name: str, *args, **kwargs) -> object:
        """Invoke a surface callback on its owner thread when admitted.

        Native executors have no dispatcher and run directly.  The TUI passes
        Textual's synchronous cross-thread bridge; direct test calls remain
        synchronous because no lifecycle token is bound.
        """
        callback = self._operation_callbacks[name]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                f"{name.replace('_', ' ')} is unavailable",
            )

        def invoke() -> object:
            return callback(*args, **kwargs)

        if self.current_operation_token is not None and self._operation_dispatcher:
            return self._operation_dispatcher(invoke)
        return invoke()

    @property
    def resource_view(self) -> CaptureResourceView:
        """Return the immutable live handle projection."""
        return self._resource_view

    def _check_terminal_commit(self) -> None:
        """Reject a failed or expired terminal effect before its next commit."""
        with self._terminal_condition:
            if self._terminal_error is None and (
                not self._terminal_done
                and self._terminal_admitted_deadline is not None
                and time.monotonic() >= self._terminal_admitted_deadline
            ):
                self._terminal_error = TimeoutError(
                    "terminal capture deadline exceeded"
                )
                self._terminal_condition.notify_all()
            error = self._terminal_error
        if error is not None:
            raise error

    def _run_terminal(self, action: str, operation) -> object:
        """Execute once; every caller replays the same result or primary error."""
        with self._terminal_condition:
            if self._terminal_action is not None:
                while not self._terminal_done and self._terminal_error is None:
                    remaining = self._terminal_admitted_deadline - time.monotonic()
                    if remaining <= 0:
                        self._terminal_error = TimeoutError(
                            "terminal capture operation did not complete "
                            "before deadline"
                        )
                        self._terminal_condition.notify_all()
                        break
                    self._terminal_condition.wait(timeout=remaining)
                self._check_terminal_commit()
                return self._terminal_result
            token = self.current_operation_token
            self._terminal_admitted_deadline = (
                float(token.deadline) if token is not None else time.monotonic() + 30.0
            )
            self._terminal_action = action
        try:
            result = operation()
            self._check_terminal_commit()
        except BaseException as exc:
            with self._terminal_condition:
                if self._terminal_error is None:
                    self._terminal_error = exc
                error = self._terminal_error
            retain = getattr(self, "_retain_terminal_failure", None)
            if callable(retain):
                retain(error)
            with self._terminal_condition:
                self._terminal_done = True
                self._terminal_condition.notify_all()
            raise error from None
        with self._terminal_condition:
            self._check_terminal_commit()
            self._terminal_result = result
            self._terminal_done = True
            self._terminal_condition.notify_all()
        return result

    @property
    def resource_snapshot(self) -> ResourceSnapshot:
        """Return the immutable committed graph projection."""
        return self._resource_graph.snapshot

    def snapshot(self) -> ResourceSnapshot:
        """Method form used by lifecycle and diagnostic adapters."""
        return self.resource_snapshot

    def prepare_resources(self, operation_id: str, resources: object) -> None:
        """Hold operation-local resources without publishing them."""
        self._resource_graph.prepare(operation_id, resources)

    def prepared_resources(self, operation_id: str) -> object | None:
        """Return operation-local resources for one operation."""
        return self._resource_graph.prepared(operation_id)

    def commit_resources(
        self,
        *,
        generation: int,
        session_id: str = "",
        segment: int = 0,
        state="live",
        session: object = _UNSET,
        mic: object | None = None,
        system: object | None = None,
        aec: object | None = None,
        aggregate: object | None = None,
        topology: object | None = None,
        mic_tap: object = _UNSET,
        quarantined: tuple[str, ...] = (),
        **_: object,
    ) -> ResourceSnapshot:
        """Publish a committed immutable resource projection."""
        from scarecrow.capture_resources import ResourceState

        resolved_state = (
            state if isinstance(state, ResourceState) else ResourceState(str(state))
        )
        snapshot = ResourceSnapshot(
            generation=generation,
            session_id=session_id,
            segment=segment,
            state=resolved_state,
            mic=mic,
            system=system,
            aec=aec,
            aggregate=aggregate,
            topology=topology,
            quarantined=quarantined,
        )
        resolved_session = self._resource_view.session if session is _UNSET else session
        self._resource_view = CaptureResourceView(
            generation=generation,
            session=resolved_session,
            session_id=session_id,
            segment=segment,
            state=resolved_state,
            mic=mic,
            system=system,
            aec=aec,
            aggregate=aggregate,
            topology=topology,
            mic_tap=(self._resource_view.mic_tap if mic_tap is _UNSET else mic_tap),
        )
        return self._resource_graph.commit(snapshot)

    def update_resources(
        self,
        *,
        generation: int | None = None,
        session: object = _UNSET,
        session_id: str | None = None,
        segment: int | None = None,
        state: object = _UNSET,
        mic: object = _UNSET,
        system: object = _UNSET,
        aec: object = _UNSET,
        aggregate: object = _UNSET,
        topology: object = _UNSET,
        mic_tap: object = _UNSET,
    ) -> CaptureResourceView:
        """Atomically replace selected live handles through the executor."""
        current = self._resource_view
        resolved_session = current.session if session is _UNSET else session
        resolved_id = session_id
        if resolved_id is None:
            resolved_id = current.session_id
            if resolved_session is not None and not resolved_id:
                resolved_id = str(getattr(resolved_session, "session_dir", ""))
        resolved_state = current.state if state is _UNSET else state
        self.commit_resources(
            generation=(current.generation if generation is None else generation),
            session_id=resolved_id,
            segment=current.segment if segment is None else segment,
            state=resolved_state,
            session=resolved_session,
            mic=current.mic if mic is _UNSET else mic,
            system=current.system if system is _UNSET else system,
            aec=current.aec if aec is _UNSET else aec,
            aggregate=current.aggregate if aggregate is _UNSET else aggregate,
            topology=current.topology if topology is _UNSET else topology,
            mic_tap=current.mic_tap if mic_tap is _UNSET else mic_tap,
        )
        return self._resource_view

    def quarantine_resource(
        self,
        name: str,
        *,
        operation_id: str = "",
        generation: int = 0,
        resource: object | None = None,
        reason: str = "",
    ) -> None:
        """Retain an unresolved resource outside the reusable live graph."""
        self._resource_graph.quarantine(
            name,
            operation_id=operation_id,
            generation=generation,
            resource=resource,
            reason=reason,
        )

    def bind_operation(self, token: object) -> str:
        """Record an owner-issued token without minting or changing it."""
        operation_id = str(getattr(token, "operation_id", ""))
        if not operation_id:
            raise ValueError("capture operation token must have an operation_id")
        with self._terminal_condition:
            self._operation_tokens[operation_id] = token
            self._operation_context.token = token
        return operation_id

    @property
    def current_operation_token(self) -> object | None:
        """Return the lifecycle token bound to the current worker thread."""
        return getattr(self._operation_context, "token", None)

    def operation_token(self, operation_id: str) -> object | None:
        """Return a previously bound token for diagnostics."""
        with self._terminal_condition:
            return self._operation_tokens.get(operation_id)

    def release_operation(self, operation_id: str) -> None:
        """Drop only the executor's local token reference."""
        with self._terminal_condition:
            self._operation_tokens.pop(operation_id, None)
            token = getattr(self._operation_context, "token", None)
            if getattr(token, "operation_id", None) == operation_id:
                self._operation_context.token = None

    def _assert_hardware_open_admitted(self, token=None, *, resource=None) -> None:
        """Reject unresolved ownership or stale authority before a new effect.

        Outstanding tokens remain owned until their worker exits, even after
        lifecycle expiry. Quarantine is persistent evidence, never clearance.
        """
        current = self.current_operation_token
        token = current if token is None else token
        runtime = getattr(self, "_runtime", None)
        with self._terminal_condition:
            active = runtime.lifecycle.active if runtime is not None else None
            error = None
            if self._terminal_error is not None:
                error = "terminal capture failure remains unresolved"
            elif self._resource_graph.quarantined():
                error = "unresolved quarantined capture resources"
            elif any(owned is not token for owned in self._operation_tokens.values()):
                error = "another capture worker remains in flight"
            elif token is not None and (
                current is not token
                or self._operation_tokens.get(token.operation_id) is not token
                or active is None
                or active.token is not token
                or active.token.generation != token.generation
                or runtime.lifecycle.generation != token.generation
                or active.expired
                or time.monotonic() >= token.deadline
            ):
                error = "stale capture hardware admission"
            elif token is None and runtime is not None:
                error = "capture hardware requires runtime lifecycle admission"
            for name, field in (("AEC", "_aec_capture"), ("system", "_sys_capture")):
                outcome = getattr(getattr(self, field, None), "_terminal_outcome", None)
                if error is None and outcome is not None and not outcome.ok:
                    error = f"{name} source termination remains unproven"
            if error is not None:
                if resource is not None:
                    self.quarantine_resource(
                        f"late-open:{getattr(token, 'operation_id', 'standalone')}:"
                        f"{id(resource)}",
                        operation_id=getattr(token, "operation_id", ""),
                        generation=getattr(token, "generation", 0),
                        resource=resource,
                        reason=error,
                    )
                code = (
                    RuntimeErrorCode.STALE
                    if "stale" in error
                    else RuntimeErrorCode.CAPTURE_FAILURE
                )
                raise RuntimeCommandError(code, f"hardware open denied: {error}")

    def start(self, payload: Mapping[str, object]) -> object:
        callback = self._operation_callbacks["start"]
        if callback is not None:
            return self._invoke_operation_callback("start", payload)
        raise NotImplementedError

    def pause(self) -> object:
        callback = self._operation_callbacks["pause"]
        if callback is not None:
            return self._invoke_operation_callback("pause")
        raise NotImplementedError

    def resume(self) -> object:
        callback = self._operation_callbacks["resume"]
        if callback is not None:
            return self._invoke_operation_callback("resume")
        raise NotImplementedError

    def stop(self) -> object:
        callback = self._operation_callbacks["stop"]
        if callback is not None:
            return self._run_terminal(
                "stop", lambda: self._invoke_operation_callback("stop")
            )
        raise NotImplementedError

    def discard(self) -> object:
        callback = self._operation_callbacks["discard"]
        if callback is not None:
            return self._run_terminal(
                "discard", lambda: self._invoke_operation_callback("discard")
            )
        raise NotImplementedError

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        callback = self._operation_callbacks["append_annotation"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "annotations are unavailable"
            )
        return self._invoke_operation_callback(
            "append_annotation", kind, text, source=source, annotation_id=annotation_id
        )

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, "annotation updates are unavailable"
        )

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, "annotation deletes are unavailable"
        )

    def annotation_snapshot(self) -> object:
        return {"annotations": [], "session_id": "", "revision": 0}

    def recall_speaker_hint(self) -> object:
        return _null_speaker_recall()

    def force_flush(self) -> object:
        callback = self._operation_callbacks["force_flush"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "force flush is unavailable"
            )
        return self._invoke_operation_callback("force_flush")

    def set_meeting_type(self, meeting_type: str) -> object:
        callback = self._operation_callbacks["set_meeting_type"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "meeting type control is unavailable"
            )
        return self._invoke_operation_callback("set_meeting_type", meeting_type)

    def set_muted(self, source: str, muted: bool) -> object:
        callback = self._operation_callbacks["set_muted"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "mute control is unavailable"
            )
        return self._invoke_operation_callback("set_muted", source, muted)

    def set_gain(self, source: str, preset: str) -> object:
        callback = self._operation_callbacks["set_gain"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "gain control is unavailable"
            )
        return self._invoke_operation_callback("set_gain", source, preset)

    def input_devices(self) -> object:
        callback = self._operation_callbacks["input_devices"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "input device inventory is unavailable"
            )
        return self._invoke_operation_callback("input_devices")

    def switch_input(self, device_id: int) -> object:
        callback = self._operation_callbacks["switch_input"]
        if callback is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "input switching is unavailable"
            )
        return self._invoke_operation_callback("switch_input", device_id)

    def durable_close(self) -> object:
        """Close capture through the concrete writer-owned stop path."""
        return self.stop()

    def shutdown(self) -> object:
        """Compatibility terminal alias used by coordinator shutdown."""
        return self.durable_close()
