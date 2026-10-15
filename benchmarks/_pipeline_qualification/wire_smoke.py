"""Hermetic synthetic Python serializer preparation, never native qualification."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import importlib.util
import json
import math
import struct
import sys
import time
from pathlib import Path
from types import ModuleType

from . import EvidenceError, digest, integer, require, schema_receipt, validate_finite
from .manifest import validate_excerpt

ROOT = Path(__file__).resolve().parents[2]
SOURCE_HASHES = {
    "scarecrow/native_bridge/framing.py": "e325fab59e787c3c98945cefc27a5adb20789d631732e92cb37a790bdf6aa582",
    "scarecrow/runtime_protocol.py": "b0218a8f10d84d91b11f1c8e6938d8a316cef18c246a9be2884875f950e32c83",
    "scarecrow/__init__.py": "54415bb0c355b090a68f0982d5a20dc31781465af3e4f6a42a74f73f57206c8c",
    "scarecrow/meeting_types.py": "5fa8f529f6c31677b352cc8fe8898a6c9902a8928d8f7344f76459841780548c",
    "scarecrow/mic_speaker_defaults.py": "26d33b9f2bab785bbb47c17043b15b1b07cda2f77dd8b16acafc6c49a810d958",
}
FROZEN_HASHES = {
    "benchmarks/_pipeline_qualification/__init__.py": "ce003877908a2b168dce955ad58decf6faf9585d8e196d50fe3bd179b20a76be",
    "benchmarks/_pipeline_qualification/manifest.py": "e4fc274d530c3a7af3b0267bb86372b6dc54c345ca03c18d55f73476635ddf2a",
}
MISSING_GATES = [
    "licensed pinned asset",
    "dependency receipt",
    "candidate acceptance",
    "owner window",
    "no active capture",
    "host lease",
    "actual adapter receipt",
    "actual producer receipt",
    "actual wire receipt",
    "native scheduled frame proof",
]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load(name: str, path: Path, *, package: bool = False) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        name, path, submodule_search_locations=[str(path.parent)] if package else None
    )
    require(spec is not None and spec.loader is not None, "module spec unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    # Compile the pinned source directly to avoid importlib writing a .pyc file.
    source = path.read_bytes()
    require(
        _sha(source) == SOURCE_HASHES[str(path.relative_to(ROOT))],
        "source changed during loading",
    )
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def load_framer() -> tuple[ModuleType, dict]:
    """Load only the bound Main snapshot; restore temporary module registrations."""
    hashes = {name: _sha((ROOT / name).read_bytes()) for name in SOURCE_HASHES}
    require(hashes == SOURCE_HASHES, "baseline source drift")
    frozen = {name: _sha((ROOT / name).read_bytes()) for name in FROZEN_HASHES}
    require(frozen == FROZEN_HASHES, "frozen schema source drift")
    names = (
        "scarecrow",
        "scarecrow.meeting_types",
        "scarecrow.mic_speaker_defaults",
        "scarecrow.runtime_protocol",
        "_task32_prep_framing",
    )
    previous = {name: sys.modules.get(name) for name in names}
    try:
        package = _load(names[0], ROOT / "scarecrow/__init__.py", package=True)
        meeting_types = _load(names[1], ROOT / "scarecrow/meeting_types.py")
        mic_defaults = _load(names[2], ROOT / "scarecrow/mic_speaker_defaults.py")
        # Manual source loading bypasses import machinery, so attach only these
        # two hash-pinned pure helpers before executing runtime_protocol.
        package.meeting_types = meeting_types
        package.mic_speaker_defaults = mic_defaults
        _load(names[3], ROOT / "scarecrow/runtime_protocol.py")
        framing = _load(names[4], ROOT / "scarecrow/native_bridge/framing.py")
        require(framing.MAX_FRAME_BYTES == 262144, "framer cap drift")
        identity = {
            "module": framing.__name__,
            "filename": framing.__file__,
            "source_hashes": hashes,
            "dependency_identities": {
                name: {
                    "filename": str(ROOT / name),
                    "sha256": hashes[name],
                }
                for name in (
                    "scarecrow/meeting_types.py",
                    "scarecrow/mic_speaker_defaults.py",
                )
            },
            "session_defaults_reader": "loaded, never invoked",
            "frozen_hashes": frozen,
            "historical_base": "1bdc0cf31d3a60cb1b7c68b25d6b54b7e017e247",
            "proof": "bound Main snapshot serializer functions only; no qualification",
        }
        return framing, identity
    finally:
        for name, module in previous.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _geometry(sample_count: int, sample_rate: int, channels: int, page_bytes: int):
    require(integer(sample_rate, 1) and sample_rate <= 48000, "sample rate")
    require(type(channels) is int and channels in (1, 2), "channel count")
    require(integer(sample_count) and sample_count <= 30 * sample_rate, "sample count")
    require(integer(page_bytes, 1) and page_bytes <= 65536, "raw page cap")
    require(page_bytes % (4 * channels) == 0, "page frame alignment")
    require(
        math.ceil(sample_count * channels * 4 / page_bytes) <= 4096, "page count budget"
    )


def _pcm(sample_count: int, channels: int) -> bytes:
    # A 256-frame exact finite float32 ramp, with distinct interleaved channels.
    cycle = b"".join(
        struct.pack("<f", (frame * channels + channel) / 1024)
        for frame in range(256)
        for channel in range(channels)
    )
    count, tail = divmod(sample_count, 256)
    return cycle * count + cycle[: tail * channels * 4]


def synthetic_fixture(
    sample_count: int = 48000,
    sample_rate: int = 48000,
    channels: int = 2,
    page_bytes: int = 65536,
) -> dict:
    """Generate bounded deterministic PCM only; never accept audio or file paths."""
    _geometry(sample_count, sample_rate, channels, page_bytes)
    pcm = _pcm(sample_count, channels)
    pcm_digest = _sha(pcm)
    pages = []
    for cursor, offset in enumerate(range(0, len(pcm), page_bytes)):
        raw = pcm[offset : offset + page_bytes]
        pages.append(
            {
                "artifact_id": "synthetic-pcm",
                "pcm_digest": pcm_digest,
                "cursor": cursor,
                "offset": offset,
                "byte_count": len(raw),
                "page_id": f"synthetic-page:{cursor}",
                "page_digest": _sha(raw),
                "payload_base64": base64.b64encode(raw).decode("ascii"),
                "sample_rate": sample_rate,
                "channels": channels,
                "pcm_format": "f32le_interleaved",
                "total_bytes": len(pcm),
                "synthetic": True,
            }
        )
    layout = [f"synthetic-channel-{i}" for i in range(channels)]
    clock = excerpt = None
    if sample_count:
        clock = {
            "schema_version": 1,
            "recording_id": "synthetic-recording",
            "capture_generation": 0,
            "clock_epoch_id": "synthetic-epoch",
            "source": "synthetic",
            "segment_id": "synthetic-segment",
            "audio_asset_id": "synthetic-source",
            "sample_rate": sample_rate,
            "channel_layout": layout,
            "archive_sample_start": 0,
            "sample_count": sample_count,
            "monotonic_start_ns": 0,
            "monotonic_end_ns": round(sample_count * 1_000_000_000 / sample_rate),
            "routing_revision": "synthetic-route",
            "aec_revision": "synthetic-aec",
            "availability": "available",
            "config_digest": digest("synthetic-config"),
            "synthetic": True,
        }
        excerpt = {
            "schema_version": 1,
            "recording_id": "synthetic-recording",
            "audio_asset_id": "synthetic-source",
            "source_digest": digest("synthetic recipe, not actual FLAC proof"),
            "archive_sample_start": 0,
            "sample_count": sample_count,
            "sample_rate": sample_rate,
            "channel_layout": layout,
            "artifact_id": "synthetic-pcm",
            "pcm_digest": pcm_digest,
            "pcm_format": "f32le_interleaved",
            "synthetic": True,
            "compatibility": {
                "model_id": "synthetic-model",
                "checkpoint_revision": "synthetic-r1",
                "dimension": 1,
                "normalization": "none",
                "extraction_kind": "exact_excerpt",
                "preprocessing_revision": "synthetic-preprocessing",
                "scoring_revision": "synthetic-scoring",
                "calibration_receipt_id": "synthetic-calibration",
            },
            "membership": {
                "speaker_id": "synthetic-singleton",
                "evidence_kind": "exact_excerpt",
                "confirmed": True,
                "synthetic": True,
            },
            "pages": [
                {k: v for k, v in p.items() if k != "payload_base64"} for p in pages
            ],
        }
        excerpt["excerpt_digest"] = digest(excerpt)
    spec = {
        "synthetic": True,
        "sample_count": sample_count,
        "sample_rate": sample_rate,
        "channels": channels,
        "page_bytes": page_bytes,
        "total_bytes": len(pcm),
        "pcm_format": "f32le_interleaved",
        "pcm_digest": pcm_digest,
        "pages": pages,
        "clock": clock,
        "excerpt": excerpt,
        "snapshot": {"identity": "synthetic-only", "revision": "task32.0-prep-v1"},
    }
    spec["spec_digest"] = digest(spec)
    return spec


def _bounded_json(value, *, budget: int = 64 * 1024 * 1024) -> None:
    """Bound supplied metadata before serialization or PCM allocation."""
    remaining = budget
    nodes = 0

    def visit(item, depth):
        nonlocal remaining, nodes
        nodes += 1
        require(depth <= 16 and nodes <= 500000, "metadata complexity budget")
        if isinstance(item, str):
            remaining -= len(item)
        elif isinstance(item, dict):
            remaining -= len(item)
            for key, child in item.items():
                require(isinstance(key, str), "JSON key type")
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif isinstance(item, list):
            remaining -= len(item)
            for child in item:
                visit(child, depth + 1)
        else:
            require(item is None or type(item) in (bool, int, float), "JSON value type")
        require(remaining >= 0, "metadata byte budget")

    visit(value, 0)


def _validate(spec: dict) -> bytes:
    require(isinstance(spec, dict), "spec object")
    _bounded_json(spec)
    validate_finite(spec)
    _geometry(
        spec["sample_count"], spec["sample_rate"], spec["channels"], spec["page_bytes"]
    )
    require(spec["synthetic"] is True, "synthetic inputs only")
    require(spec["pcm_format"] == "f32le_interleaved", "PCM format")
    expected = _pcm(spec["sample_count"], spec["channels"])
    require(
        type(spec["total_bytes"]) is int and spec["total_bytes"] == len(expected),
        "total bytes",
    )
    require(spec["pcm_digest"] == _sha(expected), "whole PCM digest")
    pages = spec["pages"]
    count = math.ceil(len(expected) / spec["page_bytes"])
    require(isinstance(pages, list) and len(pages) == count, "missing/duplicate pages")
    for cursor, page in enumerate(pages):
        require(isinstance(page, dict), "page object")
        offset = cursor * spec["page_bytes"]
        raw = expected[offset : offset + spec["page_bytes"]]
        require(
            page["cursor"] == cursor
            and type(page["cursor"]) is int
            and page["offset"] == offset
            and type(page["offset"]) is int,
            "page order/offset",
        )
        require(page["page_id"] == f"synthetic-page:{cursor}", "page identity")
        require(
            page["artifact_id"] == "synthetic-pcm"
            and page["pcm_digest"] == spec["pcm_digest"],
            "page artifact/digest",
        )
        require(
            type(page["byte_count"]) is int and page["byte_count"] == len(raw),
            "raw page geometry",
        )
        for key in (
            "sample_rate",
            "channels",
            "pcm_format",
            "total_bytes",
            "synthetic",
        ):
            require(
                type(page[key]) is type(spec[key]) and page[key] == spec[key],
                f"page {key} mismatch",
            )
        _bounded_json(page, budget=262144)
        payload = page["payload_base64"]
        require(isinstance(payload, str) and len(payload) <= 87384, "payload cap")
        require(page["page_digest"] == _sha(raw), "page digest")
    validate_finite(spec)
    require(
        spec["spec_digest"]
        == digest({k: v for k, v in spec.items() if k != "spec_digest"}),
        "stale spec",
    )
    if expected:
        require(
            spec["clock"]["synthetic"] is True and spec["excerpt"]["synthetic"] is True,
            "synthetic provenance",
        )
        validate_excerpt(spec["excerpt"], spec["clock"])
        require(
            spec["excerpt"]["pages"]
            == [{k: v for k, v in p.items() if k != "payload_base64"} for p in pages],
            "excerpt page drift",
        )
        for key in ("sample_count", "sample_rate", "pcm_digest", "pcm_format"):
            require(spec["excerpt"][key] == spec[key], "excerpt geometry drift")
        require(
            len(spec["excerpt"]["channel_layout"]) == spec["channels"],
            "excerpt channel drift",
        )
    else:
        require(
            spec["clock"] is None and spec["excerpt"] is None,
            "empty has no excerpt membership/source proof",
        )
    return expected


def probe(
    spec: dict,
    *,
    cancel=None,
    deadline_seconds: float = 30,
    monotonic=time.monotonic,
    progress=None,
) -> dict:
    """Roundtrip each fixture page using actual functions; retain partial evidence."""
    receipt = {
        "status": "UNQUALIFIED",
        "runtime_qualification_status": "UNQUALIFIED",
        "harness_stage_a_status": "REJECTED",
        "finished": False,
        "scope": "Python serializer synthetic byte-roundtrip only",
        "native_scheduled_frame_proof": "unavailable",
        "missing_gates": MISSING_GATES,
        "predecessor_acceptance": "31.1-31.3 pending; Main owns phase acceptance",
        "schema": schema_receipt(),
        "processed_pages": [],
        "processed_frames": 0,
        "remaining_ordered_page_ids": [],
        "owned_children": [],
        "code_digest": _sha(Path(__file__).read_bytes()),
    }

    def emit():
        update = {
            "processed_pages": len(receipt["processed_pages"]),
            "processed_frames": receipt["processed_frames"],
        }
        if progress is None:
            print(json.dumps(update), file=sys.stderr, flush=True)
        else:
            progress(update)

    try:
        require(
            type(deadline_seconds) in (int, float)
            and math.isfinite(deadline_seconds)
            and 0 <= deadline_seconds <= 30,
            "deadline bound",
        )
        started = monotonic()
        emit()
        expected = _validate(spec)
        receipt.update(
            spec_digest=spec["spec_digest"],
            snapshot_digest=digest(spec["snapshot"]),
            page_plan_digest=digest(spec["pages"]),
        )
        receipt["remaining_ordered_page_ids"] = [p["page_id"] for p in spec["pages"]]
        framing, identity = load_framer()
        receipt["loader_identity"] = identity
        rebuilt = bytearray()
        for page in spec["pages"]:
            if (
                cancel is not None and cancel()
            ) or monotonic() - started >= deadline_seconds:
                receipt["harness_stage_a_status"] = "INCOMPLETE"
                receipt["reason"] = "cancelled or deadline reached"
                break
            encoded = framing.encode_frame(page)
            require(len(encoded) < 262144, "strict encoded frame cap")
            decoded = framing.decode_frame(encoded)
            require(decoded == page, "decoded metadata drift")
            raw = base64.b64decode(decoded["payload_base64"], validate=True)
            require(
                len(raw) == page["byte_count"] <= 65536
                and len(raw) % (4 * spec["channels"]) == 0,
                "decoded geometry",
            )
            offset = page["offset"]
            require(
                offset == len(rebuilt)
                and raw == expected[offset : offset + len(raw)]
                and _sha(raw) == page["page_digest"],
                "corrupt payload",
            )
            rebuilt.extend(raw)
            receipt["processed_pages"].append(
                {
                    "page_id": page["page_id"],
                    "page_digest": _sha(raw),
                    "encoded_digest": _sha(encoded),
                    "encoded_bytes": len(encoded),
                    "offset": offset,
                    "byte_count": len(raw),
                }
            )
            receipt["processed_frames"] += len(raw) // (4 * spec["channels"])
            receipt["remaining_ordered_page_ids"].pop(0)
            emit()
        else:
            if (
                cancel is not None and cancel()
            ) or monotonic() - started >= deadline_seconds:
                receipt["harness_stage_a_status"] = "INCOMPLETE"
                receipt["reason"] = "cancelled or deadline reached"
            else:
                require(
                    bytes(rebuilt) == expected
                    and _sha(rebuilt) == spec["pcm_digest"]
                    and receipt["processed_frames"] == spec["sample_count"],
                    "whole buffer mismatch",
                )
                receipt.update(
                    harness_stage_a_status="COMPLETE",
                    finished=True,
                    reconstructed_pcm_digest=_sha(rebuilt),
                )
    except (EvidenceError, KeyError, TypeError, ValueError, binascii.Error) as exc:
        receipt["harness_stage_a_status"] = "REJECTED"
        receipt["reason"] = str(exc)
    except Exception as exc:
        receipt["harness_stage_a_status"] = "FAILED"
        receipt["reason"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            emit()
        except Exception as exc:
            receipt.update(
                harness_stage_a_status="FAILED",
                finished=False,
                reason=f"progress failed: {type(exc).__name__}: {exc}",
            )
            receipt.pop("reconstructed_pcm_digest", None)
    receipt["receipt_digest"] = digest(receipt)
    return receipt


def main() -> int:
    """Standalone future synthetic-only CLI; stdout only, no persistent writes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-count", type=int, default=48000)
    parser.add_argument("--sample-rate", type=int, default=48000)
    parser.add_argument("--channels", type=int, default=2)
    args = parser.parse_args()
    try:
        result = probe(
            synthetic_fixture(args.sample_count, args.sample_rate, args.channels)
        )
    except EvidenceError as exc:
        result = {
            "status": "UNQUALIFIED",
            "runtime_qualification_status": "UNQUALIFIED",
            "harness_stage_a_status": "REJECTED",
            "reason": str(exc),
        }
    print(json.dumps(result, sort_keys=True))
    return 0 if result["harness_stage_a_status"] == "COMPLETE" else 2


if __name__ == "__main__":
    raise SystemExit(main())
