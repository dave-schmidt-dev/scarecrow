"""Observation transport on the coordinator, independent of capture admission."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.components import ComponentInventory, ReadinessService
from scarecrow.components.assets import inspect_asset, verify_with_owner
from scarecrow.components.settings_store import Selection
from scarecrow.runtime_protocol import (
    COMPONENT_COMMANDS,
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeResponse,
    RuntimeState,
    _request_id,
)
from scarecrow.transcription_models import (
    DEFAULT_TRANSCRIPTION_MODEL_KEY,
    TranscriptionModelSnapshot,
    resolve_transcription_model,
)

from .components_connections import connection_request_fields, service_connection_work
from .components_templates import summary_template_work, template_request_fields
from .components_transcription import (
    default_daemon_capabilities,
    transcription_model_work,
    transcription_request_fields,
)

log = logging.getLogger(__name__)


class RuntimeComponentsMixin:
    """Use the injected Task 11.1 service without discovering or loading models."""

    def _init_components(
        self, service: ReadinessService | None, settings=None, owner=None
    ) -> None:
        self.readiness_service = service
        self.component_settings_store = settings
        self.component_processing_owner = owner
        self._component_selection = Selection()
        self._capture_component_selection = None
        self._capture_component_session_id = None
        self._transcription_model_key = DEFAULT_TRANSCRIPTION_MODEL_KEY
        if settings is not None:
            try:
                self._transcription_model_key = settings.transcription_model_snapshot(
                    lock=False
                )[1]
            except (OSError, ValueError):
                log.warning("Saved transcription model unreadable; using default")
        self._capture_transcription_selection: TranscriptionModelSnapshot | None = None
        self._capture_transcription_session_id: str | None = None
        self._transcription_capabilities_probe = default_daemon_capabilities
        self._component_settings_busy = False
        self._components_lock = threading.RLock()
        # Guards only the cached key. Start reads it, so it must never wait on
        # ``_components_lock``, which a settings save holds across its rename.
        self._transcription_key_lock = threading.Lock()
        self._components_generation = 0
        self._components_pending = 0
        self._components_closed = False
        self._components_loop = None
        self._components_thread = None
        self._components_requests: set[str] = set()

    def component_selection_snapshot(self) -> Selection:
        """Read the cached immutable reference with no file I/O at admission.

        The reference is replaced whole, so reading it takes no lock: Start must
        not wait behind a save that holds ``_components_lock`` across its rename.
        """
        return self._component_selection

    def freeze_capture_component_selection(self, selection, session=None) -> None:
        """Bind one selection to the session opened by START."""
        session_dir = getattr(session, "session_dir", None)
        session_id = (
            str(Path(session_dir).resolve()) if session_dir is not None else None
        )
        with self._lock:
            self._capture_component_selection = selection
            self._capture_component_session_id = session_id

    def bind_started_capture_selection(self, selection) -> None:
        """Bind the START-frozen selection to the capture owner's new session."""
        capture_session = getattr(self.capture, "session", None)
        if capture_session is None:
            capture_session = getattr(self.capture, "_session", None)
        self.freeze_capture_component_selection(selection, capture_session)

    def capture_component_selection_for(self, session):
        """Return the START snapshot only to its recording worker."""
        session_dir = getattr(session, "session_dir", None)
        if session_dir is None:
            return None
        session_id = str(Path(session_dir).resolve())
        with self._lock:
            selection = self._capture_component_selection
            captured_id = self._capture_component_session_id
        if selection is not None and captured_id != session_id:
            return None
        return selection

    def component_template_snapshot(self) -> str | None:
        """Return the saved summary template, or ``None`` for the built-in default."""
        store = self.component_settings_store
        return None if store is None else store.template_snapshot()[1]

    def _set_cached_transcription_model_key(self, key: str) -> None:
        with self._transcription_key_lock:
            self._transcription_model_key = key

    def transcription_model_snapshot(self, cfg=None) -> TranscriptionModelSnapshot:
        """Return the saved selection as an immutable snapshot, read fresh.

        Start and import admission read the preference file itself, so a
        selection saved by another runtime or process applies to the very next
        recording. The read takes no settings lock and never creates the state
        directory (the file is replaced atomically, so a plain read is safe and
        cannot wait behind a slow settings store). Only if the read fails does
        the last good value apply, and that is logged.
        """
        store = self.component_settings_store
        key = None
        if store is not None:
            try:
                key = store.transcription_model_snapshot(lock=False)[1]
            except (OSError, ValueError):
                log.warning(
                    "Saved transcription model unreadable; using the last good value"
                )
            else:
                self._set_cached_transcription_model_key(key)
        if key is None:
            with self._transcription_key_lock:
                key = self._transcription_model_key
        return resolve_transcription_model(key, cfg)

    def freeze_capture_transcription_selection(
        self,
        selection: TranscriptionModelSnapshot | None,
        session=None,
    ) -> None:
        """Bind one transcription model snapshot to the session opened by START."""
        session_dir = getattr(session, "session_dir", None)
        session_id = (
            str(Path(session_dir).resolve()) if session_dir is not None else None
        )
        with self._lock:
            self._capture_transcription_selection = selection
            self._capture_transcription_session_id = session_id

    def bind_started_capture_transcription_selection(
        self,
        selection: TranscriptionModelSnapshot | None,
    ) -> None:
        """Bind the START-frozen transcription snapshot to the new capture session."""
        capture_session = getattr(self.capture, "session", None)
        if capture_session is None:
            capture_session = getattr(self.capture, "_session", None)
        self.freeze_capture_transcription_selection(selection, capture_session)

    def pending_capture_transcription_selection(
        self,
    ) -> TranscriptionModelSnapshot | None:
        """Return the START-frozen transcription snapshot while session startup runs."""
        with self._lock:
            return self._capture_transcription_selection

    def active_transcription_snapshot(self) -> TranscriptionModelSnapshot | None:
        """Return the snapshot of the recording in progress, else ``None``.

        Reads two attributes without a lock, so the settings worker never waits
        on anything Record needs.
        """
        if self.state not in {
            RuntimeState.RECORDING,
            RuntimeState.PAUSED,
            RuntimeState.PROCESSING,
        }:
            return None
        selection = self._capture_transcription_selection
        if selection is None:
            return None
        # The snapshot belongs to the live capture session that Start froze it
        # for. Post-processing of an import (a different session) has none.
        session = getattr(self.capture, "session", None) or getattr(
            self.capture, "_session", None
        )
        session_dir = getattr(session, "session_dir", None)
        current = str(Path(session_dir).resolve()) if session_dir is not None else None
        return selection if current == self._capture_transcription_session_id else None

    def probe_transcription_capabilities(self, *, timeout: float = 10.0):
        """Query speech daemon capabilities via the configured probe."""
        return self._transcription_capabilities_probe(timeout=timeout)

    def _component_settings_work(self, command, token, job) -> dict[str, object] | None:
        """Run named-asset inspection on command I/O work, never the loop/capture."""
        store = self.component_settings_store
        if store is None:
            raise ValueError("Component settings root is not injected")

        def check_authority():
            if job["invalidated"] is not None:
                raise RuntimeCommandError(job["invalidated"], "fenced")
            if self._components_closed:
                raise RuntimeCommandError(RuntimeErrorCode.SHUTTING_DOWN, "closed")
            if token.generation != self._components_generation:
                raise RuntimeCommandError(RuntimeErrorCode.STALE, "superseded")
            if time.monotonic() >= token.deadline:
                raise RuntimeCommandError(RuntimeErrorCode.TIMEOUT, "expired")

        def progress(message):
            self.emit_status(message)
            with self._components_lock:
                check_authority()

        @contextmanager
        def publication(selection):
            # The store holds its flock and has already staged/fsynced bytes.
            # Generation changes, shutdown and timeout share this commit fence.
            with self._components_lock:
                check_authority()
                yield
                job["published"] = selection
                self._component_selection = selection

        @contextmanager
        def transcription_publication(committed):
            # Same commit fence as the summary selection: generation, shutdown
            # and timeout are checked while the rename happens, so a request the
            # bridge already answered (or fenced) can never change what the next
            # recording uses.
            with self._components_lock:
                check_authority()
                yield
                job["transcription_committed"] = committed
                self._set_cached_transcription_model_key(committed[0])

        if (
            command.name is CommandName.COMPONENT_SETTINGS
            and "template_action" in command.payload
        ):
            return summary_template_work(self, command, store)
        if command.name is CommandName.COMPONENT_SETTINGS and (
            "connection_action" in command.payload
        ):
            return service_connection_work(self, command, store, token)
        if command.name is CommandName.COMPONENT_SETTINGS and (
            "transcription_action" in command.payload
        ):
            return transcription_model_work(
                self,
                command,
                store,
                token,
                publication=transcription_publication,
                job=job,
            )
        if command.name is CommandName.COMPONENT_INSPECT:
            asset = inspect_asset(command.payload["path"], progress=progress)
            progress("Component asset inspected")
            return {"asset": asdict(asset), "load_verified": False}
        progress("Reading component selection")
        if command.name is CommandName.COMPONENT_CLEAR:
            try:
                current = store.clear(
                    expected_revision=command.payload["expected_revision"],
                    publication=publication,
                )
            except ValueError as exc:
                if str(exc) == "Stale settings revision":
                    raise RuntimeCommandError(RuntimeErrorCode.STALE, str(exc)) from exc
                raise
        else:
            current = store.snapshot(publication=publication)
        if command.name is CommandName.COMPONENT_SELECT:
            if current.revision != command.payload["expected_revision"]:
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "settings revision changed"
                )
            asset = inspect_asset(command.payload["path"], progress=progress)
            if command.payload.get("expected_sha256", asset.sha256) != asset.sha256:
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "asset identity changed"
                )
            receipt = None
            if command.payload.get("verify", False):
                if self.component_processing_owner is None:
                    raise ValueError("Processing owner is not injected")
                receipt = verify_with_owner(
                    asset, self.component_processing_owner, progress
                )
            progress("Saving component selection")
            current = store.save(
                asset,
                expected_revision=current.revision,
                receipt=receipt,
                publication=publication,
            )
        with self._components_lock:
            if job["published"] is None:
                check_authority()
                self._component_selection = current
                job["published"] = current

    def _component_rows(self) -> list[dict[str, object]]:
        rows = (
            self.readiness_service.rows
            if self.readiness_service is not None
            else ComponentInventory().rows({}, now=time.time(), max_age=30)
        )
        result = [asdict(row) for row in rows]
        # Never emit unbounded or non-finite injected metadata.
        if len(json.dumps(result, allow_nan=False).encode()) > 64 * 1024:
            raise ValueError("component evidence exceeds transport capacity")
        return result

    def _dispatch_components(self, command: RuntimeCommand) -> dict[str, object]:
        """Project the original four-role values, never a replacement inventory."""
        if command.name in {
            CommandName.COMPONENT_SETTINGS,
            CommandName.COMPONENT_SELECT,
            CommandName.COMPONENT_CLEAR,
        }:
            selection = self.component_selection_snapshot()
            return {
                "request_id": command.request_id,
                "generation": self._components_generation,
                "selection": asdict(selection),
                "load_verified": selection.load_verified,
                "applies_to": "next_summary_admission",
            }
        return {
            "request_id": command.request_id,
            "generation": self._components_generation,
            "rows": self._component_rows(),
        }

    def dispatch_component_operation(
        self,
        command: RuntimeCommand,
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        on_complete: Callable[[OperationOutcome], object] | None = None,
    ) -> OperationHandle:
        """Return a bounded handle without entering the capture lifecycle lane.

        Generations strictly increase for status requests. List reads do not probe.
        One loop owns the same injected service and at most four pending requests;
        the service itself limits outstanding probes to one per role.
        """
        now = time.monotonic()
        future: Future[OperationOutcome] = Future()
        generation = 0
        seconds = 1.0
        job = {
            "published": None,
            "invalidated": None,
            "transcription_committed": None,
            "transcription_render": None,
        }

        def finish(response: RuntimeResponse) -> None:
            outcome = OperationOutcome(
                operation_id=token.operation_id,
                generation=token.generation,
                kind=OperationKind.COMMAND,
                state=OperationState.COMPLETED
                if response.ok
                else OperationState.FAILED,
                ok=response.ok,
                result=response,
                error=response.error,
                error_code=response.error_code.value if response.error_code else None,
                admitted_at=now,
                completed_at=time.monotonic(),
            )
            future.set_result(outcome)
            if on_complete is not None:
                with suppress(Exception):
                    on_complete(outcome)

        def response(code=None, operation_payload=None) -> RuntimeResponse:
            return RuntimeResponse(
                command.request_id,
                code is None,
                self.state,
                payload=(
                    {
                        "request_id": command.request_id,
                        "generation": generation,
                        **operation_payload,
                    }
                    if operation_payload is not None
                    else self._dispatch_components(command)
                )
                if code is None
                else {"request_id": command.request_id, "generation": generation},
                error_code=code,
                error=f"component request {code.value}" if code else None,
                command=command.name.value,
            )

        code = None
        try:
            if command.name not in COMPONENT_COMMANDS or command.version != 1:
                raise ValueError("invalid component command")
            if _request_id(command.request_id) != command.request_id:
                raise ValueError("invalid request ID")
            payload = command.payload
            allowed = {"generation", "deadline"}
            if command.name in {
                CommandName.COMPONENT_SELECT,
                CommandName.COMPONENT_INSPECT,
            }:
                allowed |= {"path", "expected_revision", "expected_sha256", "verify"}
                if command.name is CommandName.COMPONENT_INSPECT:
                    allowed -= {"expected_revision", "expected_sha256", "verify"}
                path = payload.get("path")
                revision = payload.get("expected_revision", 0)
                expected_hash = payload.get("expected_sha256")
                if (
                    not isinstance(path, str)
                    or not path.startswith("/")
                    or len(path.encode()) > 4096
                    or "\x00" in path
                    or type(revision) is not int
                    or not 0 <= revision < 2**53
                    or type(payload.get("verify", False)) is not bool
                    or (
                        expected_hash is not None
                        and (
                            not isinstance(expected_hash, str)
                            or len(expected_hash) != 64
                            or any(c not in "0123456789abcdef" for c in expected_hash)
                        )
                    )
                ):
                    raise ValueError("invalid selection")
            allowed |= template_request_fields(command)
            allowed |= connection_request_fields(command)
            allowed |= transcription_request_fields(command)
            if command.name is CommandName.COMPONENT_CLEAR:
                allowed.add("expected_revision")
                revision = payload.get("expected_revision")
                if type(revision) is not int or not 0 <= revision < 2**53:
                    raise ValueError("invalid clear revision")
            if set(payload) - allowed:
                raise ValueError("unknown component fields")
            generation = payload.get("generation", 0)
            if type(generation) is not int or not 0 <= generation < 2**53:
                raise ValueError("invalid generation")
            seconds = payload.get("deadline", 1.0)
            if (
                type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or not 0 < seconds <= 30
            ):
                raise ValueError("invalid deadline")
            if deadline is not None:
                if (
                    type(deadline) not in (int, float)
                    or not math.isfinite(deadline)
                    or not 0 < deadline <= 30
                ):
                    raise ValueError("invalid operation deadline")
                seconds = min(seconds, deadline)
            with self._components_lock:
                if self._components_closed or not self.accepting:
                    code = RuntimeErrorCode.SHUTTING_DOWN
                elif command.name is CommandName.COMPONENT_LIST:
                    if generation != self._components_generation:
                        code = RuntimeErrorCode.STALE
                elif (
                    generation <= self._components_generation
                    or command.request_id in self._components_requests
                ):
                    code = RuntimeErrorCode.STALE
                elif (
                    command.name
                    in {
                        CommandName.COMPONENT_SETTINGS,
                        CommandName.COMPONENT_SELECT,
                        CommandName.COMPONENT_INSPECT,
                        CommandName.COMPONENT_CLEAR,
                    }
                    and self._component_settings_busy
                ) or self._components_pending >= 4:
                    code = RuntimeErrorCode.BUSY
                else:
                    self._components_generation = generation
                    if len(self._components_requests) >= 128:
                        self._components_requests.clear()
                    self._components_requests.add(command.request_id)
                    self._components_pending += 1
                    if command.name in {
                        CommandName.COMPONENT_SETTINGS,
                        CommandName.COMPONENT_SELECT,
                        CommandName.COMPONENT_INSPECT,
                        CommandName.COMPONENT_CLEAR,
                    }:
                        self._component_settings_busy = True
        except (ValueError, TypeError):
            code = RuntimeErrorCode.INVALID_COMMAND
            generation = 0
            seconds = 1.0
        token = OperationToken(
            operation_id=operation_id or command.request_id,
            generation=generation,
            kind=OperationKind.COMMAND,
            admitted_at=now,
            deadline=now + seconds,
        )
        handle = OperationHandle(token, future)
        if code is not None:
            finish(response(code))
            return handle
        if command.name is CommandName.COMPONENT_LIST:
            try:
                with self._components_lock:
                    finish(response())
            except (ValueError, TypeError, AttributeError):
                finish(response(RuntimeErrorCode.INVALID_COMMAND))
            return handle

        def complete(code=None, operation_payload=None):
            with self._components_lock:
                published = job["published"]
                if published is not None:
                    # Atomic replacement won the race. Report the durable result
                    # even if fsync/work completion crossed the operation deadline.
                    code = None
                    operation_payload = {
                        "selection": asdict(published),
                        "load_verified": published.load_verified,
                        "applies_to": "next_summary_admission",
                    }
                elif (
                    code is not None
                    and job["transcription_committed"] is not None
                    and job["transcription_render"] is not None
                ):
                    # Only an answer that crossed its deadline is rebuilt from
                    # the committed save. A normal reply keeps the worker's
                    # fresh read, which may already include a newer selection.
                    key, revision = job["transcription_committed"]
                    code = None
                    operation_payload = job["transcription_render"](
                        "saved", None, None, revision, key
                    )
                elif code is not None:
                    job["invalidated"] = code
                finish(response(code, operation_payload))

        async def execute() -> None:
            task = None
            operation_payload = None
            try:
                settings_request = command.name in {
                    CommandName.COMPONENT_SETTINGS,
                    CommandName.COMPONENT_SELECT,
                    CommandName.COMPONENT_INSPECT,
                    CommandName.COMPONENT_CLEAR,
                }
                if settings_request or self.readiness_service is not None:
                    task = asyncio.create_task(
                        asyncio.to_thread(
                            self._component_settings_work, command, token, job
                        )
                        if settings_request
                        else self.readiness_service.refresh()
                    )
                    remaining = max(0, token.deadline - time.monotonic())
                    done, _ = await asyncio.wait({task}, timeout=remaining)
                    if not done:
                        if not settings_request:
                            task.cancel()
                        task.add_done_callback(self._consume_component_task)
                        raise RuntimeCommandError(
                            RuntimeErrorCode.TIMEOUT, "component deadline expired"
                        )
                    result = task.result()
                    operation_payload = result if settings_request else None
                with self._components_lock:
                    if self._components_closed:
                        complete(RuntimeErrorCode.SHUTTING_DOWN)
                    elif generation != self._components_generation:
                        complete(RuntimeErrorCode.STALE)
                    elif time.monotonic() >= token.deadline:
                        complete(RuntimeErrorCode.TIMEOUT)
                    else:
                        complete(operation_payload=operation_payload)
            except RuntimeCommandError as exc:
                complete(exc.code)
            except asyncio.CancelledError:
                if task is not None:
                    task.cancel()
                complete(RuntimeErrorCode.SHUTTING_DOWN)
            except Exception:
                complete(RuntimeErrorCode.INVALID_COMMAND)
            finally:
                with self._components_lock:
                    self._components_pending -= 1
                    if settings_request:
                        if task is not None and not task.done():
                            task.add_done_callback(
                                lambda _: self._release_settings_slot()
                            )
                        else:
                            self._component_settings_busy = False

        with self._components_lock:
            if self._components_closed:
                self._components_pending -= 1
                finish(response(RuntimeErrorCode.SHUTTING_DOWN))
                return handle
            if self._components_loop is None:
                loop = asyncio.new_event_loop()
                self._components_loop = loop
                self._components_thread = threading.Thread(
                    target=self._run_component_loop,
                    args=(loop,),
                    name="component-observations",
                    daemon=True,
                )
                self._components_thread.start()
            asyncio.run_coroutine_threadsafe(execute(), self._components_loop)
        return handle

    def _release_settings_slot(self) -> None:
        with self._components_lock:
            self._component_settings_busy = False

    @staticmethod
    def _run_component_loop(loop: asyncio.AbstractEventLoop) -> None:
        try:
            loop.run_forever()
        finally:
            loop.close()

    @staticmethod
    def _consume_component_task(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    def shutdown_components(self) -> None:
        """Fence observations and stop the owned loop without awaiting probes."""
        with self._components_lock:
            if self._components_closed:
                return
            self._components_closed = True
            loop = self._components_loop
        if loop is None:
            return

        def stop() -> None:
            for task in asyncio.all_tasks(loop):
                task.cancel()
            loop.call_later(0.05, loop.stop)

        loop.call_soon_threadsafe(stop)
