#!/usr/bin/env python3
"""Opt-in host routing spike: does setting ``tdsc`` filter a live, mic-clocked tap?

REAL-ROUTE milestone M1 (``docs/real-route-plan.md``). Not a gate, not part of
the pytest run. It is audible, opens the microphone, creates a CoreAudio
aggregate and needs System Audio Recording permission for the invoking
terminal. Run it only while Scarecrow is not recording (INV-9: one tap).

It creates its own mic+tap aggregate, binds ``CATapRoutingBinding`` to that
existing tap, plays generated tones from disposable player processes, and for
All / include(player) / include(other) / exclude(player) / restore-All sets the
description, reads it back, measures the tap for a few seconds, times the
settle and watches the mic-side callbacks for gaps. A JSON receipt goes under
``.logs/real-route/``; scratch audio lives only in a scratch dir that is
deleted on every exit path. Nothing is written to the recordings library.

CATapDescription field meaning comes from ``_DESCRIPTION_FIELDS`` in
``scarecrow/tap_routing_binding.py`` and the SDK header
(``CATapDescription.h``); the receipt records the SDK and header evidence.

Exit status: 0 all criteria PASS, 1 a criterion FAILED, 2 refused (missing
``--i-understand`` or unsupported host), 3 refused (a recording is live or
liveness cannot be proven), 130 interrupted.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scarecrow.routing_activation import BindingReceipt  # noqa: E402
from scarecrow.tap_routing_binding import (  # noqa: E402
    CATapRoutingBinding,
    ExistingTapBinding,
)
from scripts import app_routing_probe_eval as grade  # noqa: E402
from scripts.app_routing_probe_host import LiveHost, ProbeError  # noqa: E402

IDENTITY_TIMEOUT_S = 10.0
WARMUP_S = 1.0
STREAM_SETTLE_S = 1.0  # fresh-stream startup, recorded but never graded
RECEIPT_DIR = Path("real-route")
EXIT_FAIL, EXIT_REFUSED, EXIT_RECORDING, EXIT_INTERRUPTED = 1, 2, 3, 130


# --- run ----------------------------------------------------------------------


def read_policy(description) -> dict:
    """Independent read of the policy fields from a ``tdsc`` description."""
    return {
        "uuid": str(description.UUID()),
        "bundle_ids": [str(v) for v in description.bundleIDs()],
        "exclusive": bool(description.isExclusive()),
        "restore": bool(description.isProcessRestoreEnabled()),
        "mute": int(description.isMuted()),
        "processes": [int(v) for v in description.processes()],
    }


class ProbeRun:
    """One probe run: setup, five routing steps, and unconditional teardown."""

    def __init__(self, args, host, log, clock=time.monotonic, sleep=time.sleep):
        self.args, self.host, self.log = args, host, log
        self.clock, self.sleep = clock, sleep
        self.stage = "init"
        self.handle = self.capture = self.players = None
        self.api = self.original = self.scratch = self.adapter = self.binding = None
        self.receipt: dict = {
            "schema_version": 1,
            "kind": "app-routing-probe",
            "started_utc": datetime.now(UTC).isoformat(),
            "status": "failed",
            "parameters": {
                "measure_s": args.measure_s,
                "max_gap_s": args.max_gap_s,
                "player": args.player,
                "mic_uid": args.mic_uid,
                "tone_present_min": grade.PRESENT_MIN,
                "tone_absent_max": grade.ABSENT_MAX,
            },
            "steps": [],
        }

    def execute(self) -> BaseException | None:
        """Run to completion; return an interrupt to re-raise, never an Exception."""
        interrupted = None
        try:
            self._setup()
            self._baseline()
            self._start_players()
            self._steps()
            self.receipt["status"] = "complete"
        except BaseException as exc:  # includes KeyboardInterrupt/SystemExit
            self.receipt["failure"] = {
                "stage": self.stage,
                "error": type(exc).__name__,
                "message": str(exc)[:300],
            }
            self.log(f"FAILED during {self.stage}: {type(exc).__name__}: {exc}")
            if not isinstance(exc, Exception):
                interrupted = exc
                self.receipt["status"] = "interrupted"
        finally:
            self.receipt["teardown"] = self._teardown()
            self.receipt["finished_utc"] = datetime.now(UTC).isoformat()
        self.receipt["criteria"] = grade.evaluate(self.receipt)
        self.receipt["overall"] = (
            "PASS" if all(c["passed"] for c in self.receipt["criteria"]) else "FAIL"
        )
        return interrupted

    def _setup(self) -> None:
        self.stage = "environment"
        self.receipt["environment"] = self.host.environment()
        self.stage = "scratch"
        self.scratch = self.host.make_scratch()
        self.log(f"scratch dir {self.scratch}")
        self.stage = "support"
        self.api = self.host.make_api()
        if not self.api.supports_bundle_routing():
            raise ProbeError("macOS 26+ bundle routing is unavailable on this host")
        self.stage = "aggregate"
        self.log(f"creating mic+tap aggregate (mic {self.args.mic_uid})")
        self.handle = self.host.create_aggregate(self.args.mic_uid)
        if self.handle is None:
            raise ProbeError("aggregate unavailable (permission or CoreAudio)")
        self.binding = ExistingTapBinding.from_handle(self.handle)
        self.adapter = CATapRoutingBinding(self.api)
        self.log(f"aggregate {self.handle.aggregate_id} tap {self.handle.tap_id}")
        self.stage = "original_description"
        self.original = self.api.read_description(self.handle.tap_id)
        self.receipt["initial_description"] = read_policy(self.original)
        self.stage = "capture"
        self.capture = self.host.open_capture(self.handle)
        started = self.clock()
        self.capture.start()
        self.log(f"input stream open; letting it settle {STREAM_SETTLE_S:.1f} s")
        self.sleep(STREAM_SETTLE_S)
        startup = self.capture.collect(started, self.clock())
        self.receipt["startup_mic"] = grade.mic_summary(startup, self.args.max_gap_s)

    def _observe(self) -> tuple[list, str | None]:
        try:
            return self.host.observe(), None
        except Exception as exc:
            return [], f"{type(exc).__name__}: {exc}"[:200]

    def _measure(self, label: str) -> grade.CaptureSlice:
        self.log(f"{label}: measuring {self.args.measure_s:.1f} s")
        t_lo = self.clock()
        self.sleep(self.args.measure_s)
        return self.capture.collect(t_lo, self.clock())

    def _baseline(self) -> None:
        self.stage = "baseline"
        players = self.host.make_players(self.args.player, self.scratch, self.log)
        self.players = players
        rows, error = self._observe()
        self.receipt["observed_before_playback"] = {"rows": rows, "error": error}
        self.log("baseline: tap with no probe tone playing")
        cap = self._measure("baseline")
        self.receipt["baseline"] = grade.analyze_step(
            cap,
            expected=dict.fromkeys(players.freqs, False),
            freqs=players.freqs,
            t_apply=cap.t_lo,
            max_gap_s=self.args.max_gap_s,
        )

    def _start_players(self) -> None:
        self.stage = "players"
        self.players.start()
        self.stage = "identity"
        deadline = self.clock() + IDENTITY_TIMEOUT_S
        rows: list = []
        while True:
            rows, error = self._observe()
            self.players.resolve(rows)
            if self.players.all_seen():
                break
            if not self.players.alive():
                raise ProbeError("a player process exited before it was observed")
            if self.clock() >= deadline:
                raise ProbeError(
                    f"player never appeared in the HAL process list: {error}"
                )
            self.sleep(0.25)
        ids = [r["bundle_id"] for r in rows if r.get("bundle_id")]
        self.receipt["identities"] = {
            "roles": {n: r.describe() for n, r in self.players.roles.items()},
            "resolved": self.players.resolved(),
            "other_bundle_id": self.players.other_bundle,
            "helper_relations": grade.helper_relations(ids),
        }
        self.log(f"player identities resolved: {self.players.resolved()}")
        self.stage = "warmup"
        self.sleep(WARMUP_S)

    def _steps(self) -> None:
        self.stage = "steps"
        player = self.players.roles["player"].bundle_id
        other = self.players.other_bundle
        plan = [
            ("all", (), True),
            ("include_player", (player,), False),
            ("include_other", (other,), False),
            ("exclude_player", (player,), True),
            ("restore_all", (), True),
        ]
        for seq, (name, bundles, exclusive) in enumerate(plan, start=1):
            if not self.players.resolved():
                reason = "player has no HAL bundle identity"
                self.receipt["steps"].append(
                    {"name": name, "skipped": True, "reason": reason}
                )
                continue
            self.stage = f"step:{name}"
            self.receipt["steps"].append(self._step(seq, name, bundles, exclusive))

    def _step(self, seq: int, name: str, bundles, exclusive: bool) -> dict:
        roles = self.players.roles
        expected = {
            role: grade.expected_audible(bundles, exclusive, roles[role].bundle_id)
            for role in roles
        }
        step = {
            "name": name,
            "bundle_ids": list(bundles),
            "exclusive": exclusive,
            "expected_audible": expected,
        }
        self.log(f"step {seq}/5 {name}: bundles={list(bundles)} exclusive={exclusive}")
        desired = SimpleNamespace(
            bundle_ids=tuple(bundles),
            exclusive=exclusive,
            preferences_revision=seq,
            inventory_revision=seq,
            inventory_generation=seq,
            operation_generation=seq,
        )
        context = BindingReceipt(
            self.receipt["environment"].get("git_head") or "hw-app-routing-probe",
            self.binding.tap_id,
            self.binding.tap_uuid,
            self.binding.aggregate_id,
            seq,
            seq,
            seq,
            seq,
            True,
            operation_id=f"probe-{name}",
            operation_generation=seq,
        )
        t_apply = self.clock()
        try:
            result = self.adapter.verify_production(
                self.binding, desired, lambda: True, expected=context
            )
            step["apply"] = {"ok": True, "evidence_kind": result["evidence_kind"]}
        except Exception as exc:
            step["apply"] = {
                "ok": False,
                "error": type(exc).__name__,
                "message": str(exc)[:200],
                "readback_mismatches": list(getattr(exc, "readback_mismatches", ())),
            }
            self.log(f"  apply failed: {exc}")
        step["apply"]["apply_s"] = round(self.clock() - t_apply, 4)
        try:
            policy = read_policy(self.api.read_description(self.handle.tap_id))
            policy["matches"] = grade.readback_matches(
                policy,
                {"bundle_ids": list(bundles), "exclusive": exclusive},
                self.handle.tap_uuid,
                all_mode=not bundles and exclusive,
            )
        except Exception as exc:
            policy = {"matches": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        step["readback"] = policy
        self.sleep(max(0.0, self.args.measure_s - (self.clock() - t_apply)))
        cap = self.capture.collect(t_apply, self.clock())
        step["analysis"] = grade.analyze_step(
            cap,
            expected=expected,
            freqs=self.players.freqs,
            t_apply=t_apply,
            max_gap_s=self.args.max_gap_s,
        )
        rows, error = self._observe()
        step["observed_processes"] = {
            "output_active": [r for r in rows if r.get("output_active")],
            "count": len(rows),
            "error": error,
        }
        verdict = "ok" if step["analysis"]["tones_as_expected"] else "MISMATCH"
        self.log(
            f"  readback={'ok' if policy.get('matches') else 'MISMATCH'} "
            f"tones={verdict} settle={step['analysis']['settle_s']} s"
        )
        return step

    def _teardown(self) -> dict:
        """Release everything, each item independently, in dependency order."""
        done: dict = {}

        def attempt(key: str, action) -> None:
            try:
                done[key] = action() is not False
            except BaseException as exc:
                done[key] = False
                self.log(f"teardown {key} failed: {type(exc).__name__}: {exc}")

        self.log("teardown: stopping players, stream, description, aggregate")
        attempt(
            "players_stopped", lambda: self.players.stop() if self.players else True
        )
        attempt(
            "capture_closed", lambda: self.capture.close() if self.capture else True
        )
        attempt("description_restored", self._restore_description)
        attempt("aggregate_destroyed", self._destroy_aggregate)
        attempt("scratch_removed", self._remove_scratch)
        done["clean"] = all(done.values())
        return done

    def _restore_description(self):
        if self.handle is not None and self.original is not None:
            self.api.set_description(self.handle.tap_id, self.original)
        return True

    def _destroy_aggregate(self):
        if self.handle is not None:
            self.host.destroy_aggregate(self.handle)
        return True

    def _remove_scratch(self):
        return True if self.scratch is None else self.host.remove_scratch(self.scratch)


# --- CLI ----------------------------------------------------------------------


def live_recordings() -> list[str]:
    """Live sessions across every recordings root; raises OSError if unprovable."""
    from scripts.active_recordings import active_sessions, recording_roots

    found = []
    for root in recording_roots():
        found.extend(f"{path} ({state})" for path, state in active_sessions(root))
    return found


def parse_args(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--i-understand", action="store_true", dest="understood")
    parser.add_argument("--mic-uid", default="BuiltInMicrophoneDevice")
    parser.add_argument("--player", choices=("tone-app", "afplay"), default="tone-app")
    parser.add_argument("--measure-s", type=float, default=grade.DEFAULT_MEASURE_S)
    parser.add_argument("--max-gap-s", type=float, default=grade.DEFAULT_MAX_GAP_S)
    args = parser.parse_args(argv)
    if not 1.0 <= args.measure_s <= 10.0:
        parser.error("--measure-s must be between 1 and 10")
    return args


def _write_receipt(logs_root: Path, receipt: dict) -> Path:
    folder = logs_root / RECEIPT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"app-routing-probe-{stamp}-{os.getpid()}.json"
    with path.open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle, indent=2, sort_keys=True, default=str)
        handle.write("\n")
    return path


def _terminate(_signum, _frame):
    raise SystemExit(143)


def main(
    argv=None,
    *,
    host=None,
    active_check=live_recordings,
    logs_root: Path | None = None,
    clock=time.monotonic,
    sleep=time.sleep,
    out=None,
    err=None,
) -> int:
    """Refuse unless safe, run the probe, write the receipt, print PASS/FAIL."""
    out, err = out or sys.stdout, err or sys.stderr
    args = parse_args(argv)
    started = clock()

    def log(text: str) -> None:
        print(f"[probe +{clock() - started:6.1f}s] {text}", file=err, flush=True)

    if not args.understood:
        print(
            "Refusing: this is audible, opens the microphone and creates a CoreAudio "
            "aggregate. Re-run with --i-understand while Scarecrow is not recording.",
            file=err,
        )
        return EXIT_REFUSED
    try:
        live = active_check()
    except OSError as exc:
        print(f"Refusing: cannot prove nothing is recording ({exc}).", file=err)
        return EXIT_RECORDING
    if live:
        print("Refusing: a recording is live (INV-9: no second tap):", file=err)
        for item in live:
            print(f"  {item}", file=err)
        return EXIT_RECORDING
    host = host or LiveHost()
    try:
        host.preflight()
    except ProbeError as exc:
        print(f"Refusing: {exc}.", file=err)
        return EXIT_REFUSED

    logs_root = logs_root or ROOT / ".logs"
    run = ProbeRun(args, host, log, clock, sleep)
    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        interrupted = run.execute()
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    try:
        path = _write_receipt(logs_root, run.receipt)
    except OSError as exc:
        print(f"FAIL: receipt could not be written: {exc}", file=err)
        return EXIT_FAIL
    for item in run.receipt["criteria"]:
        mark = "PASS" if item["passed"] else "FAIL"
        print(f"{mark}  {item['name']}: {item['detail']}", file=out)
    print(f"RESULT {run.receipt['overall']}; receipt {path}", file=out, flush=True)
    if isinstance(interrupted, KeyboardInterrupt):
        return EXIT_INTERRUPTED
    if interrupted is not None:
        raise interrupted
    return 0 if run.receipt["overall"] == "PASS" else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
