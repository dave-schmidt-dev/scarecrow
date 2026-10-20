"""Owner summary generation runs in a killable child bounded by a timeout."""

import json
import multiprocessing
import signal
import threading
import time

from scarecrow.archive_model_worker import ChildGgufBackend, _archive_child
from scarecrow.live_summary_child import SpawnedChild
from scarecrow.summarizer.generation import generate_summary_version
from scarecrow.summarizer.requests import RequestJournal
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic
from tests.test_summary_versions import admit


def hung_model(conn, _path):
    """Load "succeeds", then the model never answers and ignores SIGTERM."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    conn.send(("ready",))
    time.sleep(30)


class ChildOwner(ExistingOwner):
    """The synthetic existing owner, backed by the production child adapter."""

    def __init__(self, factory, timeout):
        super().__init__(llm=None)
        self.factory = factory
        self.timeout = timeout

    def create_backend(self, job, ctx_size):
        return ChildGgufBackend(
            job, ctx_size, timeout=self.timeout, child_factory=self.factory
        )


class ThreadChild:
    """Serve the real child target on a thread over a pipe, for journal evidence."""

    def __init__(self, job, ctx_size):
        self.conn, child_conn = multiprocessing.Pipe()
        self.thread = threading.Thread(
            target=_archive_child,
            args=(child_conn, "", job.to_payload(), ctx_size),
            daemon=True,
        )
        self.thread.start()

    def generate(self, system, user, *, timeout, options):
        self.conn.send(("generate", system, user, options))
        while (reply := self.conn.recv()) == ("ready",):
            pass
        assert reply[0] == "ok", reply
        return reply[1]

    def terminate_and_reap(self, timeout):
        self.conn.send(("stop",))
        self.thread.join(timeout)
        return not self.thread.is_alive()


def test_hung_summary_model_times_out_reaps_child_and_journals_failure(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit(store, job)
    children, progress = [], []

    def factory(*_args):
        children.append(SpawnedChild("synthetic", target=hung_model))
        return children[-1]

    started = time.monotonic()
    try:
        outcome = generate_summary_version(
            store,
            admission,
            owner=ChildOwner(factory, timeout=1.0),
            progress=progress.append,
        )
        elapsed = time.monotonic() - started
    finally:
        for child in children:
            child.terminate_and_reap(1)
    assert outcome.code == "generation_timeout"
    assert outcome.version is None
    # The 1 s call bound plus a SIGKILL reap of a child ignoring SIGTERM.
    assert elapsed < 8
    assert len(children) == 1
    assert children[0]._proc.exitcode is not None
    assert not children[0]._proc.is_alive()
    assert "Summary model timed out; generation stopped" in progress
    records = RequestJournal(session / "summary_requests/v1.jsonl").read()
    assert records[-1]["kind"] == "failed"
    assert records[-1]["code"] == "generation_timeout"


def test_child_writes_exact_completion_records_into_parent_journal(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    admission = admit(store, job)
    # The production child advertises structured output, so its fake must
    # answer the admitted grammar rather than the ordinary Markdown branch.
    llm = FakeCompletion(
        outputs=[
            json.dumps(
                {
                    "items": [
                        {
                            "id": "fact",
                            "kind": "claim",
                            "section": "summary",
                            "text": "Synthetic summary.",
                            "owner": None,
                            "done": False,
                            "refs": [
                                {
                                    "source_id": "src-0",
                                    "start": 0,
                                    "end": 11,
                                    "quote": "raw fixture",
                                }
                            ],
                        }
                    ]
                }
            )
        ]
    )
    monkeypatch.setattr("scarecrow.summarizer.backends._load_model", lambda *_a: llm)
    monkeypatch.setattr("os.nice", lambda _n: 0)
    outcome = generate_summary_version(
        store, admission, owner=ChildOwner(ThreadChild, timeout=5.0)
    )
    assert outcome.code == "ok", outcome
    records = RequestJournal(session / "summary_requests/v1.jsonl").read()
    kinds = [record["kind"] for record in records]
    assert kinds[:5] == [
        "admitted",
        "citation_mode",
        "owner_request",
        "request",
        "call_completed",
    ]
    assert records[1]["mode"] == "structured"
    request = next(r for r in records if r["kind"] == "request")["request"]
    assert request["phase"] == "initial"
    assert request["asset_path"] == job.selection.asset.path
    assert request["identity"]["admission_digest"] == admission.sha256
    assert [request["kwargs"]] == llm.calls
    assert request["kwargs"]["response_format"] == {
        "type": "json_object",
        "schema": admission.to_dict()["rich_transcript"]["schema"],
    }
    # Publication cites the exact GGUF calls, not only the owner invocation.
    assert outcome.version.manifest["provenance"]["request_digest"]
