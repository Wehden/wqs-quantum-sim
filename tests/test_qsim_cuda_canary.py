import json
import sqlite3
from threading import Event
import time
from types import SimpleNamespace

import httpx
import pytest

from qsim import qsim_cuda_canary as canary
from qsim.models import Submission
from tools.canary.qsim_api_timings import Study


def test_frozen_canary_accepts_api_metadata_but_rejects_changed_work():
    body = canary.fixture("26q")
    canary.verify_fixture(json.loads(Submission.model_validate(body).model_dump_json()))
    canary.verify_fixture({**body, "name": "canary", "seed": 42, "shots": 1000})
    for changed in (
        {**body, "bit_order": "little"},
        {**body, "circuit": body["circuit"] + "h q[0];"},
        {**body, "bitstrings": body["bitstrings"][::-1]},
        {**body, "backend": "cpu"},
        {**body, "bindings": {"x": 1.0}},
    ):
        with pytest.raises(ValueError, match="frozen"):
            canary.verify_fixture(changed)


def test_canary_rejects_mismatched_work_before_driver_or_limits(tmp_path, monkeypatch):
    def must_not_run(*args, **kwargs):
        pytest.fail("Rejected request reached device or resource initialization")

    monkeypatch.setattr(canary.resource, "setrlimit", must_not_run)
    source = tmp_path / "input.json"
    source.write_text(json.dumps({"engine": "qsim", "input_format": "qasm3"}))
    with pytest.raises(ValueError, match="frozen"):
        canary.simulate(source, tmp_path / "result.json", "cuda")


@pytest.mark.parametrize("arm", ["cuda", "cpu"])
def test_canary_rlimits_omit_rlimit_as_only_on_cuda_arm(tmp_path, monkeypatch, arm):
    import resource

    limits = []
    monkeypatch.setattr(canary.resource, "setrlimit", lambda kind, value: limits.append((kind, value)))

    def fake_simulate_qsim(request, output, *, simulator_factory=None):
        output.write_text(json.dumps({"status": "SUCCEEDED", "summary": {}, "artifact": "e30="}))

    monkeypatch.setattr(canary, "simulate_qsim", fake_simulate_qsim)
    source = tmp_path / "input.json"
    output = tmp_path / "result.json"
    source.write_text(json.dumps(canary.fixture("bit-order")))
    canary.simulate(source, output, arm)

    by_kind = dict(limits)
    assert by_kind[resource.RLIMIT_FSIZE] == (12 * 1024**2, 12 * 1024**2)
    assert by_kind[resource.RLIMIT_CORE] == (0, 0)
    if arm == "cuda":
        assert resource.RLIMIT_AS not in by_kind
    else:
        assert by_kind[resource.RLIMIT_AS] == (3 * canary.GIB, 3 * canary.GIB)


def test_cuda_memory_peak_uses_live_allocations_in_timestamp_order():
    event = canary.AllocationEvent
    assert canary.peak_allocated_bytes([
        event(5, 10, 0, 1, 1),
        event(3, 10, 700, 2, 0),
        event(1, 10, 400, 1, 0),
        event(2, 20, 300, 1, 0),
        event(4, 20, 0, 1, 1),
        event(6, 10, 900, 1, 0),
    ]) == 1600


def test_missing_or_incomplete_cuda_memory_trace_is_unknown():
    event = canary.AllocationEvent
    for events in ([], [event(1, 10, 0, 1, 1)], [event(0, 10, 400, 1, 0)]):
        assert canary.peak_allocated_bytes(events) is None
    assert canary.finish_vram_trace(None) is None


def test_timing_dispatch_defers_second_job_while_worker_is_occupied():
    request = json.dumps(canary.fixture("24q"))
    row = {"cleaned": 0, "status": "QUEUED", "cluster": None, "request": request}
    advanced = []
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "CREATE TABLE worker_pool("
            "cluster TEXT, job_id TEXT, released REAL, retired INTEGER, image TEXT)"
        )
        db.execute("INSERT INTO worker_pool VALUES('worker-one','first',NULL,0,'image')")
        study = Study.__new__(Study)
        study.row = lambda _job: row
        study.owned = {"worker-one"}
        study.settings = SimpleNamespace(WORKER_IMAGE="image")
        study.store = SimpleNamespace(connect=lambda: db)
        study.controller = SimpleNamespace(
            cluster_name=lambda job: "worker-" + job,
            advance=lambda driver, job_row: advanced.append((driver, job_row)),
        )

        assert study.advance("second", "driver") is False
        assert advanced == []

        db.execute("UPDATE worker_pool SET job_id=NULL,released=?", (time.time(),))
        assert study.advance("second", "driver") is True
        assert advanced == [("driver", row)]


def test_timing_sse_recovers_from_read_inactivity_after_last_complete_event():
    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'id: 1\ndata: {"status":"QUEUED"}\n\nid: 2\n'
            raise httpx.ReadTimeout("idle stream")

    def reply(request):
        assert request.extensions["timeout"]["read"] == 30
        if request.headers["Last-Event-ID"] == "0":
            return httpx.Response(200, stream=InterruptedStream())
        assert request.headers["Last-Event-ID"] == "1"
        return httpx.Response(200, content=b'id: 2\ndata: {"status":"SUCCEEDED"}\n\n')

    study = Study.__new__(Study)
    stopped = Event()
    with httpx.Client(base_url="http://timing.example", transport=httpx.MockTransport(reply)) as api:
        study.api = api
        first, = study.event_frames("job", 0, stopped)
        assert first == (1, {"status": "QUEUED"})
        assert list(study.event_frames("job", first[0], stopped)) == [(2, {"status": "SUCCEEDED"})]
