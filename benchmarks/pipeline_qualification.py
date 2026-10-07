"""Validate/score JSON or replay synthetic streams without neural construction.

Run: python benchmarks/pipeline_qualification.py validate corpus.json
     python benchmarks/pipeline_qualification.py score corpus.json
     python benchmarks/pipeline_qualification.py mock-replay fake.json
     python benchmarks/pipeline_qualification.py local
     python benchmarks/pipeline_qualification.py merge-shards fake.json --shards a.json b.json
     python benchmarks/pipeline_qualification.py identity identity.json
     python benchmarks/pipeline_qualification.py echo echo.json
     python benchmarks/pipeline_qualification.py stage-b binding.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

if __package__:
    from ._pipeline_qualification.manifest import schema_receipt
    from ._pipeline_qualification.metrics import score_corpus
else:
    from _pipeline_qualification.manifest import schema_receipt
    from _pipeline_qualification.metrics import score_corpus


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"nonfinite JSON constant: {value}")


def _read_json(path: Path) -> dict:
    if path.suffix.lower() != ".json" or not path.is_file():
        raise ValueError("expected an explicit existing .json file")
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
    )


def _write_evidence(path: Path, value: dict) -> None:
    """Atomically publish complete or partial synthetic evidence to explicit JSON."""
    if path.suffix.lower() != ".json":
        raise ValueError("evidence output must be .json")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False, dir=path.parent, suffix=".json"
        ) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, sort_keys=True, allow_nan=False)
            handle.flush()
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _replay_command(args, value: dict) -> dict:
    if __package__:
        from ._pipeline_qualification.replay import (
            merge_shards,
            mock_replay,
            replay_shard,
        )
    else:
        from _pipeline_qualification.replay import (
            merge_shards,
            mock_replay,
            replay_shard,
        )

    def progress(update: dict) -> None:
        print(
            json.dumps({"progress": update}, sort_keys=True),
            file=sys.stderr,
            flush=True,
        )

    if args.command == "merge-shards":
        return merge_shards(
            value, [_read_json(p) for p in (args.shards or [])], args.shard_count
        )
    resume = _read_json(args.resume) if args.resume else None
    if args.shard_index is not None:
        if resume is not None:
            raise ValueError("resume a selected stream plan, not a shard envelope")
        return replay_shard(
            value, args.shard_index, args.shard_count, progress=progress
        )
    if args.shard_count != 1:
        raise ValueError("shard-count requires shard-index")
    return mock_replay(value, resume=resume, progress=progress)


def main(argv: list[str] | None = None) -> int:
    """Emit a JSON result and receipt; invalid/insufficient evidence exits 2."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "validate",
            "score",
            "mock-replay",
            "local",
            "merge-shards",
            "identity",
            "echo",
            "stage-b",
        ),
    )
    parser.add_argument(
        "json_file", nargs="?", type=Path, help="Explicit JSON file only; no discovery"
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--shard-index", type=int)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--shards", type=Path, nargs="*")
    try:
        args = parser.parse_args(argv)
        if args.command == "local":
            if __package__:
                from ._pipeline_qualification.runtime_adapter import local_preflight
            else:
                from _pipeline_qualification.runtime_adapter import local_preflight
            result = local_preflight()
            result["schema_receipt"] = schema_receipt()
            print(json.dumps(result, sort_keys=True, allow_nan=False), flush=True)
            return 2
        if args.json_file is None:
            raise ValueError("expected an explicit existing .json file")
        if args.json_file.suffix.lower() != ".json" or not args.json_file.is_file():
            raise ValueError("expected an explicit existing .json file")
        value = json.loads(
            args.json_file.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        if args.command in ("mock-replay", "merge-shards"):
            result = _replay_command(args, value)
            if args.output:
                _write_evidence(args.output, result)
            print(json.dumps(result, sort_keys=True, allow_nan=False), flush=True)
            execution = result.get("execution_status")
            if "evidence" in result:
                execution = result["evidence"]["execution_status"]
            return {"COMPLETE": 0, "FAILED": 1}.get(execution, 2)
        if args.command in ("identity", "echo", "stage-b"):
            if __package__:
                from ._pipeline_qualification.echo import score_echo, validate_stage_b
                from ._pipeline_qualification.identity import score_identity
            else:
                from _pipeline_qualification.echo import score_echo, validate_stage_b
                from _pipeline_qualification.identity import score_identity
            if not isinstance(value, dict):
                raise ValueError("expected a JSON object")
            if args.command == "stage-b":
                result = validate_stage_b(
                    value.get("expected", {}),
                    value.get("receipts"),
                    boundary=value.get("boundary", "matching"),
                )
            else:
                result = (score_identity if args.command == "identity" else score_echo)(
                    value
                )
            result["schema_receipt"] = schema_receipt()
            if args.output:
                _write_evidence(args.output, result)
            print(json.dumps(result, sort_keys=True, allow_nan=False), flush=True)
            return 0 if result.get("harness_stage_a_status") == "COMPLETE" else 2
        result = score_corpus(value)
        if args.command == "validate" and result["status"] != "UNQUALIFIED":
            result = {
                "status": "VALID_SCHEMA",
                "evidence_boundary": "supplied JSON only",
            }
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
    ) as exc:
        result = {"status": "UNQUALIFIED", "reason": str(exc)}
    except SystemExit as exc:
        if exc.code == 0:
            return 0
        result = {"status": "UNQUALIFIED", "reason": "invalid CLI arguments"}
    result["schema_receipt"] = schema_receipt()
    print(json.dumps(result, sort_keys=True, allow_nan=False), flush=True)
    return 2 if result["status"] == "UNQUALIFIED" else 0


if __name__ == "__main__":
    sys.exit(main())
