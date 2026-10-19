"""The cached speaker journal read equals a plain text-mode read, with flat work."""

from __future__ import annotations

import copy
import json
import random

import pytest

import scarecrow.live_speaker_journal_reads as journal_reads
import scarecrow.live_speaker_labels as labels
from scarecrow.live_speaker_labels import JOURNAL_FILENAME, read_ops, validate_op


@pytest.fixture(autouse=True)
def _empty_cache():
    journal_reads._CACHE.clear()
    yield
    journal_reads._CACHE.clear()


def _plain_read(session_dir):
    """``read_ops`` before the cache (2794bf0d), verbatim."""
    path = session_dir / JOURNAL_FILENAME
    if not path.exists():
        return [], 0
    valid_ops, skipped = [], 0
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                    if isinstance(raw, dict):
                        valid_ops.append(validate_op(raw))
                    else:
                        skipped += 1
                except Exception:
                    skipped += 1
    except OSError:
        return [], 0
    return valid_ops, skipped


def _same(session_dir):
    try:
        expected = _plain_read(session_dir)
    except Exception as exc:
        with pytest.raises(type(exc)):
            read_ops(session_dir)
        return None
    assert read_ops(session_dir) == expected
    return expected


def _op(rng, i) -> bytes:
    roll = rng.random()
    if roll < 0.04:
        return b"not json\n"
    if roll < 0.06:
        return b"[1, 2]\n"
    if roll < 0.08:
        return b'{"op": "detect"}\n'  # fails validation
    if roll < 0.10:
        return b"   \n"
    op = {
        "op": "detect",
        "op_id": f"o{i}",
        "ts": float(i),
        "entry_id": f"line_{i}",
        "speaker_id": f"ls:{rng.randrange(1, 4)}",
        "confidence": 0.9,
    }
    if rng.random() < 0.05:
        op["name"] = "Zoë"
    ending = rng.choice([b"\n"] * 8 + [b"\r\n", b"\r"])
    return json.dumps(op, ensure_ascii=False).encode() + ending


def test_random_appends_read_like_a_plain_read(tmp_path):
    rng = random.Random(5)
    path = tmp_path / JOURNAL_FILENAME
    torn = b""
    for step in range(1_500):
        chunk = torn + _op(rng, step)
        torn = b""
        if step % 53 == 7:
            chunk, torn = chunk[: len(chunk) // 2], chunk[len(chunk) // 2 :]
        with path.open("ab") as handle:
            handle.write(chunk)
        if step % 311 == 310:
            data = path.read_bytes()
            path.write_bytes(data[: data.rindex(b"\n", 0, len(data) // 2) + 1])
        if step == 700:
            path.unlink()
        if step == 900:
            with path.open("ab") as handle:
                handle.write(b"\xff\xfe broken utf-8\n")
        if step == 905:
            data = path.read_bytes()
            path.write_bytes(data.replace(b"\xff\xfe broken utf-8\n", b""))
        _same(tmp_path)
    assert len(_same(tmp_path)[0]) > 300


def test_returned_ops_cannot_change_the_cache(tmp_path):
    """Reads share read-only ops (no per-read copy); editing one is refused."""
    (tmp_path / JOURNAL_FILENAME).write_bytes(_op(random.Random(1), 1).rstrip() + b"\n")
    ops, _ = read_ops(tmp_path)
    with pytest.raises(TypeError):
        ops[0]["speaker_id"] = "ls:99"
    with pytest.raises(TypeError):
        ops[0].update(speaker_id="ls:99")
    edited = {**ops[0], "speaker_id": "ls:99"}
    assert copy.deepcopy(ops[0]) == dict(ops[0]) != edited
    ops.append({"op": "bogus"})
    again, _ = read_ops(tmp_path)
    assert again[0] is ops[0]
    assert read_ops(tmp_path) == _plain_read(tmp_path)


def test_appends_parse_only_the_new_lines(tmp_path, monkeypatch):
    """Validated ops per append are the same at 300, 1,200 and 2,400 ops."""
    validated = []
    monkeypatch.setattr(
        labels,
        "validate_op",
        lambda raw: (validated.append(1), validate_op(raw))[1],
    )
    path = tmp_path / JOURNAL_FILENAME
    work = {}
    for i in range(1, 2_401):
        op = {
            "op": "detect",
            "op_id": f"o{i}",
            "ts": float(i),
            "entry_id": f"line_{i}",
            "speaker_id": "ls:1",
            "confidence": 0.9,
        }
        with path.open("ab") as handle:
            handle.write(json.dumps(op).encode() + b"\n")
        validated.clear()
        ops, _ = read_ops(tmp_path)
        work[i] = len(validated)
        assert ops[-1]["op_id"] == f"o{i}"
    assert work[300] == work[1_200] == work[2_400] == 1
    assert read_ops(tmp_path) == _plain_read(tmp_path)
