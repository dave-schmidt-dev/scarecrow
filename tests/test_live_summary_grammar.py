"""llama.cpp must accept every grammar the live summary child is sent.

A grammar llama.cpp rejects becomes a NULL sampler, and llama-cpp-python's
``create_chat_completion`` then crashes the child (exit -11). The hermetic tests
pin the child's precheck with fakes; the host tests load only the configured
GGUF's vocab and run the same precheck on every production schema and grammar.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import types
import warnings

import pytest

from scarecrow import live_summary_child
from scarecrow.agenda_coverage import output_schema as agenda_output_schema
from scarecrow.live_summary_child import _child_main, grammar_accepted
from scarecrow.live_summary_context import OVERVIEW_REWRITE_CHARS
from scarecrow.live_summary_requests import context_rebase_schema, output_schema

STRUCTURAL = ("structural", "generation grammar construction failed")


class _FakeGrammar:
    def __init__(self, text: str) -> None:
        self._grammar = text
        self._root = "root"

    @classmethod
    def from_string(cls, text, verbose=True):
        return cls(text)

    @classmethod
    def from_json_schema(cls, schema, verbose=True):
        return cls(f"schema {schema}")


class _FakeModel:
    def __init__(self, *args, **kwargs) -> None:
        self._model = types.SimpleNamespace(vocab="vocab")
        self.completions = []

    def create_chat_completion(self, **kwargs):
        self.completions.append(kwargs)
        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}


class _FakeLib(types.ModuleType):
    """Stands in for ``llama_cpp``; ``sampler`` is what native init returns."""

    def __init__(self, sampler) -> None:
        super().__init__("llama_cpp")
        self.sampler, self.inits, self.freed, self.models = sampler, [], [], []
        self.LlamaGrammar = _FakeGrammar

    def Llama(self, *args, **kwargs):  # noqa: N802 - mirrors llama_cpp.Llama
        self.models.append(_FakeModel())
        return self.models[-1]

    def llama_sampler_init_grammar(self, vocab, text, root):
        self.inits.append((vocab, text, root))
        return self.sampler

    def llama_sampler_free(self, sampler):
        self.freed.append(sampler)


class _FakeConn:
    def __init__(self, *messages) -> None:
        self.inbox, self.sent = list(messages), []

    def recv(self):
        if not self.inbox:
            raise EOFError
        return self.inbox.pop(0)

    def send(self, message) -> None:
        self.sent.append(message)


def test_null_sampler_means_rejected_and_nothing_is_freed() -> None:
    lib = _FakeLib(None)
    assert not grammar_accepted(lib, _FakeModel(), _FakeGrammar("root ::= x"))
    assert lib.inits == [("vocab", b"root ::= x", b"root")]
    assert lib.freed == []


def test_accepted_sampler_is_freed() -> None:
    pointer = object()
    lib = _FakeLib(pointer)
    assert grammar_accepted(lib, _FakeModel(), _FakeGrammar("root ::= x"))
    assert lib.freed == [pointer]


def test_missing_private_attributes_skip_the_precheck() -> None:
    lib = _FakeLib(None)
    assert grammar_accepted(lib, object(), _FakeGrammar("root ::= x"))
    assert grammar_accepted(types.SimpleNamespace(), _FakeModel(), _FakeGrammar("x"))
    assert lib.inits == []


def test_missing_private_attributes_warn_once_per_process(caplog) -> None:
    """A llama-cpp-python bump that drops ``_model`` must not fail open silently."""
    live_summary_child._warn_precheck_unavailable.cache_clear()
    lib = _FakeLib(None)
    with caplog.at_level(logging.WARNING, logger=live_summary_child.__name__):
        assert grammar_accepted(lib, object(), _FakeGrammar("root ::= x"))
        assert grammar_accepted(lib, object(), _FakeGrammar("root ::= y"))
    logged = [
        record
        for record in caplog.records
        if record.name == live_summary_child.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(logged) == 1
    assert "grammar precheck" in logged[0].getMessage()
    assert lib.inits == []


def _serve(monkeypatch, sampler, *messages):
    lib = _FakeLib(sampler)
    monkeypatch.setitem(sys.modules, "llama_cpp", lib)
    # The child renices itself and silences warnings; keep the test process intact.
    monkeypatch.setattr(os, "nice", lambda _: 0)
    monkeypatch.setattr(warnings, "filterwarnings", lambda *a, **k: None)
    conn = _FakeConn(*messages)
    _child_main(conn, "model.gguf")
    return conn.sent, lib


_REQUESTS = [
    ("generate", "s", "u", {"schema": output_schema(), "max_tokens": 64}),
    ("generate", "s", "u", {"schema": {}, "kind": "format", "grammar": "root ::= x"}),
    ("generate", "s", "u"),
]


@pytest.mark.parametrize("message", _REQUESTS, ids=["schema", "format", "legacy"])
def test_rejected_grammar_replies_structural_and_never_generates(
    monkeypatch, message
) -> None:
    """Regression: a NULL grammar sampler reached generation and crashed the child."""
    sent, lib = _serve(monkeypatch, None, message)
    assert sent == [("ready",), STRUCTURAL]
    assert lib.models[0].completions == []


@pytest.mark.parametrize("message", _REQUESTS, ids=["schema", "format", "legacy"])
def test_accepted_grammar_generates_after_freeing_the_probe(
    monkeypatch, message
) -> None:
    pointer = object()
    sent, lib = _serve(monkeypatch, pointer, message)
    assert sent == [("ready",), ("ok", "{}", {"finish_reason": "stop"})]
    assert lib.freed == [pointer]
    assert len(lib.models[0].completions) == 1


def _configured_gguf():
    try:
        from scarecrow.config import Config

        path = Config().LIVE_SUMMARY_GGUF
    except Exception:
        return None
    return path if path.is_file() else None


host_only = pytest.mark.skipif(
    not os.environ.get("SCARECROW_HOST_TESTS") or _configured_gguf() is None,
    reason="host-only: needs SCARECROW_HOST_TESTS and the configured summary GGUF",
)


@pytest.fixture(scope="module")
def vocab_model():
    from llama_cpp import Llama

    return Llama(model_path=str(_configured_gguf()), vocab_only=True, verbose=False)


def _accepted(model, *, schema=None, gbnf=None) -> bool:
    import llama_cpp
    from llama_cpp import LlamaGrammar

    if gbnf is not None:
        grammar = LlamaGrammar.from_string(gbnf, verbose=False)
    else:
        grammar = LlamaGrammar.from_json_schema(json.dumps(schema), verbose=False)
    return grammar_accepted(llama_cpp, model, grammar)


def _largest_format_grammar() -> str:
    from scarecrow.live_transcript_format import MAX_WINDOW_TOKENS, exact_grammar

    sample = ["we'll", "ship", "3.5%", "café", '"(done)."', "Tuesday,", "-2", "ok?"]
    tokens = [sample[i % len(sample)] for i in range(MAX_WINDOW_TOKENS)]
    return exact_grammar(" ".join(tokens))


# Every schema or grammar LiveSummaryScheduler and the transcript formatter send.
_PRODUCTION = {
    "summary": lambda: {"schema": output_schema()},
    "annotation": lambda: {"schema": output_schema(annotation=True)},
    "rebase_overview": lambda: {
        "schema": context_rebase_schema(
            include_overview=True, overview_max_chars=OVERVIEW_REWRITE_CHARS
        )
    },
    "rebase_items": lambda: {
        "schema": context_rebase_schema(
            include_overview=False, overview_max_chars=OVERVIEW_REWRITE_CHARS
        )
    },
    "format": lambda: {"gbnf": _largest_format_grammar()},
    "agenda": lambda: {"schema": agenda_output_schema()},
}


@host_only
@pytest.mark.parametrize("name", sorted(_PRODUCTION))
def test_host_llama_cpp_accepts_every_production_grammar(vocab_model, name) -> None:
    assert _accepted(vocab_model, **_PRODUCTION[name]())


@host_only
def test_host_precheck_rejects_the_old_overview_cap(vocab_model) -> None:
    """The 2 KiB overview cap that crashed the child is caught by the precheck."""
    for cap, expected in ((2048, False), (OVERVIEW_REWRITE_CHARS, True)):
        schema = context_rebase_schema(include_overview=True, overview_max_chars=cap)
        assert _accepted(vocab_model, schema=schema) is expected, cap
