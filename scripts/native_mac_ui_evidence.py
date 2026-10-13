"""Bounded synthetic XCTest attachment export; no Runner filesystem access."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
import subprocess
from pathlib import Path

try:
    from scripts.native_mac_ui_records_evidence import (
        RECORD_LIMITS as RECORD_LIMITS,
    )
    from scripts.native_mac_ui_records_evidence import (
        SCENARIOS as SCENARIOS,
    )
    from scripts.native_mac_ui_records_evidence import (
        SESSIONS as SESSIONS,
    )
    from scripts.native_mac_ui_records_evidence import (
        _canonical_uuid as _canonical_uuid,
    )
    from scripts.native_mac_ui_records_evidence import (
        _digest as _digest,
    )
    from scripts.native_mac_ui_records_evidence import (
        validate_records_audit as validate_records_audit,
    )
except ModuleNotFoundError as error:
    if error.name != "scripts":
        raise
    from native_mac_ui_records_evidence import (
        RECORD_LIMITS as RECORD_LIMITS,
    )
    from native_mac_ui_records_evidence import (
        SCENARIOS as SCENARIOS,
    )
    from native_mac_ui_records_evidence import (
        SESSIONS as SESSIONS,
    )
    from native_mac_ui_records_evidence import (
        _canonical_uuid as _canonical_uuid,
    )
    from native_mac_ui_records_evidence import (
        _digest as _digest,
    )
    from native_mac_ui_records_evidence import (
        validate_records_audit as validate_records_audit,
    )


def _bounded_file(directory: Path, name: str, maximum: int) -> bytes:
    """Read only an exported regular leaf in the gate-owned output directory."""
    if not isinstance(name, str) or Path(name).name != name or name in {".", ".."}:
        raise ValueError("Redirected export filename")
    path = directory / name
    if directory.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected export evidence")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ValueError("Oversized or nonregular export evidence")
        value = stream.read(maximum + 1)
    if len(value) > maximum:
        raise ValueError("Oversized export evidence")
    return value


def _case_identifier(case: str) -> str:
    return f"ScarecrowMacRootFlowUITests/{case}()"


def _validate_case_files(
    body, payloads, *, scratch, temporary, product, on_owned, fixture_id
):
    """Bind allowlisted synthetic bytes to actual ownership, renders and digests."""
    nonce, case, run_id = body["nonce"], body["case"], body["run_id"]
    prefix = f"cases/scarecrow-mac-{nonce}/"
    files = body["files"]
    if not isinstance(files, list) or not 2 <= len(files) <= 258:
        raise ValueError("Missing or oversized transport file inventory")
    observed = {}
    used = set()
    total = 0
    for entry in files:
        path = entry["path"]
        valid = path in {
            "runner.json",
            f"ownership/{nonce}.json",
            prefix + "audit.json",
        }
        if path.startswith(prefix + "render-"):
            leaf = path[len(prefix) :]
            valid = bool(
                re.fullmatch(
                    r"render-[A-F0-9-]{36}\.(request\.json|response\.json|[0-7]\.png)",
                    leaf,
                )
            )
            if valid:
                _canonical_uuid(leaf[7:43])
        if not valid or path in observed:
            raise ValueError("Foreign or duplicate synthetic evidence path")
        token = _canonical_uuid(entry["token"])
        if token in used or token not in payloads:
            raise ValueError("Missing or duplicate payload attachment")
        used.add(token)
        data = payloads[token]
        maximum = 8 * 1024 * 1024 if path.endswith(".png") else 1024 * 1024
        total += len(data)
        if (
            len(data) > maximum
            or total > 128 * 1024 * 1024
            or entry["size"] != len(data)
        ):
            raise ValueError("Oversized or mismatched evidence size")
        if entry["sha256"] != hashlib.sha256(data).hexdigest():
            raise ValueError("Synthetic evidence digest mismatch")
        observed[path] = data
    if used != set(payloads):
        raise ValueError("Unbound payload attachment")
    runner = json.loads(observed["runner.json"])
    if runner != {
        "run_id": run_id,
        "temporary_root": str(temporary),
        "bundle_id": "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner",
    }:
        raise ValueError("Runner ownership receipt mismatch")
    record = json.loads(observed[f"ownership/{nonce}.json"])
    if (
        record.get("nonce") != nonce
        or record.get("case") != case
        or record.get("directory") != str(scratch / prefix.rstrip("/"))
    ):
        raise ValueError("Case ownership receipt mismatch")
    # Clean the exact owned suite even if later audit/render proof is incomplete.
    on_owned(record)
    audit = json.loads(observed[prefix + "audit.json"])
    executable = str(product / "Contents/MacOS/ScarecrowMacUIFixture")
    if (
        record.get("nonce") != nonce
        or record.get("case") != case
        or record.get("directory") != str(scratch / prefix.rstrip("/"))
        or audit.get("nonce") != nonce
        or audit.get("bundle_id") != fixture_id
        or audit.get("executable") != executable
        or audit.get("synthetic") is not True
        or audit.get("forbidden_commands") != []
        or audit.get("pid") != record.get("pid")
        or not isinstance(record.get("pid"), int)
        or record["pid"] <= 1
        or not isinstance(record.get("process_start"), list)
        or len(record["process_start"]) != 2
        or not all(isinstance(x, int) and x >= 0 for x in record["process_start"])
    ):
        raise ValueError("Fixture ownership/audit identity mismatch")
    validate_records_audit(audit, case)
    requests = [path for path in observed if path.endswith(".request.json")]
    referenced = {"runner.json", f"ownership/{nonce}.json", prefix + "audit.json"}
    for request_path in requests:
        request_id = request_path[len(prefix) + 7 : len(prefix) + 43]
        if json.loads(observed[request_path]) != {
            "nonce": nonce,
            "request_id": request_id,
        }:
            raise ValueError("Foreign render request")
        response_path = request_path.replace(".request.json", ".response.json")
        response = json.loads(observed[response_path])
        images = response.get("images")
        if (
            response.get("nonce") != nonce
            or response.get("request_id") != request_id
            or response.get("capture_kind") != "mounted-view-content"
            or "error" in response
            or response.get("root_title") != f"Scarecrow Root Fixture {nonce}"
            or not isinstance(images, list)
            or not 1 <= len(images) <= 8
            or images[0].get("is_root") is not True
        ):
            raise ValueError("Render response identity mismatch")
        referenced.update((request_path, response_path))
        for index, image in enumerate(images):
            name = f"render-{request_id}.{index}.png"
            if image.get("file") != name:
                raise ValueError("Foreign render image filename")
            data = observed[prefix + name]
            if len(data) < 24 or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
                raise ValueError("Invalid PNG evidence")
            width, height = struct.unpack(">II", data[16:24])
            if (
                width <= 0
                or height <= 0
                or (width, height) != (image.get("width"), image.get("height"))
            ):
                raise ValueError("PNG dimensions mismatch")
            referenced.add(prefix + name)
    if not requests or referenced != set(observed):
        raise ValueError("Missing render or unbound synthetic file")
    return record, observed


def collect_run_evidence(
    scratch: Path,
    output: Path,
    *,
    run_id: str,
    temporary: Path,
    product: Path,
    execute=None,
    cases,
    fixture_id,
    cleanup_preferences,
) -> list[str]:
    """Export synthetic XCTest attachments; never access the Runner container."""
    _canonical_uuid(run_id)
    if scratch != temporary / f"scarecrow-mac-ui-{run_id}":
        raise SystemExit("UI scratch ownership mismatch")
    execute = execute or subprocess.run
    exported = output / "attachments"
    if exported.exists() or exported.is_symlink():
        raise ValueError("Fresh attachment output already exists")
    exported.mkdir(mode=0o700)
    errors, ledger = [], []
    try:
        result = output / "root.xcresult"
        for command, destination in [
            (
                [
                    "xcrun",
                    "xcresulttool",
                    "export",
                    "attachments",
                    "--path",
                    str(result),
                    "--output-path",
                    str(exported),
                    "--filter",
                    "scarecrow.*",
                ],
                "export.log",
            ),
            (
                [
                    "xcrun",
                    "xcresulttool",
                    "get",
                    "test-results",
                    "tests",
                    "--path",
                    str(result),
                    "--compact",
                ],
                "test-results.json",
            ),
        ]:
            completed = execute(command, capture_output=True, text=True, timeout=60)
            if (
                completed.returncode != 0
                or len(completed.stdout.encode()) > 4 * 1024 * 1024
            ):
                raise ValueError("XCTest synthetic export failed or oversized")
            (output / destination).write_text(completed.stdout)
        nodes = json.loads(_bounded_file(output, "test-results.json", 4 * 1024 * 1024))
        actual = []

        def visit(node):
            if node.get("nodeType") == "Test Case":
                actual.append((node.get("nodeIdentifier"), node.get("result")))
            for child in node.get("children", []):
                visit(child)

        for node in nodes["testNodes"]:
            visit(node)
        expected = {_case_identifier(case) for case in cases}
        if len(actual) != len(cases) or {x[0] for x in actual} != expected:
            errors.append("Missing exact expected XCTest result identities")
        elif any(value != "Passed" for _, value in actual):
            errors.append("XCTest journeys did not all pass")
        manifest = json.loads(_bounded_file(exported, "manifest.json", 1024 * 1024))
        if not isinstance(manifest, list) or len(manifest) > len(cases):
            raise ValueError("Missing or oversized export manifest")
        seen_cases, nonces, exported_names = set(), set(), set()
        removed_runs = 0
        for group in manifest:
            try:
                identifier = group["testIdentifier"]
                if identifier not in expected or identifier in seen_cases:
                    raise ValueError("Foreign or duplicate export test identity")
                seen_cases.add(identifier)
                attachments = group["attachments"]
                if len(attachments) > 260:
                    raise ValueError("Oversized attachment inventory")
                envelopes, payloads = {}, {}
                for attachment in attachments:
                    filename, name = (
                        attachment["exportedFileName"],
                        attachment["suggestedHumanReadableName"],
                    )
                    if (
                        filename in exported_names
                        or not isinstance(name, str)
                        or len(name) > 512
                    ):
                        raise ValueError("Duplicate or malformed attachment")
                    exported_names.add(filename)
                    data = _bounded_file(exported, filename, 8 * 1024 * 1024)
                    if name.startswith("scarecrow.payload."):
                        token = _canonical_uuid(
                            name[
                                len("scarecrow.payload.") : len("scarecrow.payload.")
                                + 36
                            ]
                        )
                        if token in payloads:
                            raise ValueError("Duplicate payload token")
                        payloads[token] = data
                    elif name.startswith("scarecrow.transport."):
                        if len(data) > 1024 * 1024:
                            raise ValueError("Oversized transport envelope")
                        body = json.loads(data)
                        nonce = _canonical_uuid(body["nonce"])
                        case, kind = body["case"], body["kind"]
                        prefix = f"scarecrow.transport.{run_id}.{case}.{nonce}.{kind}"
                        exported_name = re.fullmatch(
                            re.escape(prefix) + r"_0_([A-F0-9-]{36})\.json", name
                        )
                        if (
                            body.get("v") != 1
                            or body.get("run_id") != run_id
                            or _case_identifier(case) != identifier
                            or kind not in {"manifest", "cleanup"}
                            or exported_name is None
                            or kind in envelopes
                        ):
                            raise ValueError("Foreign or duplicate transport envelope")
                        _canonical_uuid(exported_name[1])
                        envelopes[kind] = body
                    else:
                        raise ValueError("Non-synthetic exported attachment")
                if set(envelopes) != {"manifest", "cleanup"}:
                    raise ValueError("Missing evidence/cleanup receipt")
                body, cleanup = envelopes["manifest"], envelopes["cleanup"]
                nonce = body["nonce"]
                if nonce in nonces or cleanup["nonce"] != nonce:
                    raise ValueError("Duplicate nonce or foreign Runner cleanup")
                if cleanup.get("errors") != []:
                    errors.append(
                        "Runner cleanup errors: " + str(cleanup.get("errors"))
                    )
                nonces.add(nonce)
                entry = {
                    "nonce": nonce,
                    "domain": f"ScarecrowRootUI.{nonce}",
                    "cleanup_owner": "unsandboxed gate helper",
                    "status": "pending",
                }

                def cleanup_owned_preferences(record, entry=entry):
                    ledger.append(entry)
                    try:
                        entry["status"] = cleanup_preferences(record["nonce"])
                    except (Exception, SystemExit) as error:
                        entry["status"] = "failed"
                        errors.append(str(error))

                record, observed = _validate_case_files(
                    body,
                    payloads,
                    scratch=scratch,
                    temporary=temporary,
                    product=product,
                    on_owned=cleanup_owned_preferences,
                    fixture_id=fixture_id,
                )
                if (
                    cleanup.get("case_removed") is not True
                    or cleanup.get("fixture_terminated") is not True
                ):
                    errors.append("Runner case cleanup not confirmed")
                if cleanup.get("run_removed") is True:
                    removed_runs += 1
                if record.get("completed") is not True:
                    errors.append(
                        "UI qualification missing successful completed-case receipt"
                    )
                retained = output / "scratch-evidence"
                for relative, data in observed.items():
                    path = retained / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if path.exists() and path.read_bytes() != data:
                        raise ValueError("Conflicting retained synthetic evidence")
                    path.write_bytes(data)
            except (Exception, SystemExit) as error:
                errors.append(str(error))
        if seen_cases != expected or removed_runs != 1:
            errors.append(
                "Missing exact expected retained cases or final Runner run cleanup"
            )
    except (Exception, SystemExit) as error:
        errors.append(str(error))
    finally:
        (output / "preferences-ledger.json").write_text(json.dumps(ledger, indent=2))
    return errors
