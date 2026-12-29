"""Tests for GPU Managed Jobs dispatch, isolated CUDA worker execution, and fault containment."""
import base64
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import time
from types import SimpleNamespace

import cirq
import numpy as np
import pytest
from fastapi.testclient import TestClient

from qsim import api, controller, gpu_routing, settings, store, worker
from qsim.auth import digest
from test_dispatch import ManagedTransport, Sky, dispatch, managed_tick
from test_physics_worker import host_runtime_policy

VALID_IMAGE = "registry.example.invalid/wqs/worker-qsim-cuda@sha256:" + ("a" * 64)
ALT_IMAGE = "registry.example.invalid/wqs/worker-qsim-cuda@sha256:" + ("c" * 64)
VALID_SHA = "b" * 64
ALT_SHA = "d" * 64


def _make_qasm3(
    qubits: int = 26,
    two_qubit_gates: int = 750,
    *,
    inputs: str = "",
    gate_body: str = "",
    extra: str = "",
) -> str:
    lines = ["OPENQASM 3.0;", 'include "stdgates.inc";']
    if inputs:
        lines.append(inputs)
    lines.append(f"qubit[{qubits}] q;")
    if gate_body:
        lines.append(gate_body)
    else:
        for idx in range(qubits):
            lines.append(f"rx(0.125) q[{idx}];")
        for k in range(two_qubit_gates):
            a = k % (qubits - 1) if qubits > 1 else 0
            lines.append(f"cx q[{a}], q[{a + 1}];")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def _gpu_qasm3_request(
    qubits: int = 26,
    two_qubit_gates: int = 750,
    *,
    bitstrings: list[str] | None = None,
    bit_order: str = "big",
    bindings: dict | None = None,
    inputs: str = "",
    extra: str = "",
) -> dict:
    bs = bitstrings if bitstrings is not None else ["0" * qubits, "1" * qubits]
    return {
        "engine": "qsim",
        "name": "gpu-test",
        "circuit": _make_qasm3(qubits=qubits, two_qubit_gates=two_qubit_gates, inputs=inputs, extra=extra),
        "shots": 1000,
        "seed": 42,
        "input_format": "qasm3",
        "operation": "basis_probabilities",
        "bitstrings": bs,
        "bit_order": bit_order,
        "bindings": {} if bindings is None else bindings,
    }


def _gpu_context(
    request: dict,
    *,
    image: str = VALID_IMAGE,
    native_sha256: str = VALID_SHA,
    infra: str = "k8s",
) -> dict:
    classification = gpu_routing.classify_qasm(request["circuit"], request["input_format"])
    return gpu_routing.make_gpu_execution_context(
        "qsim-gpu-26q-v1",
        classification,
        request,
        image=image,
        native_sha256=native_sha256,
        infra=infra,
    )


def _valid_telemetry(native_sha256: str = VALID_SHA, **overrides) -> dict:
    data = {
        "tier_id": "qsim-gpu-26q-v1",
        "native_module": "qsimcirq.qsim_cuda",
        "native_sha256": native_sha256,
        "accelerator_model": "NVIDIA GeForce RTX 5060 Ti",
        "compute_capability": 12.0,
        "vram_total_mib": 16384.0,
        "vram_free_before_mib": 15200.0,
        "vram_free_after_mib": 15100.0,
        "rss_peak_kib": 450000,
        "compile_seconds": 0.12,
        "execution_seconds": 1.25,
        "elapsed_seconds": 1.4,
    }
    data.update(overrides)
    return data


def _auth(who: str = "alice") -> dict[str, str]:
    return {"Authorization": f"Bearer {who}-key"}


def _enable_gpu(
    monkeypatch,
    *,
    image: str = VALID_IMAGE,
    native_sha: str = VALID_SHA,
    infra: str = "k8s",
) -> None:
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "1")
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", image)
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", native_sha)
    monkeypatch.setenv("QSIM_SKY_INFRA", infra)
    monkeypatch.delenv("QSIM_GPU_28Q_ENABLED", raising=False)
    monkeypatch.delenv("QSIM_GPU_30Q_ENABLED", raising=False)


@pytest.fixture
def gpu_client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "TOKEN_FILE", tmp_path / "users.json")
    monkeypatch.setattr(settings, "WORKER_IMAGE", "registry.example.invalid/wqs/worker@sha256:" + ("f" * 64))
    settings.TOKEN_FILE.write_text(json.dumps([
        {"id": "alice", "sha256": digest("alice-key"), "active": True},
        {"id": "bob", "sha256": digest("bob-key"), "active": True},
    ]))
    _enable_gpu(monkeypatch)
    with TestClient(api.app) as c:
        yield c


@pytest.fixture
def fake_sky(monkeypatch):
    fake = Sky()
    monkeypatch.setattr(controller, "sky_client", lambda: fake)
    return fake


@pytest.fixture
def fake_managed_cli():
    return controller.ManagedCLI("https://sky.example.invalid", "default", "16b12ac3", "test-wqs")


@pytest.fixture
def fake_managed_transport(monkeypatch):
    fake = ManagedTransport()
    monkeypatch.setattr(controller.subprocess, "run", fake)
    return fake


def _submit_gpu_job(client: TestClient, *, key: str = "gpu-job-1", bit_order: str = "big", bindings=None, inputs=""):
    body = {
        "engine": "qsim",
        "operation": "basis_probabilities",
        "circuit": _make_qasm3(26, 750, inputs=inputs),
        "bitstrings": ["0" * 26, "1" * 26],
        "bit_order": bit_order,
    }
    if bindings is not None:
        body["bindings"] = bindings
    resp = client.post(
        "/api/jobs/qasm3",
        headers={**_auth(), "Idempotency-Key": key},
        json=body,
    )
    assert resp.status_code == 202, resp.text
    return resp.json()["id"]


def _job_row(job_id: str):
    with store.connect() as db:
        return db.execute(
            "SELECT jobs.*, job_dispatch.* FROM jobs JOIN job_dispatch ON jobs.id=job_dispatch.job_id WHERE jobs.id=?",
            (job_id,),
        ).fetchone()


class FakeCudaDriver:
    """Configurable libcuda.so.1 double for deterministic CUDA preflight/postflight fault injection."""

    def __init__(
        self,
        *,
        init_rc: int = 0,
        count_rc: int = 0,
        device_count: int = 1,
        dev_get_rc: int = 0,
        name_rc: int = 0,
        device_name: str = "NVIDIA GeForce RTX 5060 Ti",
        attr_rc: int = 0,
        cc_major: int = 12,
        cc_minor: int = 0,
        retain_rc: int = 0,
        set_ctx_rc: int = 0,
        mem_before_rc: int = 0,
        mem_after_rc: int = 0,
        total_mib: int = 16384,
        free_before_mib: int = 15200,
        free_after_mib: int = 15100,
        sync_rc: int = 0,
    ):
        self.init_rc = init_rc
        self.count_rc = count_rc
        self.device_count = device_count
        self.dev_get_rc = dev_get_rc
        self.name_rc = name_rc
        self.device_name = device_name
        self.attr_rc = attr_rc
        self.cc_major = cc_major
        self.cc_minor = cc_minor
        self.retain_rc = retain_rc
        self.set_ctx_rc = set_ctx_rc
        self.mem_before_rc = mem_before_rc
        self.mem_after_rc = mem_after_rc
        self.total_mib = total_mib
        self.free_before_mib = free_before_mib
        self.free_after_mib = free_after_mib
        self.sync_rc = sync_rc
        self.mem_calls = 0
        self.sync_calls = 0
        self.released = 0

    def cuInit(self, flags):
        assert flags == 0
        return self.init_rc

    def cuDeviceGetCount(self, count_ptr):
        if self.count_rc != 0:
            return self.count_rc
        count_ptr[0] = self.device_count
        return 0

    def cuDeviceGet(self, dev_ptr, ordinal):
        assert ordinal == 0
        if self.dev_get_rc != 0:
            return self.dev_get_rc
        dev_ptr[0] = 0
        return 0

    def cuDeviceGetName(self, buf, length, dev):
        if self.name_rc != 0:
            return self.name_rc
        raw = self.device_name.encode("ascii")[: length - 1]
        buf.value = raw
        return 0

    def cuDeviceGetAttribute(self, out_ptr, attrib, dev):
        if self.attr_rc != 0:
            return self.attr_rc
        if attrib == 75:
            out_ptr[0] = self.cc_major
        elif attrib == 76:
            out_ptr[0] = self.cc_minor
        else:
            return 1
        return 0

    def cuDevicePrimaryCtxRetain(self, ctx_ptr, dev):
        if self.retain_rc != 0:
            return self.retain_rc
        ctx_ptr[0] = 0x1234
        return 0

    def cuCtxSetCurrent(self, ctx):
        return self.set_ctx_rc

    def cuMemGetInfo_v2(self, free_ptr, total_ptr):
        self.mem_calls += 1
        if self.mem_calls == 1:
            if self.mem_before_rc != 0:
                return self.mem_before_rc
            free_ptr[0] = self.free_before_mib * 1024 * 1024
        else:
            if self.mem_after_rc != 0:
                return self.mem_after_rc
            free_ptr[0] = self.free_after_mib * 1024 * 1024
        total_ptr[0] = self.total_mib * 1024 * 1024
        return 0

    def cuCtxSynchronize(self):
        self.sync_calls += 1
        return self.sync_rc

    def cuDevicePrimaryCtxRelease_v2(self, dev):
        self.released += 1
        return 0


def _make_fake_native(tmp_path: Path, monkeypatch, *, inside_prefix: bool = True, content: bytes = b"fake-qsim-cuda-so"):
    fake_venv = tmp_path / "fake-venv"
    fake_venv.mkdir(exist_ok=True)
    monkeypatch.setattr(worker.sys, "prefix", str(fake_venv))
    if inside_prefix:
        so_path = fake_venv / "lib" / "qsim_cuda.cpython-312-x86_64-linux-gnu.so"
    else:
        so_path = tmp_path / "outside" / "qsim_cuda.cpython-312-x86_64-linux-gnu.so"
    so_path.parent.mkdir(parents=True, exist_ok=True)
    so_path.write_bytes(content)
    sha = hashlib.sha256(content).hexdigest()
    return so_path, sha


def _patch_gpu_runtime(monkeypatch, *, uid: int = 1000):
    monkeypatch.setattr(worker, "_runtime_policy", host_runtime_policy)
    monkeypatch.setattr(worker.os, "geteuid", lambda: uid)


# ---------------------------------------------------------------------------
# 1. Controller tests
# ---------------------------------------------------------------------------


def test_gpu_task_config_emits_unordered_non_v100_any_of_k8s_pod_config_and_zero_pins(
    gpu_client, monkeypatch
):
    import sky

    job_id = _submit_gpu_job(gpu_client)
    # Mutate controller env after admission: persisted profile_json must stay immutable.
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", ALT_IMAGE)
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", ALT_SHA)
    monkeypatch.setenv("QSIM_SKY_INFRA", "k8s/other")
    monkeypatch.setattr(settings, "CUDA_WORKER_IMAGE", ALT_IMAGE)
    monkeypatch.setattr(settings, "CUDA_NATIVE_SHA256", ALT_SHA)

    row = _job_row(job_id)
    config = controller.task_config(row)

    resources = config["resources"]
    assert resources["infra"] == "k8s"
    assert resources["cpus"] == 2
    assert resources["memory"] == 16
    assert resources["use_spot"] is False
    assert resources["image_id"] == "docker:" + VALID_IMAGE
    assert resources["labels"] == {"workload": "qsim"}
    assert resources["any_of"] == [
        {"accelerators": "RTX3060:1"},
        {"accelerators": "RTX5060TI:1"},
        {"accelerators": "RTX5080:1"},
    ]
    assert "accelerators" not in resources
    assert "gpus" not in resources
    assert "V100" not in json.dumps(config)

    # SkyPilot parses any_of into an unordered set of Resources.
    task = sky.Task.from_yaml_config(deepcopy(config))
    assert isinstance(task.resources, set)
    assert {next(iter(r.accelerators.items())) for r in task.resources} == {
        ("RTX3060", 1),
        ("RTX5060TI", 1),
        ("RTX5080", 1),
    }

    k8s = config["config"]["kubernetes"]
    assert k8s["set_pod_resource_limits"] is True
    assert "provision_timeout" not in k8s
    spec = k8s["pod_config"]["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert "nodeSelector" not in spec
    assert "affinity" not in spec
    assert "nodeName" not in spec
    container = spec["containers"][0]
    assert container["name"] == "ray-node"
    assert container["imagePullPolicy"] == "IfNotPresent"
    assert container["resources"] == {
        "requests": {"ephemeral-storage": "30G"},
        "limits": {"ephemeral-storage": "30G"},
    }
    assert container["env"] == [{"name": "UV_EXCLUDE_NEWER", "value": "2026-08-01"}]

    assert config["envs"]["QSIM_JOB_URL"].endswith("/internal/jobs/" + job_id)
    assert config["envs"]["QSIM_JOB_TOKEN"] == (settings.DATA / job_id / "callback-token").read_text()
    assert config["envs"]["QSIM_EXECUTION_CONTEXT"] == row["profile_json"]
    assert config["envs"]["OPENBLAS_NUM_THREADS"] == "1"
    assert config["envs"]["OMP_NUM_THREADS"] == "1"

    assert config["run"] == (
        "cd /opt/qsim && /usr/bin/sudo -n -H -u qsim "
        "--preserve-env=QSIM_JOB_URL,QSIM_JOB_TOKEN,QSIM_EXECUTION_CONTEXT,"
        "OPENBLAS_NUM_THREADS,OMP_NUM_THREADS,CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH "
        "/opt/qsim-venv/bin/python -m qsim.worker"
    )
    serialized = json.dumps(config)
    for forbidden in ("V100", "GPU-", "nodeSelector", "nodeName", "affinity", "timeout"):
        assert forbidden not in serialized


@pytest.mark.parametrize("route_managed", [True, False])
def test_gpu_managed_dispatch_strips_token_into_secret_and_never_uses_legacy_pool(
    gpu_client, fake_sky, fake_managed_cli, fake_managed_transport, monkeypatch, route_managed
):
    job_id = _submit_gpu_job(gpu_client, key=f"gpu-route-{route_managed}")
    token = (settings.DATA / job_id / "callback-token").read_text()
    captured = {}

    def on_launch(args, env):
        assert "--secret" in args and args[args.index("--secret") + 1] == "QSIM_JOB_TOKEN"
        assert env["QSIM_JOB_TOKEN"] == token
        raw_yaml = Path(args[-1]).read_text()
        assert token not in raw_yaml
        assert all(token not in arg for arg in args)
        captured["yaml"] = raw_yaml
        captured["task"] = json.loads(raw_yaml)

    fake_managed_transport.on_launch = on_launch
    managed_tick(fake_managed_cli, new=route_managed)

    assert fake_managed_transport.calls == ["launch"]
    assert not fake_sky.calls
    row = dispatch(job_id)
    assert row["method"] == "managed"
    assert row["managed_id"] == 71
    assert row["managed_image"] == VALID_IMAGE
    assert row["managed_task_digest"] == hashlib.sha256(captured["yaml"].encode()).hexdigest()
    assert "QSIM_JOB_TOKEN" not in captured["task"]["envs"]
    assert captured["task"]["resources"]["labels"]["wqs-managed-job"] == row["managed_name"]
    assert captured["task"]["resources"]["labels"]["workload"] == "qsim"

    # Zero active-job deadline: active GPU job stays RUNNING even 2 days later.
    fake_managed_transport.queue_rows = [{
        "job_name": row["managed_name"],
        "job_id": 71,
        "task_id": 0,
        "workspace": "default",
        "user_hash": None,
        "status": "RUNNING",
        "submitted_at": 100,
        "start_at": 110,
        "job_duration": 172800,
        "end_at": None,
    }]
    future = time.time() + 2 * 86400
    monkeypatch.setattr(controller.time, "time", lambda: future)
    managed_tick(fake_managed_cli, new=route_managed)
    assert gpu_client.get(f"/api/jobs/{job_id}", headers=_auth()).json()["status"] == "RUNNING"
    assert "cancel" not in fake_managed_transport.calls


@pytest.mark.parametrize("mutation", ["v100", "rlimit_as", "bad_image", "bad_sha", "malformed", "wrong_kind"])
def test_gpu_execution_profile_rejects_corrupted_persisted_context(gpu_client, mutation):
    job_id = _submit_gpu_job(gpu_client, key=f"bad-ctx-{mutation}")
    row = _job_row(job_id)
    ctx = json.loads(row["profile_json"])
    if mutation == "v100":
        ctx["worker_profile"]["resources"]["accelerators"] = ["V100"]
        bad = json.dumps(ctx)
    elif mutation == "rlimit_as":
        ctx["worker_profile"]["isolation"]["address_space_bytes"] = 3 * 1024**3
        bad = json.dumps(ctx)
    elif mutation == "bad_image":
        ctx["worker_profile"]["image"] = "worker:latest"
        bad = json.dumps(ctx)
    elif mutation == "bad_sha":
        ctx["worker_profile"]["native_sha256"] = "not-a-sha"
        bad = json.dumps(ctx)
    elif mutation == "wrong_kind":
        ctx["kind"] = "physics"
        bad = json.dumps(ctx)
    else:
        bad = "{not-json"
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET profile_json=? WHERE job_id=?", (bad, job_id))
    with pytest.raises(ValueError, match="execution_policy_mismatch"):
        controller._execution_profile(_job_row(job_id))


def test_legacy_advance_refuses_cuda_profile_cleans_token_and_settles_spend_ledger(gpu_client, fake_sky):
    job_id = _submit_gpu_job(gpu_client, key="legacy-refusal")
    token_path = settings.DATA / job_id / "callback-token"
    assert token_path.exists()
    with store.connect() as db:
        db.execute(
            "INSERT INTO gpu_spend_ledger(job_id, tier_id, budget_epoch, reserved_cents, "
            "hourly_rate_cents, min_billable_seconds, settled_cents, created, settled_at) "
            "VALUES (?, 'qsim-gpu-30q-v1', '2026-12', 500, 200, 60, NULL, ?, NULL)",
            (job_id, time.time()),
        )

    # Legacy tick (managed=None, route_managed=False) invokes advance().
    controller.tick(managed=None, route_managed=False)

    assert not fake_sky.calls
    public = gpu_client.get(f"/api/jobs/{job_id}", headers=_auth()).json()
    assert public["status"] == "FAILED"
    assert public["error"] == gpu_routing.GPU_CIRCUIT_ERRORS["legacy_dispatch_refused"]
    assert not token_path.exists()
    with store.connect() as db:
        assert db.execute("SELECT cleaned FROM jobs WHERE id=?", (job_id,)).fetchone()["cleaned"] == 1
        assert db.execute("SELECT COUNT(*) FROM worker_pool").fetchone()[0] == 0
        ledger = db.execute("SELECT settled_cents, settled_at FROM gpu_spend_ledger WHERE job_id=?", (job_id,)).fetchone()
        assert ledger["settled_cents"] == 0
        assert ledger["settled_at"] is not None


def test_prelaunch_cancel_cleans_and_settles_spend_ledger_even_in_legacy_mode(gpu_client, fake_sky):
    job_id = _submit_gpu_job(gpu_client, key="prelaunch-cancel")
    token_path = settings.DATA / job_id / "callback-token"
    with store.connect() as db:
        db.execute(
            "INSERT INTO gpu_spend_ledger(job_id, tier_id, budget_epoch, reserved_cents, "
            "hourly_rate_cents, min_billable_seconds, settled_cents, created, settled_at) "
            "VALUES (?, 'qsim-gpu-30q-v1', '2026-12', 500, 200, 60, NULL, ?, NULL)",
            (job_id, time.time()),
        )
    assert gpu_client.post(f"/api/jobs/{job_id}/cancel", headers=_auth()).status_code == 202

    controller.tick(managed=None, route_managed=False)

    assert not fake_sky.calls
    assert gpu_client.get(f"/api/jobs/{job_id}", headers=_auth()).json()["status"] == "CANCELLED"
    assert not token_path.exists()
    with store.connect() as db:
        assert db.execute("SELECT cleaned FROM jobs WHERE id=?", (job_id,)).fetchone()["cleaned"] == 1
        ledger = db.execute("SELECT settled_cents, settled_at FROM gpu_spend_ledger WHERE job_id=?", (job_id,)).fetchone()
        assert ledger["settled_cents"] == 0
        assert ledger["settled_at"] is not None


# ---------------------------------------------------------------------------
# 2. Worker remote() security boundary tests
# ---------------------------------------------------------------------------


def test_worker_remote_pops_job_token_immediately_and_scrubs_gpu_child_env_and_streams(monkeypatch):
    _patch_gpu_runtime(monkeypatch)
    req = _gpu_qasm3_request()
    ctx = _gpu_context(req)
    envelope = {"request": req, "execution_context": ctx}

    monkeypatch.setenv("QSIM_JOB_URL", "http://example.invalid/internal/jobs/gpu-1")
    monkeypatch.setenv("QSIM_JOB_TOKEN", "TEST_ONLY_PRIVATE_TOKEN")
    monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(ctx, sort_keys=True, separators=(",", ":")))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/local/cuda/lib64")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "TEST_ONLY_PRIVATE_AWS")
    monkeypatch.setenv("PYTHONPATH", "/PRIVATE_UNTRUSTED_IMPORT_PATH")

    callbacks = []
    scratch = []

    def fake_urlopen(request_obj, **kwargs):
        # QSIM_JOB_TOKEN must already be popped from os.environ before first network call.
        assert "QSIM_JOB_TOKEN" not in os.environ
        assert request_obj.get_header("Authorization") == "Bearer TEST_ONLY_PRIVATE_TOKEN"
        assert request_obj.get_header("X-wqsim-execution-context") == "2"
        if request_obj.data:
            callbacks.append(json.loads(request_obj.data))
            return io.BytesIO(b"{}")
        return io.BytesIO(json.dumps(envelope).encode())

    monkeypatch.setattr(worker.urllib.request, "urlopen", fake_urlopen)

    buf = io.BytesIO()
    np.savez_compressed(buf, bitstrings=np.asarray(req["bitstrings"], dtype="U26"), probabilities=np.array([0.25, 0.75]))
    good_payload = {
        "status": "SUCCEEDED",
        "summary": {"operation": "basis_probabilities"},
        "artifact": base64.b64encode(buf.getvalue()).decode("ascii"),
        "telemetry": _valid_telemetry(),
    }

    def fake_run(args, **kwargs):
        assert "QSIM_JOB_TOKEN" not in os.environ
        assert kwargs["env"] == {
            "PATH": "/usr/bin:/bin",
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "CUDA_VISIBLE_DEVICES": "0",
            "LD_LIBRARY_PATH": "/usr/local/cuda/lib64",
        }
        assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        assert "capture_output" not in kwargs and "timeout" not in kwargs and "shell" not in kwargs
        source_path, output_path = Path(args[-2]), Path(args[-1])
        scratch.append(output_path.parent)
        assert output_path.parent.stat().st_mode & 0o777 == 0o700
        child_input = json.loads(source_path.read_text())
        assert set(child_input) == {"request", "execution_context"}
        assert "TEST_ONLY_PRIVATE" not in source_path.read_text()
        output_path.write_text(json.dumps(good_payload))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)

    assert worker.remote() == 0
    assert "QSIM_JOB_TOKEN" not in os.environ
    assert callbacks[0] == {"status": "RUNNING"}
    assert callbacks[1]["status"] == "SUCCEEDED"
    assert callbacks[1]["telemetry"]["tier_id"] == "qsim-gpu-26q-v1"
    assert "TEST_ONLY_PRIVATE" not in json.dumps(callbacks)
    assert all(not p.exists() for p in scratch)


@pytest.mark.parametrize(
    "scenario",
    [
        "env_only_on_cpu_job",
        "api_only_missing_env",
        "env_differs_from_api",
        "invalid_gpu_context",
        "wrong_kind_non_physics",
        "runtime_policy_tampered",
        "wrong_uid_root",
        "wrong_uid_other",
    ],
)
def test_worker_remote_bidirectional_context_and_policy_checks_fail_closed(monkeypatch, scenario):
    _patch_gpu_runtime(monkeypatch, uid=0 if scenario == "wrong_uid_root" else (1001 if scenario == "wrong_uid_other" else 1000))
    if scenario == "runtime_policy_tampered":
        monkeypatch.setattr(
            worker,
            "_runtime_policy",
            lambda: (_ for _ in ()).throw(ValueError("execution_policy_mismatch: tampered")),
        )

    req = _gpu_qasm3_request()
    ctx = _gpu_context(req)
    monkeypatch.setenv("QSIM_JOB_URL", "http://example.invalid/internal/jobs/gpu-2")
    monkeypatch.setenv("QSIM_JOB_TOKEN", "TEST_ONLY_TOKEN")

    if scenario == "env_only_on_cpu_job":
        monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(ctx, sort_keys=True))
        api_payload = req  # Flat CPU request!
    elif scenario == "api_only_missing_env":
        monkeypatch.delenv("QSIM_EXECUTION_CONTEXT", raising=False)
        api_payload = {"request": req, "execution_context": ctx}
    elif scenario == "env_differs_from_api":
        changed = deepcopy(ctx)
        changed["worker_profile"]["native_sha256"] = ALT_SHA
        monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(changed, sort_keys=True))
        api_payload = {"request": req, "execution_context": ctx}
    elif scenario == "invalid_gpu_context":
        bad = deepcopy(ctx)
        bad["worker_profile"]["resources"]["accelerators"] = ["V100"]
        monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(bad, sort_keys=True))
        api_payload = {"request": req, "execution_context": bad}
    elif scenario == "wrong_kind_non_physics":
        bad = {"version": 1, "worker_profile": {"backend": "cpu"}}
        monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(bad, sort_keys=True))
        api_payload = {"request": req, "execution_context": bad}
    else:
        monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(ctx, sort_keys=True))
        api_payload = {"request": req, "execution_context": ctx}

    callbacks = []

    def fake_urlopen(request_obj, **kwargs):
        if request_obj.data:
            callbacks.append(json.loads(request_obj.data))
            return io.BytesIO(b"{}")
        return io.BytesIO(json.dumps(api_payload).encode())

    monkeypatch.setattr(worker.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: pytest.fail("child must not spawn"))

    assert worker.remote() == 1
    assert len(callbacks) == 1
    assert callbacks[0]["status"] == "FAILED"
    assert callbacks[0]["error"] == gpu_routing.GPU_CIRCUIT_ERRORS["policy_mismatch"]
    assert "summary" not in callbacks[0] and "artifact" not in callbacks[0]


@pytest.mark.parametrize(
    "case,expected_key",
    [
        ("killed", "cuda_runtime_error"),
        ("spawn_oserror", "cuda_runtime_error"),
        ("missing_output", "output_invalid"),
        ("symlink_rc0", "output_invalid"),
        ("symlink_rc1", "output_invalid"),
        ("oversize_output", "output_invalid"),
        ("corrupt_json", "output_invalid"),
        ("extra_key", "output_invalid"),
        ("unallowlisted_error", "output_invalid"),
        ("invalid_telemetry", "output_invalid"),
        ("nonzero_claiming_succeeded", "output_invalid"),
        ("valid_failed_with_partial_telemetry", "insufficient_vram"),
    ],
)
def test_worker_remote_gpu_child_failure_and_bounded_output_enforcement(
    monkeypatch, tmp_path, capsys, case, expected_key
):
    _patch_gpu_runtime(monkeypatch)
    req = _gpu_qasm3_request()
    ctx = _gpu_context(req)
    envelope = {"request": req, "execution_context": ctx}

    monkeypatch.setenv("QSIM_JOB_URL", "http://example.invalid/internal/jobs/gpu-3")
    monkeypatch.setenv("QSIM_JOB_TOKEN", "TEST_ONLY_SECRET")
    monkeypatch.setenv("QSIM_EXECUTION_CONTEXT", json.dumps(ctx, sort_keys=True))

    callbacks = []

    def fake_urlopen(request_obj, **kwargs):
        if request_obj.data:
            callbacks.append(json.loads(request_obj.data))
            return io.BytesIO(b"{}")
        return io.BytesIO(json.dumps(envelope).encode())

    monkeypatch.setattr(worker.urllib.request, "urlopen", fake_urlopen)
    private_target = tmp_path / "private.json"
    private_target.write_text(json.dumps({"status": "FAILED", "error": "PRIVATE_LEAK"}))

    def fake_run(args, **kwargs):
        output = Path(args[-1])
        if case == "spawn_oserror":
            raise OSError("PRIVATE_SECRET_PATH")
        if case == "killed":
            return SimpleNamespace(returncode=-9)
        if case == "missing_output":
            return SimpleNamespace(returncode=0)
        if case in ("symlink_rc0", "symlink_rc1"):
            output.symlink_to(private_target)
            return SimpleNamespace(returncode=0 if case == "symlink_rc0" else 1)
        if case == "oversize_output":
            with output.open("wb") as fh:
                fh.truncate(12 * 1024 * 1024 + 1)
            return SimpleNamespace(returncode=0)
        if case == "corrupt_json":
            output.write_text("PRIVATE_NOT_JSON")
            return SimpleNamespace(returncode=0)
        if case == "extra_key":
            output.write_text(json.dumps({
                "status": "SUCCEEDED",
                "summary": {},
                "artifact": base64.b64encode(b"PK").decode(),
                "telemetry": _valid_telemetry(),
                "private": "PRIVATE_EXTRA",
            }))
            return SimpleNamespace(returncode=0)
        if case == "unallowlisted_error":
            output.write_text(json.dumps({"status": "FAILED", "error": "PRIVATE_RAW_TRACE"}))
            return SimpleNamespace(returncode=1)
        if case == "invalid_telemetry":
            output.write_text(json.dumps({
                "status": "SUCCEEDED",
                "summary": {},
                "artifact": base64.b64encode(b"PK").decode(),
                "telemetry": _valid_telemetry(accelerator_model="Tesla V100-SXM2-32GB"),
            }))
            return SimpleNamespace(returncode=0)
        if case == "nonzero_claiming_succeeded":
            output.write_text(json.dumps({
                "status": "SUCCEEDED",
                "summary": {},
                "artifact": base64.b64encode(b"PK").decode(),
                "telemetry": _valid_telemetry(),
            }))
            return SimpleNamespace(returncode=1)
        if case == "valid_failed_with_partial_telemetry":
            output.write_text(json.dumps({
                "status": "FAILED",
                "error": gpu_routing.GPU_CIRCUIT_ERRORS["insufficient_vram"],
                "telemetry": {
                    "tier_id": "qsim-gpu-26q-v1",
                    "accelerator_model": "NVIDIA GeForce RTX 3060",
                    "compute_capability": 8.6,
                    "vram_total_mib": 12288.0,
                    "vram_free_before_mib": 1024.0,
                },
            }))
            return SimpleNamespace(returncode=1)
        raise AssertionError(case)

    monkeypatch.setattr(worker.subprocess, "run", fake_run)

    assert worker.remote() == 1
    assert len(callbacks) == 2
    assert callbacks[0] == {"status": "RUNNING"}
    failed = callbacks[1]
    assert failed["status"] == "FAILED"
    assert failed["error"] == gpu_routing.GPU_CIRCUIT_ERRORS[expected_key]
    assert "summary" not in failed and "artifact" not in failed
    assert "PRIVATE" not in json.dumps(callbacks) + capsys.readouterr().err
    if case == "valid_failed_with_partial_telemetry":
        assert failed["telemetry"]["vram_free_before_mib"] == 1024.0
    else:
        assert failed.get("telemetry") is None


# ---------------------------------------------------------------------------
# 3. worker.simulate() rlimit ordering & real subprocess getrlimit assertions
# ---------------------------------------------------------------------------


def test_simulate_rlimit_ordering_for_gpu_cpu_invalid_and_oversize_sources(monkeypatch, tmp_path):
    req = _gpu_qasm3_request()
    ctx = _gpu_context(req)

    # 3a. Valid GPU context: RLIMIT_FSIZE and RLIMIT_CORE set first, RLIMIT_AS omitted!
    calls = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, val: calls.append((kind, val)))
    gpu_called = []
    monkeypatch.setattr(worker, "simulate_qsim_gpu", lambda r, o, c: gpu_called.append((r, o, c)))
    src = tmp_path / "gpu.json"
    out = tmp_path / "out.json"
    src.write_text(json.dumps({"request": req, "execution_context": ctx}))
    worker.simulate(src, out)
    assert calls == [
        (resource.RLIMIT_FSIZE, (12 * 1024**2, 12 * 1024**2)),
        (resource.RLIMIT_CORE, (0, 0)),
    ]
    assert len(gpu_called) == 1

    # 3b. Invalid kind="qsim-gpu" context: RLIMIT_AS IS set (3 GiB), fails closed with SystemExit(1), NO CPU fallback!
    calls.clear()
    cpu_called = []
    monkeypatch.setattr(worker, "simulate_qasm_sample", lambda *a, **k: cpu_called.append(True))
    bad_ctx = deepcopy(ctx)
    bad_ctx["worker_profile"]["resources"]["accelerators"] = ["V100"]
    bad_src = tmp_path / "bad_gpu.json"
    bad_out = tmp_path / "bad_out.json"
    bad_src.write_text(json.dumps({"request": req, "execution_context": bad_ctx}))
    with pytest.raises(SystemExit) as exc:
        worker.simulate(bad_src, bad_out)
    assert exc.value.code == 1
    assert not cpu_called
    assert calls == [
        (resource.RLIMIT_FSIZE, (12 * 1024**2, 12 * 1024**2)),
        (resource.RLIMIT_CORE, (0, 0)),
        (resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3)),
    ]
    bad_payload = json.loads(bad_out.read_text())
    assert bad_payload["status"] == "FAILED"
    assert bad_payload["error"] == gpu_routing.GPU_CIRCUIT_ERRORS["policy_mismatch"]

    # 3c. CPU request: RLIMIT_FSIZE, RLIMIT_CORE, AND RLIMIT_AS (3 GiB) set in exact order.
    calls.clear()
    cpu_src = tmp_path / "cpu.json"
    cpu_src.write_text(json.dumps(req))
    worker.simulate(cpu_src, tmp_path / "cpu_out.json")
    assert len(cpu_called) == 1
    assert calls == [
        (resource.RLIMIT_FSIZE, (12 * 1024**2, 12 * 1024**2)),
        (resource.RLIMIT_CORE, (0, 0)),
        (resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3)),
    ]

    # 3d. Symlink and >16 MiB source rejected before JSON parse, with RLIMIT_FSIZE/CORE first.
    calls.clear()
    sym = tmp_path / "sym.json"
    sym.symlink_to(cpu_src)
    with pytest.raises(ValueError, match="invalid simulation input file"):
        worker.simulate(sym, tmp_path / "sym_out.json")
    assert calls[0] == (resource.RLIMIT_FSIZE, (12 * 1024**2, 12 * 1024**2))
    assert calls[1] == (resource.RLIMIT_CORE, (0, 0))
    assert calls[2] == (resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))

    calls.clear()
    big = tmp_path / "big.json"
    with big.open("wb") as fh:
        fh.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="invalid simulation input file"):
        worker.simulate(big, tmp_path / "big_out.json")
    assert calls[0] == (resource.RLIMIT_FSIZE, (12 * 1024**2, 12 * 1024**2))
    assert calls[1] == (resource.RLIMIT_CORE, (0, 0))


def test_real_subprocess_getrlimit_omits_rlimit_as_only_for_validated_gpu_child(tmp_path):
    req = _gpu_qasm3_request()
    ctx = _gpu_context(req)
    gpu_src = tmp_path / "gpu.json"
    gpu_out = tmp_path / "gpu_out.json"
    gpu_src.write_text(json.dumps({"request": req, "execution_context": ctx}))

    script = (
        "import json, resource, sys\n"
        "from pathlib import Path\n"
        "from qsim import worker\n"
        "before_as = resource.getrlimit(resource.RLIMIT_AS)\n"
        "observed = {}\n"
        "def spy(request, output, context):\n"
        "    observed['as'] = resource.getrlimit(resource.RLIMIT_AS)\n"
        "    observed['fsize'] = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
        "    observed['core'] = resource.getrlimit(resource.RLIMIT_CORE)\n"
        "    output.write_text(json.dumps({'before_as': list(before_as), 'observed': {k: list(v) for k, v in observed.items()}}))\n"
        "worker.simulate_qsim_gpu = spy\n"
        "worker.simulate(Path(sys.argv[1]), Path(sys.argv[2]))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script, str(gpu_src), str(gpu_out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(gpu_out.read_text())
    assert data["observed"]["as"] == data["before_as"]
    assert data["observed"]["fsize"] == [12 * 1024**2, 12 * 1024**2]
    assert data["observed"]["core"] == [0, 0]

    # Now verify CPU child enforces exact 3 GiB RLIMIT_AS.
    cpu_src = tmp_path / "cpu.json"
    cpu_out = tmp_path / "cpu_out.json"
    cpu_src.write_text(json.dumps(req))
    cpu_script = (
        "import json, resource, sys\n"
        "from pathlib import Path\n"
        "from qsim import worker\n"
        "def spy(request, output):\n"
        "    output.write_text(json.dumps({\n"
        "        'as': list(resource.getrlimit(resource.RLIMIT_AS)),\n"
        "        'fsize': list(resource.getrlimit(resource.RLIMIT_FSIZE)),\n"
        "        'core': list(resource.getrlimit(resource.RLIMIT_CORE)),\n"
        "    }))\n"
        "worker.simulate_qasm_sample = spy\n"
        "worker.simulate(Path(sys.argv[1]), Path(sys.argv[2]))\n"
    )
    proc = subprocess.run([sys.executable, "-c", cpu_script, str(cpu_src), str(cpu_out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    cpu_data = json.loads(cpu_out.read_text())
    assert cpu_data["as"] == [3 * 1024**3, 3 * 1024**3]
    assert cpu_data["fsize"] == [12 * 1024**2, 12 * 1024**2]
    assert cpu_data["core"] == [0, 0]


# ---------------------------------------------------------------------------
# 4. simulate_qsim_gpu() fault injection, zero CPU fallback, and parity tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault,expected_key",
    [
        ("missing_libcuda", "cuda_unavailable"),
        ("cu_init_fail", "cuda_unavailable"),
        ("device_count_0", "cuda_device_invalid"),
        ("device_count_2", "cuda_device_invalid"),
        ("v100_device", "cuda_device_invalid"),
        ("uuid_in_device_name", "cuda_device_invalid"),
        ("pci_in_device_name", "cuda_device_invalid"),
        ("sm_70", "cuda_device_invalid"),
        ("sm_75", "cuda_device_invalid"),
        ("vram_below_floor", "insufficient_vram"),
        ("cpu_fallback_module", "native_module_mismatch"),
        ("outside_sys_prefix", "native_module_mismatch"),
        ("wrong_native_sha", "native_module_mismatch"),
        ("width_spoof", "circuit_mismatch"),
        ("custom_gate_on_26q", "circuit_mismatch"),
        ("sync_fail", "cuda_sync_error"),
        ("post_mem_fail", "cuda_sync_error"),
        ("runtime_error", "cuda_runtime_error"),
        ("nan_amplitude", "cuda_runtime_error"),
        ("root_uid", "policy_mismatch"),
        ("runtime_policy_fail", "policy_mismatch"),
    ],
)
def test_simulate_qsim_gpu_fault_injection_emits_allowlisted_failed_with_zero_cpu_fallback(
    monkeypatch, tmp_path, fault, expected_key
):
    _patch_gpu_runtime(monkeypatch, uid=0 if fault == "root_uid" else 1000)
    if fault == "runtime_policy_fail":
        monkeypatch.setattr(
            worker,
            "_runtime_policy",
            lambda: (_ for _ in ()).throw(ValueError("execution_policy_mismatch: bad manifest")),
        )

    # Guard against any silent CPU fallback!
    monkeypatch.setattr(worker, "simulate_qsim", lambda *a, **k: pytest.fail("CPU fallback called"))
    monkeypatch.setattr(worker, "simulate_qasm_sample", lambda *a, **k: pytest.fail("CPU fallback called"))

    so_path, sha = _make_fake_native(tmp_path, monkeypatch, inside_prefix=(fault != "outside_sys_prefix"))
    req = _gpu_qasm3_request()
    ctx = _gpu_context(req, native_sha256=ALT_SHA if fault == "wrong_native_sha" else sha)

    driver = FakeCudaDriver()
    driver_factory = lambda: driver
    if fault == "missing_libcuda":
        driver_factory = lambda: (_ for _ in ()).throw(OSError("libcuda.so.1: cannot open shared object file"))
    elif fault == "cu_init_fail":
        driver.init_rc = 100
    elif fault == "device_count_0":
        driver.device_count = 0
    elif fault == "device_count_2":
        driver.device_count = 2
    elif fault == "v100_device":
        driver.device_name = "Tesla V100-SXM2-32GB"
    elif fault == "uuid_in_device_name":
        driver.device_name = "NVIDIA RTX 5080 GPU-1234abcd"
    elif fault == "pci_in_device_name":
        driver.device_name = "NVIDIA RTX 5080 0000:01:00.0"
    elif fault == "sm_70":
        driver.cc_major, driver.cc_minor = 7, 0
    elif fault == "sm_75":
        driver.cc_major, driver.cc_minor = 7, 5
    elif fault == "vram_below_floor":
        driver.free_before_mib = 2047
    elif fault == "sync_fail":
        driver.sync_rc = 700
    elif fault == "post_mem_fail":
        driver.mem_after_rc = 700

    module_name = "qsimcirq.qsim_avx2" if fault == "cpu_fallback_module" else "qsimcirq.qsim_cuda"
    fake_module = SimpleNamespace(__name__=module_name, __file__=str(so_path))

    class FakeSim:
        _sim_module = fake_module

        def compute_amplitudes(self, circuit, bitstrings, qubit_order):
            if fault == "runtime_error":
                raise RuntimeError("PRIVATE_CUDA_PTR_0xdeadbeef")
            if fault == "nan_amplitude":
                return [complex(float("nan"), 0.0) for _ in bitstrings]
            return [complex(0.5, 0.0) for _ in bitstrings]

    if fault == "width_spoof":
        from qsim import qasm_adapter
        orig_prepare = qasm_adapter.prepare

        def spoof_width(r):
            circ, meta = orig_prepare(r)
            meta["qubits"] = meta["qubits"][:25]
            return circ, meta

        monkeypatch.setattr(qasm_adapter, "prepare", spoof_width)
    elif fault == "custom_gate_on_26q":
        from qsim import qasm_adapter
        orig_prepare = qasm_adapter.prepare

        def spoof_custom(r):
            circ, meta = orig_prepare(r)
            meta["custom_gates"] = True
            return circ, meta

        monkeypatch.setattr(qasm_adapter, "prepare", spoof_custom)

    out = tmp_path / f"fault_{fault}.json"
    with pytest.raises(SystemExit) as exc:
        worker.simulate_qsim_gpu(
            req,
            out,
            ctx,
            cuda_driver_factory=driver_factory,
            simulator_factory=lambda _qsimcirq, _opts: FakeSim(),
        )
    assert exc.value.code == 1
    payload = json.loads(out.read_text())
    assert payload["status"] == "FAILED"
    assert payload["error"] == gpu_routing.GPU_CIRCUIT_ERRORS[expected_key]
    assert "summary" not in payload and "artifact" not in payload
    assert "PRIVATE" not in json.dumps(payload)
    assert "V100" not in json.dumps(payload)
    assert "GPU-1234" not in json.dumps(payload)
    if fault == "vram_below_floor":
        assert payload["telemetry"]["vram_free_before_mib"] == 2047.0
        assert payload["telemetry"]["tier_id"] == "qsim-gpu-26q-v1"
        assert driver.released == 1
    elif fault in ("sync_fail", "post_mem_fail", "runtime_error", "nan_amplitude"):
        assert driver.released == 1


@pytest.mark.parametrize("bit_order", ["big", "little"])
def test_simulate_qsim_gpu_success_options_bit_order_bindings_npz_and_api_callback(
    gpu_client, monkeypatch, tmp_path, bit_order
):
    _patch_gpu_runtime(monkeypatch)
    so_path, sha = _make_fake_native(tmp_path, monkeypatch, inside_prefix=True)
    _enable_gpu(monkeypatch, native_sha=sha)

    bitstrings = ["1" + ("0" * 25), ("0" * 25) + "1"]
    req_body = {
        "engine": "qsim",
        "operation": "basis_probabilities",
        "circuit": _make_qasm3(
            26,
            750,
            inputs="input float[64] theta;",
            extra="rx(theta) q[0];",
        ),
        "bitstrings": bitstrings,
        "bit_order": bit_order,
        "bindings": {"theta": 0.75},
    }
    resp = gpu_client.post(
        "/api/jobs/qasm3",
        headers={**_auth(), "Idempotency-Key": f"gpu-e2e-{bit_order}"},
        json=req_body,
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    token = (settings.DATA / job_id / "callback-token").read_text()

    internal_get = gpu_client.get(
        f"/internal/jobs/{job_id}",
        headers={"Authorization": f"Bearer {token}", "X-WQSIM-Execution-Context": "2"},
    )
    assert internal_get.status_code == 200
    envelope = internal_get.json()
    req = envelope["request"]
    ctx = envelope["execution_context"]

    driver = FakeCudaDriver(cc_major=12, cc_minor=0, total_mib=16384, free_before_mib=15200, free_after_mib=15050)
    captured = {}

    def sim_factory(qsimcirq_mod, qsim_options):
        opts = qsim_options.as_dict()
        captured["opts"] = opts
        fake_module = SimpleNamespace(__name__="qsimcirq.qsim_cuda", __file__=str(so_path))

        class FakeGpuSim:
            _sim_module = fake_module

            def compute_amplitudes(self, circuit, indices, qubit_order):
                captured["indices"] = list(indices)
                captured["qubit_order"] = [q.name for q in qubit_order]
                # Verify parameter was resolved (no symbolic expressions left).
                assert not cirq.is_parameterized(circuit)
                # Return distinct amplitudes per index so bit_order parity is verified.
                return [complex(np.sqrt(0.3), 0.0), complex(np.sqrt(0.7), 0.0)]

        return FakeGpuSim()

    out = tmp_path / f"ok_{bit_order}.json"
    worker.simulate_qsim_gpu(
        req,
        out,
        ctx,
        cuda_driver_factory=lambda: driver,
        simulator_factory=sim_factory,
    )

    assert captured["opts"]["t"] == 1
    assert captured["opts"]["g"] is True
    assert captured["opts"]["gmode"] == 0
    assert captured["opts"]["f"] == 4
    assert captured["qubit_order"] == [f"q_{i}" for i in range(26)]
    expected_indices = [int(bits if bit_order == "big" else bits[::-1], 2) for bits in bitstrings]
    assert captured["indices"] == expected_indices
    assert driver.sync_calls == 1
    assert driver.mem_calls == 2
    assert driver.released == 1

    payload = worker._read_gpu_circuit_payload(out, ctx)
    assert payload["status"] == "SUCCEEDED"
    assert set(payload["summary"].keys()) == api._GPU_PROB_SUMMARY_KEYS
    assert payload["summary"]["bit_order"] == bit_order
    assert payload["summary"]["qubits"] == 26
    assert payload["summary"]["precision"] == "single"
    np.testing.assert_allclose(payload["summary"]["probabilities"], [0.3, 0.7], atol=1e-12)

    raw_npz = base64.b64decode(payload["artifact"], validate=True)
    with np.load(io.BytesIO(raw_npz), allow_pickle=False) as arrays:
        assert set(arrays.files) == {"bitstrings", "probabilities"}
        assert arrays["bitstrings"].dtype == np.dtype("U26")
        assert arrays["probabilities"].dtype == np.dtype("float64")
        assert arrays["bitstrings"].tolist() == bitstrings
        np.testing.assert_allclose(arrays["probabilities"], [0.3, 0.7], atol=1e-12)

    # Post the exact worker output to the real API callback endpoint!
    cb_resp = gpu_client.post(
        f"/internal/jobs/{job_id}",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert cb_resp.status_code == 200, cb_resp.text

    # Public API exposes summary but NEVER exposes private GPU telemetry.
    pub = gpu_client.get(f"/api/jobs/{job_id}", headers=_auth()).json()
    assert pub["status"] == "SUCCEEDED"
    assert pub["summary"] == payload["summary"]
    assert "telemetry" not in pub
    assert "accelerator_model" not in json.dumps(pub)
    assert "vram_total_mib" not in json.dumps(pub)

    # Private operator DB stores validated gpu_telemetry_json.
    saved_tel = json.loads(dispatch(job_id)["gpu_telemetry_json"])
    assert saved_tel == payload["telemetry"]
    assert saved_tel["compute_capability"] == 12.0
    assert saved_tel["vram_free_before_mib"] == 15200.0
    assert saved_tel["vram_free_after_mib"] == 15050.0


@pytest.mark.parametrize("bit_order", ["big", "little"])
def test_simulate_qsim_gpu_matches_cpu_qasm3_probabilities_and_bindings(monkeypatch, tmp_path, bit_order):
    """Verify exact numerical, bit-order, binding, and NPZ parity against CPU simulate_qasm_sample."""
    _patch_gpu_runtime(monkeypatch)
    so_path, sha = _make_fake_native(tmp_path, monkeypatch, inside_prefix=True)

    # Small 4q parameterized QASM3 circuit to compare exact statevector amplitudes against CPU qsim.
    small_circuit = (
        'OPENQASM 3.0;\ninclude "stdgates.inc";\n'
        "input float[64] theta;\n"
        "qubit[4] q;\n"
        "x q[0];\n"
        "rx(theta) q[1];\n"
        "cx q[0], q[2];\n"
        "ry(0.6) q[3];\n"
    )
    bitstrings = ["0000", "1010", "0101", "1110", "1011"]
    small_req = {
        "engine": "qsim",
        "input_format": "qasm3",
        "operation": "basis_probabilities",
        "circuit": small_circuit,
        "bitstrings": bitstrings,
        "bit_order": bit_order,
        "bindings": {"theta": 1.1},
    }

    cpu_out = tmp_path / f"cpu_{bit_order}.json"
    worker.simulate_qasm_sample(small_req, cpu_out)
    cpu_payload = json.loads(cpu_out.read_text())
    assert cpu_payload["status"] == "SUCCEEDED", cpu_payload

    # Run simulate_qsim_gpu using a validated 26q context stubbed to accept the 4q prepared circuit
    # and a fake qsim_cuda backed by Cirq's reference statevector Simulator to check full pipeline parity.
    big_req = _gpu_qasm3_request(bitstrings=["0" * 26], bit_order=bit_order)
    ctx = _gpu_context(big_req, native_sha256=sha)
    ctx_4q = deepcopy(ctx)
    ctx_4q["worker_profile"]["execution"]["min_qubits"] = 4
    ctx_4q["worker_profile"]["execution"]["max_qubits"] = 26
    ctx_4q["admission_summary"]["declared_qubits"] = 4
    monkeypatch.setattr(gpu_routing, "validate_gpu_execution_context", lambda c, r=None: c)

    driver = FakeCudaDriver()
    fake_module = SimpleNamespace(__name__="qsimcirq.qsim_cuda", __file__=str(so_path))

    class RefGpuSim:
        _sim_module = fake_module

        def compute_amplitudes(self, circuit, indices, qubit_order):
            return cirq.Simulator().compute_amplitudes(circuit, bitstrings=indices, qubit_order=qubit_order)

    gpu_out = tmp_path / f"gpu_{bit_order}.json"
    worker.simulate_qsim_gpu(
        small_req,
        gpu_out,
        ctx_4q,
        cuda_driver_factory=lambda: driver,
        simulator_factory=lambda _qsimcirq, _opts: RefGpuSim(),
    )
    gpu_payload = json.loads(gpu_out.read_text())
    assert gpu_payload["status"] == "SUCCEEDED", gpu_payload
    assert set(gpu_payload["summary"].keys()) == set(cpu_payload["summary"].keys()) == api._GPU_PROB_SUMMARY_KEYS
    np.testing.assert_allclose(gpu_payload["summary"]["probabilities"], cpu_payload["summary"]["probabilities"], atol=1e-5)

    with (
        np.load(io.BytesIO(base64.b64decode(cpu_payload["artifact"])), allow_pickle=False) as cpu_npz,
        np.load(io.BytesIO(base64.b64decode(gpu_payload["artifact"])), allow_pickle=False) as gpu_npz,
    ):
        assert set(gpu_npz.files) == set(cpu_npz.files) == {"bitstrings", "probabilities"}
        np.testing.assert_array_equal(gpu_npz["bitstrings"], cpu_npz["bitstrings"])
        np.testing.assert_allclose(gpu_npz["probabilities"], cpu_npz["probabilities"], atol=1e-5)
