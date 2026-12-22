"""NativeBridgeServer's per-connection serve loop, frame dispatch, and event fan-out."""

from __future__ import annotations

import contextlib
import socket
import threading
from collections.abc import Mapping

from scarecrow.runtime_protocol import (
    ARCHIVE_COMMANDS,
    VOICE_CLIP_COMMANDS,
    CommandName,
    EventName,
    RuntimeEvent,
)

from . import live_speaker_deltas
from .framing import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    BridgeProtocolError,
    _version_from_hello,
    decode_frame,
)
from .logging_setup import log
from .recording_document_transport import (
    compatible_response,
    negotiate_document_version,
    request_feature_error,
)
from .transport_guards import peer_rejection, require_bounded_depth
from .writer import _SocketWriter

_UNBOUND_WRITER = object()


def _wire_identity(frame: Mapping[str, object]) -> tuple[str, str]:
    """Return the ``(command, request_id)`` a peer used, for reply correlation."""
    raw = frame.get("command", frame.get("name", ""))
    command = raw.strip()[:64] if isinstance(raw, str) else ""
    request_id = frame.get("request_id", frame.get("id", ""))
    return command, str(request_id) if request_id not in (None, "") else ""


class ConnectionMixin:
    """
    NativeBridgeServer's per-connection serve loop, frame dispatch, and event fan-out.
    """

    def serve_forever(self) -> None:
        self.start()
        with self._shutdown_condition:
            self._serving_thread = threading.get_ident()
        try:
            while not self._stop.is_set():
                try:
                    conn, _ = (
                        self._server.accept()
                        if self._server is not None
                        else (None, None)
                    )
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    log.exception("bridge accept failed")
                    continue
                if conn is None:
                    continue
                if not self._admit_peer(conn):
                    continue
                with self._client_lock:
                    if self._connection is not None:
                        conn.close()
                        continue
                    self._connection = conn
                try:
                    self.serve_connection(conn)
                finally:
                    with self._client_lock:
                        self._connection = None
        finally:
            try:
                self.close()
            finally:
                with self._shutdown_condition:
                    if self._serving_thread == threading.get_ident():
                        self._serving_thread = None

    def serve_connection(self, conn: socket.socket) -> None:
        """Serve a connected socket; exposed for socketpair tests."""
        conn.settimeout(self.handshake_timeout)
        reader = conn.makefile("rb")
        writer = _SocketWriter(conn, capacity=self.outbound_capacity)
        create_clip_owner = getattr(self.runtime, "create_voice_clip_owner", None)
        clip_owner = create_clip_owner() if callable(create_clip_owner) else None
        try:
            with self._shutdown_condition:
                if self._stop.is_set():
                    raise OSError("bridge shutdown is already in progress")
                self._writer = writer
            # Start before the handshake so a protocol error can still be
            # returned as a framed response before the connection closes.
            writer.start()
            hello = self._read(reader)
            version = _version_from_hello(hello)
            if (
                self.owner_token is not None
                and hello.get("owner_token") != self.owner_token
            ):
                raise BridgeProtocolError("bridge ownership mismatch")
            self._version = version
            document_version, document_epoch = negotiate_document_version(hello)
            self._document_version = document_version
            self._document_epoch = document_epoch
            acknowledgement: dict[str, object] = {
                "protocol": BRIDGE_PROTOCOL,
                "version": version,
                "type": "hello_ack",
                "recording_document_version": document_version,
                "recording_document_epoch": document_epoch,
                "capabilities": [
                    "commands",
                    "component_settings_v1",
                    "transcription_model_v1",
                    "events",
                    "decisions",
                    "audio_controls",
                    "capture_snapshot",
                    "capture_routing_details_v1",
                    "capture_preferences",
                    "capture_preferences_update",
                    "capture_inventory",
                    "input_devices",
                    "processing_recovery",
                    "meters",
                    "transcripts",
                    "quick_stop",
                    "speaker_recall",
                    "recording_documents",
                    "recording_voices_v1",
                    "recording_snapshot_v1",
                    "rich_transcript_v1",
                    "prior_context_v1",
                    "agenda_v1",
                    "recording_agenda_v1",
                    "recording_attachments_v1",
                    "prior_context_chain_v1",
                    "recording_enrichment_v1",
                    "voice_clip_transport_v1",
                    "voice_inference_v1",
                    "saved_speaker_people_v1",
                    "voice_reference_management_v1",
                    "recording_search",
                ],
            }
            if self.owner_token is not None:
                acknowledgement["owner_token"] = self.owner_token
            requested = hello.get("capabilities")
            if (
                isinstance(requested, list)
                and live_speaker_deltas.CAPABILITY in requested
            ):
                writer.live_speaker_deltas = live_speaker_deltas.DeltaEncoder()
                acknowledgement["capabilities"].append(live_speaker_deltas.CAPABILITY)
            writer.send(acknowledgement)
            # A reconnecting client lost its live-stream state: have it re-read.
            resync = getattr(
                getattr(self.runtime, "live_publisher", None), "resync_all", None
            )
            if callable(resync):
                resync("reconnect")
            schedule_gap_recovery = getattr(
                self.runtime, "schedule_saved_gap_recovery", None
            )
            buffered_decisions = self._send_pending_events()
            self.runtime.replay_pending_decisions(skip_ids=buffered_decisions)
            self.runtime.start_pending_postprocessing()
            if callable(schedule_gap_recovery):
                try:
                    schedule_gap_recovery()
                except Exception:
                    log.exception("Could not schedule saved speech-gap recovery")
            conn.settimeout(self.idle_timeout)
            while not self._stop.is_set():
                try:
                    frame = self._read(reader)
                except TimeoutError:
                    self.runtime.emit_status(
                        "bridge client heartbeat timeout", warning=True
                    )
                    break
                if frame is None:
                    break
                if not self._handle_frame(frame, voice_clip_owner=clip_owner):
                    break
        except (BridgeProtocolError, OSError) as exc:
            self._safe_send(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": self._version or BRIDGE_VERSION,
                    "type": "error",
                    "error": str(exc),
                },
                close_after=True,
            )
        finally:
            if clip_owner is not None:
                self.runtime.release_voice_clip_owner(clip_owner)
            with contextlib.suppress(OSError):
                reader.close()
            writer.close()
            with self._shutdown_condition:
                if self._writer is writer:
                    self._writer = None
                    self._document_version = None
                    self._document_epoch = None
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()

    def _admit_peer(self, conn: socket.socket) -> bool:
        """Close a peer that is not this user or, when named, the owning app."""
        try:
            reason = peer_rejection(
                self._peer_credentials(conn), expected_pid=self.peer_pid
            )
        except OSError:
            reason = "peer_credentials_unavailable"
        if reason is None:
            return True
        log.warning("bridge rejected connection reason=%s", reason)
        with contextlib.suppress(OSError):
            conn.close()
        return False

    def _read(self, reader) -> dict[str, object] | None:
        line = reader.readline(self.max_frame_bytes + 1)
        if not line:
            return None
        if not line.endswith(b"\n"):
            raise BridgeProtocolError("unterminated frame")
        require_bounded_depth(line)
        try:
            return decode_frame(line, max_bytes=self.max_frame_bytes)
        except RecursionError as exc:
            raise BridgeProtocolError("frame nesting is too deep") from exc

    def _handle_frame(
        self, frame: Mapping[str, object], *, voice_clip_owner=None
    ) -> bool:
        frame_type = frame.get("type", frame.get("kind"))
        if frame_type in {"ping", "heartbeat"}:
            request_id = frame.get("request_id", frame.get("id"))
            self._safe_send(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": self._version or BRIDGE_VERSION,
                    "type": "pong",
                    "request_id": request_id,
                    "state": self.runtime.state.value,
                }
            )
            return True
        if frame_type in {"command", "request"}:
            command = frame.get("command", frame.get("name"))
            feature_error = request_feature_error(
                frame,
                getattr(self, "_document_version", None) or 2,
                getattr(self, "_document_epoch", None),
                self.runtime,
            )
            if feature_error:
                self._safe_send(
                    {
                        "protocol": BRIDGE_PROTOCOL,
                        "version": self._version or BRIDGE_VERSION,
                        "type": "response",
                        "command": command,
                        "request_id": frame.get("request_id", frame.get("id", "")),
                        "ok": False,
                        "state": self.runtime.state.value,
                        "payload": {},
                        "error_code": "unsupported_version",
                        "error": feature_error,
                    }
                )
                return True
            archive_command_names = {name.value for name in ARCHIVE_COMMANDS}
            stop_sensitive_import_commands = {
                CommandName.IMPORT_AUDIO_BEGIN.value,
                CommandName.IMPORT_AUDIO_RESUME.value,
            }
            if self._stop_finalizing.is_set() and (
                command in stop_sensitive_import_commands
                or (
                    command not in archive_command_names
                    and command not in VOICE_CLIP_COMMANDS
                )
            ):
                self._send_stop_busy(frame)
                return True
            if command in {
                CommandName.STOP.value,
                CommandName.STOP_WITHOUT_SUMMARY.value,
            }:
                writer = self._writer
                if writer is not None:
                    self._stop_finalizing.set()
                    threading.Thread(
                        target=self._finalize_stop,
                        args=(dict(frame), writer),
                        name="scarecrow-bridge-stop",
                        daemon=True,
                    ).start()
                return True
            if command in VOICE_CLIP_COMMANDS:
                with self._shutdown_condition:
                    writer = self._writer
                wire = _wire_identity(frame)
                self.runtime.dispatch_operation(
                    frame,
                    voice_clip_owner=voice_clip_owner,
                    on_complete=lambda outcome: self._send_operation_outcome(
                        outcome, writer, wire=wire
                    ),
                )
                return True
            dispatch_operation = getattr(self.runtime, "dispatch_operation", None)
            if callable(dispatch_operation) and command not in {
                CommandName.STATUS.value,
                CommandName.HEARTBEAT.value,
            }:
                # Bind before dispatch: completion can be inline or arrive
                # after this connection has been replaced.
                with self._shutdown_condition:
                    writer = self._writer
                wire = _wire_identity(frame)
                dispatch_operation(
                    frame,
                    on_complete=lambda outcome: self._complete_command_operation(
                        outcome, writer, wire=wire
                    ),
                )
            else:
                response = self.runtime.dispatch(frame)
                close_after = response.ok and command == CommandName.SHUTDOWN.value
                with self._shutdown_condition:
                    writer = self._writer
                sent = self._send_to_writer(
                    writer,
                    {"protocol": BRIDGE_PROTOCOL, **response.to_message()},
                    close_after=close_after,
                    stop_event=self._stop if close_after else None,
                )
                if close_after and not sent:
                    self._stop.set()
            return True
        if frame_type == "decision":
            if self._stop_finalizing.is_set():
                self._send_stop_busy(frame, CommandName.DECISION.value)
                return True
            body = dict(frame)
            body["command"] = CommandName.DECISION.value
            body["payload"] = (
                dict(frame.get("payload", {}))
                if isinstance(frame.get("payload", {}), Mapping)
                else {}
            )
            for key in ("request_id", "id", "kind", "value", "accepted", "note"):
                if key in frame and key not in body["payload"]:
                    body["payload"][key] = frame[key]
            response = self.runtime.dispatch(body)
            self._safe_send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            if response.ok:
                self.runtime.start_pending_postprocessing()
            return True
        self._safe_send(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": self._version or BRIDGE_VERSION,
                "type": "error",
                "error": f"unknown frame type: {frame_type!r}",
            }
        )
        return False

    def _send_stop_busy(
        self, frame: Mapping[str, object], command: str | None = None
    ) -> None:
        """Reject command concurrency while durable Stop closure is running.

        A refusal carries no payload, so a client cannot recognise it by shape
        the way it recognises a device list or an annotation snapshot.  Name
        the command it answers, exactly as :meth:`RuntimeResponse.to_message`
        does for every routed reply.
        """
        request_id = frame.get("request_id", frame.get("id", ""))
        if command is None:
            raw = frame.get("command", frame.get("name", ""))
            command = raw.strip()[:64] if isinstance(raw, str) else ""
        self._safe_send(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": self._version or BRIDGE_VERSION,
                "type": "response",
                "command": command,
                "request_id": str(request_id),
                "ok": False,
                "state": self.runtime.state.value,
                "payload": {},
                "error_code": "busy",
                "error": "stop finalization is in progress",
            }
        )

    def _send_operation_outcome(
        self,
        outcome,
        writer=_UNBOUND_WRITER,
        *,
        wire: tuple[str, str] | None = None,
    ) -> None:
        """Publish to the captured writer; retain legacy direct-callback support.

        Explicit None stays unbound and cannot route a late result to a newly
        connected writer. Bridge admissions always pass their captured writer.
        ``wire`` is the request's ``(command, request_id)`` as the peer sent
        it: an admission rejection (for example a busy lease) carries no
        response, and the peer matches the reply on the wire command name, not
        on the internal operation kind.
        """
        if writer is _UNBOUND_WRITER:
            with self._shutdown_condition:
                writer = self._writer
        archive_names = {name.value for name in ARCHIVE_COMMANDS}
        response = getattr(outcome, "response", None)
        if response is not None and hasattr(response, "to_message"):
            is_archive = (
                getattr(response, "command", "") in archive_names
                or getattr(response, "command", "") in VOICE_CLIP_COMMANDS
            )
            close_after = (
                getattr(response, "ok", False)
                and response.command == CommandName.SHUTDOWN.value
            )
            sent = self._send_to_writer(
                writer,
                {"protocol": BRIDGE_PROTOCOL, **response.to_message()},
                is_archive=is_archive,
                close_after=close_after,
                stop_event=self._stop if close_after else None,
            )
            if close_after and not sent:
                self._stop.set()
            return
        cmd = getattr(getattr(outcome, "kind", None), "value", "")
        wire_command, wire_request_id = wire or ("", "")
        self._send_to_writer(
            writer,
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": self._version or BRIDGE_VERSION,
                "type": "response",
                "request_id": wire_request_id or getattr(outcome, "operation_id", ""),
                "command": wire_command or cmd,
                "ok": False,
                "state": self.runtime.state.value,
                "payload": {},
                "error_code": (
                    "busy"
                    if getattr(outcome, "error_code", None) == "busy"
                    else "shutting_down"
                    if getattr(outcome, "error_code", None)
                    in {"closed", "shutting_down"}
                    else "timeout"
                    if getattr(outcome, "quarantined", False)
                    else "capture_failure"
                ),
                "error": getattr(outcome, "error", None) or "operation failed",
            },
            is_archive=(wire_command or cmd) in archive_names,
        )

    def _complete_command_operation(
        self,
        outcome,
        writer: _SocketWriter | None,
        *,
        wire: tuple[str, str] | None = None,
    ) -> None:
        """Reply on the admitted connection, then replay its selected decisions."""
        self._send_operation_outcome(outcome, writer, wire=wire)
        response = getattr(outcome, "response", None)
        payload = getattr(response, "payload", None)
        if (
            response is None
            or not getattr(response, "ok", False)
            or getattr(response, "command", "") != CommandName.RECOVER.value
            or not isinstance(payload, Mapping)
            or payload.get("result") != "recovered"
        ):
            return

        # A successful explicit recovery has now bound the durable journal to
        # its selected session. Only the connection that issued it may receive
        # those requests; events already delivered during worker startup are
        # drained and excluded to avoid sending a second decision request.
        with self._shutdown_condition:
            if writer is None or self._writer is not writer:
                return
            buffered_decisions = {
                request_id
                for event in self.runtime.drain_events()
                if event.name is EventName.DECISION_REQUEST
                and isinstance(request_id := event.payload.get("request_id"), str)
            }
            self.runtime.replay_pending_decisions(skip_ids=buffered_decisions)

    def _finalize_stop(
        self, frame: Mapping[str, object], writer: _SocketWriter
    ) -> None:
        """Close capture away from the reader, then queue its durable response."""
        try:
            response = self.runtime.dispatch(frame)
            queued = writer.send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            if response.ok and queued:
                self.runtime.start_pending_postprocessing()
        finally:
            self._stop_finalizing.clear()

    def _on_runtime_event(self, event: RuntimeEvent) -> None:
        with self._shutdown_condition:
            writer = self._writer
        if writer is None:
            return
        writer.send(
            {"protocol": BRIDGE_PROTOCOL, **event.to_message()},
            event_name=event.name.value,
        )

    def _send_pending_events(self) -> set[str]:
        decision_ids: set[str] = set()
        for event in self.runtime.drain_events():
            if event.name is EventName.DECISION_REQUEST:
                request_id = event.payload.get("request_id")
                if isinstance(request_id, str):
                    decision_ids.add(request_id)
            self._on_runtime_event(event)
        return decision_ids

    def _safe_send(
        self,
        message: Mapping[str, object],
        *,
        is_archive: bool = False,
        close_after: bool = False,
        stop_event: threading.Event | None = None,
    ) -> bool:
        with self._shutdown_condition:
            writer = self._writer
        return self._send_to_writer(
            writer,
            message,
            is_archive=is_archive,
            close_after=close_after,
            stop_event=stop_event,
        )

    def _send_to_writer(
        self,
        writer: _SocketWriter | None,
        message: Mapping[str, object],
        *,
        is_archive: bool = False,
        close_after: bool = False,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Keep response, overload fallback and failure shutdown on one writer."""
        if writer is None:
            return False
        message = compatible_response(
            message,
            getattr(self, "_document_version", None) or 2,
            getattr(self, "runtime", None),
        )
        sent = writer.send(
            message,
            is_archive=is_archive,
            close_after=close_after,
            stop_event=stop_event,
        )
        if not sent and is_archive:
            cmd = message.get("command", "")
            req_id = message.get("request_id", "")
            is_ok = bool(message.get("ok", False))
            if not is_ok or cmd in {
                CommandName.RECORDING_EDIT.value,
                CommandName.RECORDING_UNDO.value,
                CommandName.RECORDING_VOICE_ASSIGN.value,
                CommandName.RECORDING_VOICE_BULK_ASSIGN.value,
                CommandName.RECORDING_SUMMARY_SELECT.value,
                CommandName.RECORDING_SUMMARY_ADMIT.value,
            }:
                sent = writer.send(message, is_archive_control=True)
            else:
                overload_response = {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": self._version or BRIDGE_VERSION,
                    "type": "response",
                    "request_id": str(req_id),
                    "command": str(cmd),
                    "ok": False,
                    "state": self.runtime.state.value,
                    "payload": {},
                    "error_code": "busy",
                    "error": "archive response queue overloaded",
                }
                sent = writer.send(overload_response, is_archive_control=True)
        if not sent and is_archive:
            # Saturated control admission is fail-visible; persisted mutation
            # receipts allow the peer to reconcile after reconnecting.
            with contextlib.suppress(OSError):
                writer.conn.shutdown(socket.SHUT_RDWR)
        return sent
