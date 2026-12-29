import base64
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from tools.ci import image_dispatch as lane

SHA, CHILD = "a" * 40, "c" * 40
LABEL = "wqs-image-" + "f" * 32
APPROVAL = hashlib.sha256(b"workflow").hexdigest()
STATUS = {
    "schema": 1,
    "state": "ready",
    "runner_id": 42,
    "label": LABEL,
    "observed_at": 1000,
    "dispatch_before": 1100,
    "retired_runner_ids": [],
}
REPO = {"id": 1414855741}
BOT = {"id": 41898282, "login": "github-actions[bot]"}


def fixture(monkeypatch):
    monkeypatch.setenv("WQS_DOCKER_PARENT_SHA256", APPROVAL)
    monkeypatch.setenv("WQS_DOCKER_DISPATCH_SHA", CHILD)
    monkeypatch.setenv("WQS_LOCAL_CI_ENABLED", "true")
    monkeypatch.setenv("WQS_DOCKER_CI_ENABLED", "true")
    monkeypatch.setenv("WQS_DOCKER_CI_STATUS", json.dumps(STATUS))
    monkeypatch.setattr(lane.time, "time", lambda: 1000)
    identity = lane.Attempt(1, 2, SHA, 42, LABEL, CHILD)
    parent = {
        "id": 1,
        "event": "pull_request",
        "repository": REPO,
        "head_repository": REPO,
        "head_sha": "b" * 40,
        "workflow_id": 111,
        "run_attempt": 2,
        "status": "in_progress",
        "path": lane.WORKFLOW,
        "actor": {"id": 2, "login": "Karl"},
        "triggering_actor": {"id": 3, "login": "Karl"},
        "run_started_at": "2026-12-21T01:00:00Z",
        "pull_requests": [{"number": 3, "head": {"repo": REPO, "sha": "b" * 40}}],
    }
    child = dict(
        parent,
        id=5,
        event="workflow_dispatch",
        actor=BOT,
        triggering_actor=BOT,
        head_sha=CHILD,
        head_branch=lane.BRANCH,
        run_attempt=1,
        display_title=identity.title(),
    )
    controller = {
        "steps": [
            {
                "name": "Publish image dispatch identity",
                "status": "completed",
                "conclusion": "success",
            }
        ],
        "id": 8,
        "name": lane.CONTROLLER,
        "status": "in_progress",
        "runner_id": 200,
        "runner_group_name": "GitHub Actions",
        "labels": ["ubuntu-24.04"],
        "run_id": 1,
        "run_attempt": 2,
    }
    data = {
        "/actions/runs/1": parent,
        "/actions/runs/5": child,
        "/actions/runs/1/attempts/2/jobs": {"total_count": 1, "jobs": [controller]},
        "/git/commits/" + SHA: {
            "parents": [{"sha": "d" * 40}, {"sha": "b" * 40}],
            "tree": {"sha": "e" * 40},
        },
        "/git/ref/pull/3/merge": {"object": {"sha": SHA}},
        "/actions/workflows/ci.yml/runs": {"total_count": 1, "workflow_runs": [child]},
    }
    for sha in [SHA, "b" * 40]:
        data["/contents/" + lane.WORKFLOW + "?ref=" + sha] = {
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(b"workflow").decode(),
            "path": lane.WORKFLOW,
        }
    data["/actions/runs/1/artifacts"] = {
        "total_count": 1,
        "artifacts": [{"id": 55, "name": "image-submitted-1-2", "proof": identity.marker(5)}],
    }
    from tools.ci import image_artifacts

    def marker_download(api, item, run, sha, expected, path):
        (path / "image-submitted.json").write_text(json.dumps(item["proof"]))

    monkeypatch.setattr(image_artifacts, "download", marker_download)
    return identity, data


def fake(data):
    def api(method, path, body=None):
        assert method == "GET"
        return data[path if path.startswith("/contents/") else path.split("?")[0]]

    return api


def test_valid_child(monkeypatch):
    attempt, data = fixture(monkeypatch)
    assert lane.authorize(fake(data), attempt, 5)["head_sha"] == "b" * 40


@pytest.mark.parametrize(
    "change",
    [
        "fork",
        "manual",
        "replay",
        "other_bot",
        "stale",
        "duplicate",
        "controller",
        "inactive",
        "wrong_marker",
        "other_generation",
        "collision",
        "unapproved",
        "malformed",
        "tampered_checkout",
        "tampered_head",
        "unavailable",
        "changed_merge",
        "slot",
    ],
)
def test_forged_child(monkeypatch, change):
    attempt, data = fixture(monkeypatch)
    parent, child = data["/actions/runs/1"], data["/actions/runs/5"]
    if change == "wrong_marker":
        data["/actions/runs/1/artifacts"]["artifacts"][0]["proof"]["child"] = 999
    if change == "collision":
        data["/actions/runs/1/attempts/2/jobs"]["jobs"][0]["steps"][0]["conclusion"] = "failure"
    if change == "other_generation":
        sibling = dict(
            child,
            id=99,
            display_title=attempt.title().replace("-42", "-111").replace(SHA, "e" * 40),
        )
        data["/actions/workflows/ci.yml/runs"].update(total_count=2, workflow_runs=[child, sibling])
    if change == "fork":
        parent["head_repository"] = {"id": 3}
    if change == "manual":
        child["actor"] = parent["actor"]
    if change == "replay":
        child["run_attempt"] = 2
    if change == "other_bot":
        child["triggering_actor"] = parent["actor"]
    if change == "stale":
        child["head_sha"] = SHA
    if change == "duplicate":
        data["/actions/workflows/ci.yml/runs"].update(total_count=2, workflow_runs=[child, dict(child, id=8)])
    if change == "controller":
        data["/actions/runs/1/attempts/2/jobs"]["jobs"][0]["runner_group_name"] = "other"
    if change == "inactive":
        parent["status"] = "completed"
    if change == "unapproved":
        monkeypatch.delenv("WQS_DOCKER_PARENT_SHA256")
    if change == "malformed":
        monkeypatch.setenv("WQS_DOCKER_PARENT_SHA256", APPROVAL.upper())
    if change.startswith("tampered") or change == "unavailable":
        path = "/contents/" + lane.WORKFLOW + "?ref=" + ("b" * 40 if change == "tampered_head" else SHA)
        data[path] = (
            {} if change == "unavailable" else dict(data[path], content=base64.b64encode(b"workflow\n").decode())
        )
    if change == "changed_merge":
        data["/git/ref/pull/3/merge"]["object"]["sha"] = "f" * 40
        data["/git/commits/" + "f" * 40] = dict(data["/git/commits/" + SHA], tree={"sha": "f" * 40})
    if change == "slot":
        monkeypatch.setenv("WQS_DOCKER_CI_STATUS", json.dumps(dict(STATUS, runner_id=1)))
    with pytest.raises(ValueError):
        lane.authorize(fake(data), attempt, 5)


def test_parent_pins_all_write_and_transfer_code():
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text())
    jobs = workflow["jobs"]
    pins = {
        "attempt": "b1e3e7fa184de2630a5fc0e4d122dcc54773f39a",
        "image-attempt": "23623358d3658d341ed5369d332d96a2cfc44248",
    }
    assert {name for name, job in jobs.items() if job.get("permissions", {}).get("actions") == "write"} == set(
        pins
    )
    for name, pin in pins.items():
        job = jobs[name]
        assert job["runs-on"] == "ubuntu-24.04"
        assert job["steps"][0]["with"] == {"ref": pin, "persist-credentials": False}
        assert job["steps"][-1]["if"] == "always()" and "--cleanup" in job["steps"][-1]["run"]
    assert jobs["image-transfer"]["steps"][0]["with"]["ref"] == pins["image-attempt"]
    assert jobs["image-attempt"]["env"]["PIN"] == pins["image-attempt"]
    assert jobs["image-transfer"]["env"]["PIN"] == pins["image-attempt"]
    assert jobs["image-transfer"]["timeout-minutes"] == 15
    assert "reader" not in jobs and jobs["image-transfer"]["permissions"]["actions"] == "read"
    assert "wqs-image-ci" not in Path(".github/workflows/ci.yml").read_text()


@pytest.mark.parametrize(
    "age,cutoff,accepted",
    [
        (-16, 20, False),
        (-15, 20, True),
        (120, 1, True),
        (121, 1, False),
        (30, 0, False),
        (30, -1, False),
    ],
)
def test_slot_age_and_dispatch_cutoff(monkeypatch, age, cutoff, accepted):
    attempt, _ = fixture(monkeypatch)
    monkeypatch.setenv(
        "WQS_DOCKER_CI_STATUS",
        json.dumps(dict(STATUS, observed_at=1000 - age, dispatch_before=1000 + cutoff)),
    )
    if accepted:
        assert attempt.check_slot()["runner_id"] == 42
    else:
        with pytest.raises(ValueError):
            attempt.check_slot()


def test_age_advances_before_only_post(tmp_path, monkeypatch):
    from tools.ci import image_controller as control

    attempt, _ = fixture(monkeypatch)
    attempt.check_slot()
    monkeypatch.setattr(lane.time, "time", lambda: 1100)
    assert control.submit(fake({}), attempt, {}, tmp_path / "intent") is None


def test_missing_or_duplicate_job_inventory(monkeypatch):
    attempt, data = fixture(monkeypatch)
    data["/actions/runs/1/attempts/2/jobs"]["total_count"] = 2
    with pytest.raises(ValueError):
        lane.authorize(fake(data), attempt, 5)


def test_assignment_expiry_races(monkeypatch):
    from tools.ci import image_controller as control

    attempt, data = fixture(monkeypatch)
    child = data["/actions/runs/5"]
    check = dict(
        data["/actions/runs/1/attempts/2/jobs"]["jobs"][0],
        run_id=5,
        run_attempt=1,
        status="completed",
        name=lane.VALIDATOR,
        conclusion="success",
    )
    image = dict(
        check,
        id=100,
        name=lane.IMAGE,
        runner_id=0,
        runner_name="",
        steps=[],
        conclusion="cancelled",
    )
    data["/actions/runs/5/attempts/1/jobs"] = {"total_count": 2, "jobs": [check, image]}
    monkeypatch.setattr(lane.time, "monotonic", lambda: 125)

    def expire(accepted=True):
        monkeypatch.setattr(
            control,
            "cancel",
            lambda *a: (
                dict(child, status="completed", conclusion="cancelled"),
                accepted,
            ),
        )
        return control.monitor(fake(data), attempt, data["/actions/runs/1"], 5, 0)

    assert expire() == "unassigned expiry"
    image.update(runner_id=None, runner_name=None)
    assert expire() == "unassigned expiry"
    image.pop("runner_id")
    with pytest.raises(ValueError):
        expire()
    image["runner_id"] = None
    with pytest.raises(ValueError):
        expire(False)
    image["steps"] = [{"name": "checkout"}]
    with pytest.raises(ValueError):
        expire()
    child.update(status="completed", conclusion="cancelled")
    with pytest.raises(ValueError):
        expire()
    image.update(
        runner_id=42,
        runner_name=LABEL,
        runner_group_name="wqs-image-ci",
        labels=[LABEL],
        conclusion="failure",
    )
    assert expire()[1]["conclusion"] == "failure"
    child["conclusion"] = image["conclusion"] = "success"
    assert expire()[1]["conclusion"] == "success"


@pytest.mark.parametrize("member", ["../api.tar", "/api.tar", "x/api.tar", "link", "duplicate"])
def test_untrusted_archive_members(tmp_path, member):
    import io
    import zipfile

    from tools.ci.image_artifacts import unpack

    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        info = zipfile.ZipInfo("api.tar" if member in ("link", "duplicate") else member)
        if member == "link":
            info.external_attr = 0o120777 << 16
        archive.writestr(info, b"payload")
        if member == "duplicate":
            with pytest.warns(UserWarning):
                archive.writestr("api.tar", b"x")
    with pytest.raises(ValueError):
        unpack(raw, {"api.tar"}, tmp_path)


def test_tested_identity_and_native_proof(tmp_path):
    import xml.etree.ElementTree as ET

    import test_cd_release as release
    import test_physics_ci_contract as physics

    from tools.ci.image_artifacts import proof, verify_junit

    root = release.bundle(tmp_path, cuda=True)
    xml = tmp_path / "proof.xml"
    ET.ElementTree(physics.receipt()).write(xml)
    verify_junit(xml, physics.IMAGE_ID)
    tested = proof(root, xml, SHA, True, {"child": 5})
    record = root / "worker.json"
    record.write_text(json.dumps(dict(json.loads(record.read_text()), image_id=physics.IMAGE_ID)))
    assert proof(root, xml, SHA, True, {"child": 5}) != tested
    assert proof(root, xml, SHA, True, {"child": 6})["producer"] != tested["producer"]
    (root / "api.tar").write_bytes(b"rebuilt")
    with pytest.raises(ValueError):
        proof(root, xml, SHA, True, {"child": 5})


@pytest.mark.parametrize("invalid", ["age", "cutoff", "approval", "digest", "unknown", "busy", "offline"])
def test_no_post_for_ineligible_evidence(tmp_path, monkeypatch, invalid):
    from tools.ci import image_controller as control

    _, data = fixture(monkeypatch)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("PIN", CHILD)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    status = STATUS.copy()
    if invalid == "age":
        status["observed_at"] = 879
    if invalid == "cutoff":
        status["dispatch_before"] = 1000
    if invalid == "approval":
        monkeypatch.delenv("WQS_DOCKER_PARENT_SHA256")
    if invalid == "digest":
        data["/contents/" + lane.WORKFLOW + "?ref=" + SHA]["content"] = "eA=="
    if invalid in ("unknown", "busy", "offline"):
        status.update(state=invalid, runner_id=None, label=None, dispatch_before=None)
    monkeypatch.setenv("WQS_DOCKER_CI_STATUS", json.dumps(status))
    control.route(fake(data), tmp_path / "intent")
    assert "lane=hosted" in (tmp_path / "output").read_text()
    assert not (tmp_path / "intent").exists()


@pytest.mark.parametrize("wrong", ["digest", "run", "head", "expired", ""])
def test_artifact_by_id_and_digest(tmp_path, monkeypatch, wrong):
    import io
    import zipfile

    from tools.ci import image_artifacts as artifacts

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("receipt", b"original")
    raw = buffer.getvalue()
    item = {
        "id": 51,
        "workflow_run": {"id": 5, "head_sha": CHILD},
        "expired": False,
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "size_in_bytes": len(raw),
    }
    if wrong == "digest":
        item["digest"] = "sha256:" + "a" * 64
    if wrong == "run":
        item["workflow_run"]["id"] = 6
    if wrong == "head":
        item["workflow_run"]["head_sha"] = SHA
    if wrong == "expired":
        item["expired"] = True

    def download(request, timeout):
        assert request.full_url.endswith("/actions/artifacts/51/zip")
        assert "Authorization" not in request.headers
        return io.BytesIO(raw)

    api = lane.API(lane.REPO, "fixture")
    api.version = "2026-03-10"
    monkeypatch.setattr(artifacts.urllib.request, "urlopen", download)
    if wrong:
        with pytest.raises(ValueError):
            artifacts.download(api, item, 5, CHILD, {"receipt"}, tmp_path)
        assert not (tmp_path / "receipt").exists()
    else:
        artifacts.download(api, item, 5, CHILD, {"receipt"}, tmp_path)
        assert (tmp_path / "receipt").read_bytes() == b"original"


@pytest.mark.parametrize("event", ["pull_request", "push", "workflow_dispatch"])
def test_parent_retains_verified_bytes_only(tmp_path, monkeypatch, event):
    import shutil
    import xml.etree.ElementTree as ET

    import test_cd_release as release
    import test_physics_ci_contract as physics

    from tools.ci import image_artifacts as artifacts

    attempt, data = fixture(monkeypatch)
    source = tmp_path / "source"
    source.mkdir()
    release.bundle(source, cuda=True)
    worker = source / "worker.json"
    worker.write_text(json.dumps(dict(json.loads(worker.read_text()), image_id=physics.IMAGE_ID)))
    junit = source / artifacts.JUNIT
    ET.ElementTree(physics.receipt()).write(junit)
    parent = data["/actions/runs/1"]
    parent.update(event=event, head_branch="main")
    if event != "pull_request":
        parent["head_sha"] = SHA
    staging = event == "pull_request"
    producer = {
        "child": 5,
        "attempt": 1,
        "job": "image",
        "runner": 42,
        "parent": 1,
        "parent_attempt": 2,
        "head": parent["head_sha"],
        "event": event,
        "cuda": True,
    }
    inventory = artifacts.proof(source, junit, SHA, True, producer)
    (source / artifacts.INVENTORY).write_text(json.dumps(inventory))
    data["/actions/runs/5"].update(status="completed", conclusion="success")
    check = dict(
        data["/actions/runs/1/attempts/2/jobs"]["jobs"][0],
        name=lane.VALIDATOR,
        run_id=5,
        run_attempt=1,
        status="completed",
        conclusion="success",
    )
    image = dict(
        check,
        name=lane.IMAGE,
        id=222,
        runner_group_name="wqs-image-ci",
        runner_id=42,
        runner_name=LABEL,
        labels=[LABEL],
    )
    data["/actions/runs/5/attempts/1/jobs"] = {"total_count": 2, "jobs": [check, image]}
    data["/actions/runs/5/artifacts"] = {
        "total_count": 2,
        "artifacts": [{"id": 45, "name": "image-transfer-5-1"}, {"id": 46, "name": "physics-image-results-5-1"}],
    }

    def download(api, item, run, sha, expected, path):
        for name in expected:
            shutil.copyfile(source / name, path / name)

    monkeypatch.setattr(artifacts, "download", download)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.delenv("WQS_HELD_GPU_CANARY", raising=False)
    for directory in ("qsim", "tests"):
        (tmp_path / directory).symlink_to(Path.cwd() / directory)
    monkeypatch.chdir(tmp_path)
    name = "wqs-release-" + SHA if event == "push" else "wqs-ci-only-1-2"
    api = fake(data)
    artifacts.fetch(api, attempt, 5, 222)
    assert f"name={name}\nstaging={str(staging).lower()}" in (tmp_path / "output").read_text()
    items = [{"id": 61, "name": name}, {"id": 62, "name": "physics-image-results-1-2"}]
    if staging:
        items.append({"id": 63, "name": "wqs-cuda-staging-" + SHA})
    for item in items:
        item["digest"] = "sha256:" + "e" * 64
    data["/actions/runs/1/artifacts"] = {"total_count": len(items), "artifacts": items}
    monkeypatch.setenv("NAME", name)
    monkeypatch.setenv("ARCHIVE_ID", "61")
    monkeypatch.setenv("PHYSICS_ID", "62")
    monkeypatch.setenv("CUDA_ID", "63")
    monkeypatch.setenv("STAGING", str(staging).lower())
    artifacts.verify_parent(api, attempt)
    assert "verified=true" in (tmp_path / "output").read_text()
    (source / "api.tar").write_bytes(b"different")
    with pytest.raises(ValueError, match="Parent bytes changed"):
        artifacts.verify_parent(api, attempt)


def test_unconditional_four_target_capture_and_ci_packaging_contracts(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET

    import test_cd_release as release
    import test_physics_ci_contract as physics
    from tools.ci import image_artifacts as artifacts

    candidate = tmp_path / "candidate"
    (candidate / "build" / "release").mkdir(parents=True)
    (candidate / "test-results").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    release.bundle(candidate / "build" / "release", cuda=True)
    ET.ElementTree(physics.receipt()).write(candidate / "test-results" / artifacts.JUNIT)
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps({"inputs": {"runner": "42", "parent": "1", "attempt": "2"}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("CHECKOUT", SHA)
    monkeypatch.setenv("GITHUB_RUN_ID", "5")
    monkeypatch.setenv("GITHUB_JOB", "image")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("PARENT_HEAD", "b" * 40)
    monkeypatch.setenv("PARENT_EVENT", "pull_request")
    monkeypatch.delenv("WQS_HELD_GPU_CANARY", raising=False)
    monkeypatch.chdir(work)
    artifacts.capture()
    captured = json.loads((candidate / "build" / "release" / artifacts.INVENTORY).read_text())
    assert set(captured["tested"]) == {"api", "controller", "worker", "worker-qsim-cuda"}
    assert captured["producer"]["cuda"] is True

    # Missing worker-qsim-cuda fails capture unconditionally.
    (candidate / "build" / "release" / artifacts.INVENTORY).unlink()
    (candidate / "build" / "release" / "worker-qsim-cuda.json").unlink()
    (candidate / "build" / "release" / "worker-qsim-cuda.tar").unlink()
    with pytest.raises(ValueError, match="Unexpected release outputs"):
        artifacts.capture()

    repo = Path(__file__).resolve().parents[1]
    ci_text = (repo / ".github/workflows/ci.yml").read_text()
    assert "WQS_HELD_GPU_CANARY" not in ci_text
    dockerfile = (repo / "deploy/Dockerfile").read_text()
    assert 'CUDAARCHS="80-real;86-real;120-real"' in dockerfile
    assert "! printf '%s\\n' \"$targets\" | grep -q 'sm_70\\b'" in dockerfile
    assert "qsim/gpu_routing.py" in dockerfile
    check_release = (repo / "tools/ci/check-release.sh").read_text()
    assert "gpu-plan" not in check_release and "WQS_HELD_GPU_CANARY" not in check_release
    assert "worker._runtime_policy()" in check_release
    assert "(p.parent, q)" in check_release
    assert "pip check --python /opt/qsim-venv/bin/python" in check_release
    smoke = (repo / "tools/cd/image_smoke.py").read_text()
    assert "'cirq'" in smoke


@pytest.mark.parametrize("observed", [119, 120, 125])
@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled", "lost_assignment"])
def test_first_live_assignment_deadline(monkeypatch, observed, outcome):
    from tools.ci import image_controller as control

    attempt, data = fixture(monkeypatch)
    child = data["/actions/runs/5"]
    check = dict(
        data["/actions/runs/1/attempts/2/jobs"]["jobs"][0],
        run_id=5,
        run_attempt=1,
        status="completed",
        name=lane.VALIDATOR,
        conclusion="success",
    )
    image = dict(
        check,
        id=100,
        name=lane.IMAGE,
        runner_id=42,
        runner_name=LABEL,
        runner_group_name="wqs-image-ci",
        labels=[LABEL],
        status="in_progress",
        conclusion=None,
        steps=[],
    )
    data["/actions/runs/5/attempts/1/jobs"] = {"total_count": 2, "jobs": [check, image]}
    actions = []

    def complete(action):
        actions.append(action)
        if outcome == "lost_assignment":
            image.update(runner_id=None, runner_name=None)
        result = "cancelled" if outcome == "lost_assignment" else outcome
        child.update(status="completed", conclusion=result)
        image.update(status="completed", conclusion=result)
        return child, True

    monkeypatch.setattr(lane.time, "monotonic", lambda: observed)
    monkeypatch.setattr(lane.time, "sleep", lambda delay: complete("wait"))
    monkeypatch.setattr(control, "cancel", lambda *args: complete("cancel"))
    monkeypatch.setattr(control, "note", lambda text: None)
    args = fake(data), attempt, data["/actions/runs/1"], 5, 0
    if outcome == "lost_assignment":
        with pytest.raises(ValueError, match="Cannot prove unassigned"):
            control.monitor(*args)
    else:
        run, final = control.monitor(*args)
        assert run["conclusion"] == final["conclusion"] == outcome
        assert final["runner_id"] == 42
    assert actions == ["wait" if observed < 120 else "cancel"]


@pytest.mark.parametrize("run_id", [1, 5])
def test_active_run_waits_for_same_attempt_without_dispatch(monkeypatch, run_id):
    a, data = fixture(monkeypatch)
    delays = []
    monkeypatch.setattr(lane.time, "sleep", delays.append)

    def delayed(method, path, body=None):
        result = fake(data)(method, path, body)
        if path == f"/actions/runs/{run_id}" and not delays:
            return dict(result, status="queued")
        return result

    assert lane.authorize(delayed, a, 5)["id"] == 1
    assert delays == [2]


@pytest.mark.parametrize("change", [
    {"status": "completed"}, {"status": "waiting"}, {"status": "unknown"},
    {"run_attempt": 3}, {"id": 99}, {"conclusion": "cancelled"},
])
def test_active_run_never_accepts_changed_or_terminal_attempt(monkeypatch, change):
    delays = []
    monkeypatch.setattr(lane.time, "sleep", delays.append)
    row = dict(id=1, run_attempt=2, status="queued")
    with pytest.raises(ValueError):
        lane.active_run(lambda: dict(row, **change) if delays else row, 1, 2)
    assert delays == [2]


def test_queued_readback_is_bounded(monkeypatch):
    delays = []
    monkeypatch.setattr(lane.time, "sleep", delays.append)
    monkeypatch.setattr(lane.time, "monotonic", lambda: sum(delays))
    with pytest.raises(ValueError, match="remained queued"):
        lane.active_run(lambda: dict(id=1, run_attempt=2, status="queued"), 1, 2)
    assert sum(delays) == 20


def test_monitor_rechecks_running_hosted_controller(tmp_path, monkeypatch):
    from tools.ci import image_controller as control

    a, data = fixture(monkeypatch)
    for key, value in dict(GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="2", GITHUB_SHA=SHA, PIN=CHILD).items():
        monkeypatch.setenv(key, value)
    path = tmp_path / "intent"
    path.write_text(json.dumps(dict(runner=a.runner, generation=a.generation, image=5, started=123)))
    data["/actions/runs/1/attempts/2/jobs"]["jobs"][0]["status"] = "completed"
    with pytest.raises(ValueError, match="Missing active hosted controller"):
        control.reconcile(fake(data), path)


def test_monitor_waits_for_same_parent_and_keeps_original_assignment_deadline(tmp_path, monkeypatch, capsys):
    from tools.ci import image_controller as control

    a, data = fixture(monkeypatch)
    for key, value in dict(GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="2", GITHUB_SHA=SHA, PIN=CHILD).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("WQS_DOCKER_PARENT_SHA256")
    path = tmp_path / "intent"
    state = dict(runner=a.runner, generation=a.generation, image=5, started=123)
    path.write_text(json.dumps(state))
    delays = []
    monkeypatch.setattr(lane.time, "sleep", delays.append)
    parent = data["/actions/runs/1"]

    def delayed(method, route, body=None):
        result = fake(data)(method, route, body)
        if result is parent and len(delays) < 2:
            return dict(parent, status="queued")
        return result

    class MonitoringStarted(Exception):
        pass

    def observe(api, attempt, observed, run_id, started):
        assert (attempt, observed, run_id, started) == (a, parent, 5, 123)
        raise MonitoringStarted

    monkeypatch.setattr(control, "monitor", observe)
    with pytest.raises(MonitoringStarted):
        control.reconcile(delayed, path)
    assert delays == [2, 2]
    assert json.loads(path.read_text()) == state
    assert capsys.readouterr().out.count("Run 1 attempt 2 reported queued") == 1


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("empty", ["empty", "missing", "null"])
def test_dispatch_optional_fields(monkeypatch, retired, empty, capsys):
    a, _ = fixture(monkeypatch)
    monkeypatch.setenv("GITHUB_SHA", CHILD)
    monkeypatch.setenv("WQS_HELD_GPU_CANARY", "")
    child = 5 if retired else None
    inputs = a.inputs(child)
    for key in (["cuda"] if retired else ["child", "cuda"]):
        if empty == "missing":
            del inputs[key]
        elif empty == "null":
            inputs[key] = None
    assert lane.parse_dispatch(inputs) == (a, child)
    log = capsys.readouterr().out
    assert bool(log) == (empty != "empty")
    assert a.checkout not in log and a.generation not in log


@pytest.mark.parametrize("bad", [
    {"mode": "retired"}, {"mode": "other"}, {"child": "9"}, {"cuda": "x"},
    {"extra": ""}, {"parent": 1}, {"generation": None}, {"cuda": False},
])
def test_dispatch_rejects_unapproved_inputs(monkeypatch, bad):
    a, _ = fixture(monkeypatch)
    monkeypatch.setenv("GITHUB_SHA", CHILD)
    monkeypatch.setenv("WQS_HELD_GPU_CANARY", "")
    with pytest.raises(ValueError):
        lane.parse_dispatch(dict(a.inputs(), **bad))


def test_dispatch_never_defaults_a_required_value_or_configured_cuda(monkeypatch):
    a, _ = fixture(monkeypatch)
    monkeypatch.setenv("GITHUB_SHA", CHILD)
    monkeypatch.setenv("WQS_HELD_GPU_CANARY", SHA)
    for key in a.inputs(5):
        values = a.inputs(5)
        del values[key]
        with pytest.raises(ValueError):
            lane.parse_dispatch(values)


@pytest.mark.parametrize("retired", [False, True])
def test_wait_for_published_dispatch_title(monkeypatch, retired):
    attempt, data = fixture(monkeypatch)
    delays = []
    monkeypatch.setattr(lane.time, "sleep", delays.append)

    def read(method, path):
        assert (method, path) == ("GET", "/actions/runs/5")
        child = data[path]
        return (dict(child, display_title=attempt.title(retired)) if delays
                else dict(child, status="queued", display_title="CI"))

    run = lane.child_run(read, attempt, data["/actions/runs/1"], 5, retired)
    assert run["display_title"] == attempt.title(retired)
    assert delays == [2]


@pytest.mark.parametrize("change", [
    {"run_attempt": 2}, {"id": 6}, {"actor": {"id": 1}}, {"head_sha": SHA},
    {"display_title": "ci-image-1-2-wrong"}, {"status": "in_progress"},
    {"status": "completed"}, {"conclusion": "cancelled"},
])
def test_queued_title_does_not_mask_identity_conflicts(monkeypatch, change):
    attempt, data = fixture(monkeypatch)
    child = data["/actions/runs/5"]
    child.update(status="queued", display_title="CI")
    child.update(change)
    monkeypatch.setattr(lane.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(ValueError):
        lane.child_run(fake(data), attempt, data["/actions/runs/1"], 5, True)


def test_dispatch_title_never_published(monkeypatch):
    attempt, data = fixture(monkeypatch)
    data["/actions/runs/5"].update(status="queued", display_title="CI")
    delays = []
    monkeypatch.setattr(lane.time, "sleep", delays.append)
    with pytest.raises(ValueError, match="Wrong dispatch title"):
        lane.child_run(fake(data), attempt, data["/actions/runs/1"], 5, True)
    assert delays == [2, 2, 2]
