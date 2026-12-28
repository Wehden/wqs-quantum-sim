"""Tests for Increment 1 GPU admission, internal context handoff, and hardened callback validation."""
import base64
import io
import json
import os
import stat
import struct
import subprocess
import sys
import zipfile
import zlib

import numpy as np
import pytest
from fastapi.testclient import TestClient

from qsim import api, gpu_routing, settings, store, streams
from qsim.auth import digest

VALID_IMAGE = "registry.example.invalid/wqs/worker-qsim-cuda@sha256:" + ("a" * 64)
VALID_IMAGE_B = "registry.example.invalid/wqs/worker-qsim-cuda@sha256:" + ("c" * 64)
VALID_SHA = "b" * 64


def _make_qasm3(
    qubits: int = 26,
    two_qubit_gates: int = 750,
    *,
    header: str = "OPENQASM 3.0;",
    include: str = 'include "stdgates.inc";',
    inputs: str = "",
    classical: str = "",
    extra: str = "",
) -> str:
    lines = [header]
    if include:
        lines.append(include)
    if inputs:
        lines.append(inputs)
    lines.append(f"qubit[{qubits}] q;")
    if classical:
        lines.append(classical)
    for idx in range(qubits):
        lines.append(f"rx(0.125) q[{idx}];")
    for k in range(two_qubit_gates):
        a = k % (qubits - 1) if qubits > 1 else 0
        lines.append(f"cx q[{a}], q[{a + 1}];")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def _gpu_qasm3_body(
    qubits: int = 26,
    two_qubit_gates: int = 750,
    *,
    bitstrings: list[str] | None = None,
    bit_order: str = "big",
    bindings: dict | None = None,
    inputs: str = "",
    extra: str = "",
    for_generic: bool = False,
) -> dict:
    bs = bitstrings if bitstrings is not None else ["0" * qubits, "1" * qubits]
    body: dict = {
        "engine": "qsim",
        "operation": "basis_probabilities",
        "circuit": _make_qasm3(qubits=qubits, two_qubit_gates=two_qubit_gates, inputs=inputs, extra=extra),
        "bitstrings": bs,
        "bit_order": bit_order,
    }
    if bindings is not None:
        body["bindings"] = bindings
    if for_generic:
        body["input_format"] = "qasm3"
    return body


def _enable_gpu(
    monkeypatch,
    *,
    enabled: str = "1",
    image: str = VALID_IMAGE,
    native_sha: str = VALID_SHA,
    infra: str = "k8s",
) -> None:
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", enabled)
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", image)
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", native_sha)
    monkeypatch.setenv("QSIM_SKY_INFRA", infra)
    monkeypatch.delenv("QSIM_GPU_28Q_ENABLED", raising=False)
    monkeypatch.delenv("QSIM_GPU_30Q_ENABLED", raising=False)


def _auth(who: str = "alice") -> dict[str, str]:
    return {"Authorization": f"Bearer {who}-key"}


def _headers(key: str = "gpu-key-1", who: str = "alice") -> dict[str, str]:
    return {**_auth(who), "Idempotency-Key": key}


def _callback(job_id: str, *, protocol: str | None = None) -> dict[str, str]:
    token = (settings.DATA / job_id / "callback-token").read_text()
    hdrs = {"Authorization": f"Bearer {token}"}
    if protocol is not None:
        hdrs["X-WQSIM-Execution-Context"] = protocol
    return hdrs


def _valid_telemetry(
    tier_id: str = "qsim-gpu-26q-v1",
    native_sha: str = VALID_SHA,
    **overrides,
) -> dict:
    data = {
        "tier_id": tier_id,
        "native_module": "qsimcirq.qsim_cuda",
        "native_sha256": native_sha,
        "accelerator_model": "NVIDIA GeForce RTX 5060 Ti",
        "compute_capability": 12.0,
        "vram_total_mib": 16303.0,
        "vram_free_before_mib": 14800.0,
        "vram_free_after_mib": 14750.0,
        "rss_peak_kib": 512000,
        "compile_seconds": 0.42,
        "execution_seconds": 6.15,
        "elapsed_seconds": 6.89,
    }
    data.update(overrides)
    return data


def _valid_summary(
    bitstrings: list[str],
    probabilities: list[float],
    *,
    qubits: int = 26,
    bit_order: str = "big",
    **overrides,
) -> dict:
    summary = {
        "engine": "qsim 0.22.1",
        "importer": "cirq 1.7.0",
        "input_format": "qasm3",
        "operation": "basis_probabilities",
        "qubits": qubits,
        "bitstrings": bitstrings,
        "bit_order": bit_order,
        "probabilities": probabilities,
        "precision": "single",
        "compile_seconds": 0.12,
        "execution_seconds": 1.34,
        "elapsed_seconds": 1.46,
    }
    summary.update(overrides)
    return summary


def _make_npz_b64(
    bitstrings: list[str],
    probabilities: list[float] | np.ndarray,
    *,
    compressed: bool = True,
) -> str:
    buf = io.BytesIO()
    bs_arr = np.asarray(bitstrings)
    p_arr = np.asarray(probabilities, dtype=np.float64)
    if compressed:
        np.savez_compressed(buf, bitstrings=bs_arr, probabilities=p_arr)
    else:
        np.savez(buf, bitstrings=bs_arr, probabilities=p_arr)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_valid_gpu_completion(
    bitstrings: list[str] | None = None,
    probabilities: list[float] | None = None,
    *,
    bit_order: str = "big",
    compressed: bool = True,
) -> dict:
    bs = bitstrings if bitstrings is not None else ["0" * 26, "1" * 26]
    probs = probabilities if probabilities is not None else [0.25, 0.75]
    return {
        "status": "SUCCEEDED",
        "summary": _valid_summary(bs, probs, qubits=len(bs[0]), bit_order=bit_order),
        "artifact": _make_npz_b64(bs, probs, compressed=compressed),
        "telemetry": _valid_telemetry(),
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "TOKEN_FILE", tmp_path / "users.json")
    for var in (
        "QSIM_GPU_ROUTING_ENABLED",
        "QSIM_GPU_28Q_ENABLED",
        "QSIM_GPU_30Q_ENABLED",
        "QSIM_CUDA_WORKER_IMAGE",
        "QSIM_CUDA_NATIVE_SHA256",
        "QSIM_SKY_INFRA",
        "QSIM_GPU_30Q_INFRA",
        "QSIM_GPU_30Q_HOURLY_RATE_CENTS",
        "QSIM_GPU_30Q_RESERVE_CENTS",
        "QSIM_GPU_30Q_SPEND_CAP_CENTS",
    ):
        monkeypatch.delenv(var, raising=False)
    settings.TOKEN_FILE.write_text(
        json.dumps([{"id": who, "sha256": digest(who + "-key"), "active": True} for who in ("alice", "bob", "smoke")])
    )
    streams.connections.clear()
    with TestClient(api.app) as c:
        yield c
    streams.connections.clear()


def test_models_and_api_import_zero_native_simulators():
    code = (
        "import sys; import qsim.models, qsim.api; "
        "bad = {'cirq', 'qsimcirq', 'clifft', 'qiskit', 'qiskit_aer'} & set(sys.modules); "
        "assert not bad, bad"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_capabilities_uses_qsim_max_qubits_and_redacts_internal_gpu_fields(client, monkeypatch):
    caps = client.get("/api/capabilities", headers=_auth()).json()
    qsim_caps = caps["engines"]["qsim"]
    assert qsim_caps["max_qubits"] == 26
    raw = json.dumps(caps)
    for forbidden in ("RTX3060", "RTX5060TI", "RTX5080", "A100", "worker-qsim-cuda", "native_sha256", VALID_SHA):
        assert forbidden not in raw

    _enable_gpu(monkeypatch)
    caps_inc1 = client.get("/api/capabilities", headers=_auth()).json()
    assert caps_inc1["engines"]["qsim"]["max_qubits"] == 26
    raw_inc1 = json.dumps(caps_inc1)
    for forbidden in ("RTX3060", "RTX5060TI", "RTX5080", "worker-qsim-cuda", VALID_SHA, VALID_IMAGE):
        assert forbidden not in raw_inc1

    # Reflects settings.qsim_max_qubits() dynamically when tier toggles + valid configs are active
    monkeypatch.setenv("QSIM_GPU_28Q_ENABLED", "1")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 28
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", "bad-image-no-digest")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 26


@pytest.mark.parametrize(
    "extra_field",
    [
        {"backend": "cuda"},
        {"device": "GPU"},
        {"gpu": True},
        {"accelerator": "RTX5080"},
        {"accelerators": ["RTX5080"]},
        {"worker_image": VALID_IMAGE},
        {"tier": "qsim-gpu-26q-v1"},
        {"tier_id": "qsim-gpu-26q-v1"},
        {"execution_context": {}},
        {"profile_json": "{}"},
    ],
)
def test_client_override_fields_rejected_422_across_all_circuit_routes(client, monkeypatch, extra_field):
    _enable_gpu(monkeypatch)
    cases = [
        ("/api/jobs", {**_gpu_qasm3_body(for_generic=True), **extra_field}),
        ("/api/jobs/qasm3", {**_gpu_qasm3_body(), **extra_field}),
        (
            "/api/jobs/qasm2",
            {"engine": "qsim", "operation": "sample", "circuit": "OPENQASM 2.0; qreg q[1];", **extra_field},
        ),
        ("/api/jobs/stim", {"circuit": "M 0", **extra_field}),
    ]
    for route, payload in cases:
        resp = client.post(route, headers=_headers("override-check"), json=payload)
        assert resp.status_code == 422, (route, extra_field, resp.text)
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM job_dispatch").fetchone()[0] == 0


def test_increment1_preserves_65536_circuit_char_limit(client, monkeypatch):
    _enable_gpu(monkeypatch)
    oversized = "x" * 65537
    cases = [
        ("/api/jobs", {"engine": "qsim", "input_format": "qasm3", "operation": "basis_probabilities", "circuit": oversized, "bitstrings": ["0" * 26]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": oversized, "bitstrings": ["0" * 26]}),
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": oversized}),
        ("/api/jobs/stim", {"circuit": oversized}),
    ]
    for route, payload in cases:
        assert client.post(route, headers=_headers("cap-check"), json=payload).status_code == 422


def test_gpu_vs_cpu_routing_split_and_immutable_context_persistence(client, monkeypatch):
    _enable_gpu(monkeypatch)

    # Qualifying 26q QASM3 basis_probabilities with >= 600 multi-qubit gates -> GPU
    resp = client.post("/api/jobs/qasm3", headers=_headers("gpu-26q"), json=_gpu_qasm3_body())
    assert resp.status_code == 202, resp.text
    gpu_job = resp.json()["id"]

    # Directory 0o700 and callback-token 0o600
    job_dir = settings.DATA / gpu_job
    assert stat.S_IMODE(job_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((job_dir / "callback-token").stat().st_mode) == 0o600

    with store.connect() as db:
        dispatch = db.execute("SELECT profile_json, gpu_telemetry_json FROM job_dispatch WHERE job_id=?", (gpu_job,)).fetchone()
    assert dispatch is not None and dispatch["profile_json"] is not None
    assert dispatch["gpu_telemetry_json"] is None
    ctx = json.loads(dispatch["profile_json"])
    assert ctx["kind"] == "qsim-gpu"
    assert ctx["tier_id"] == "qsim-gpu-26q-v1"
    assert ctx["worker_profile"]["image"] == VALID_IMAGE
    assert ctx["worker_profile"]["native_sha256"] == VALID_SHA
    assert ctx["worker_profile"]["resources"]["accelerators"] == list(gpu_routing.INTERNAL_26Q_ACCELERATORS)
    assert ctx["worker_profile"]["isolation"]["address_space_bytes"] is None
    assert ctx["admission_summary"]["declared_qubits"] == 26
    assert ctx["admission_summary"]["multi_qubit_gate_statements"] == 750

    # Generic /api/jobs route with bound input also routes to GPU
    bound_body = _gpu_qasm3_body(
        inputs="input float[64] theta;",
        extra="rx(theta) q[0];",
        bindings={"theta": 0.5},
        for_generic=True,
    )
    resp_bound = client.post("/api/jobs", headers=_headers("gpu-26q-bound"), json=bound_body)
    assert resp_bound.status_code == 202, resp_bound.text
    with store.connect() as db:
        bound_dispatch = db.execute(
            "SELECT profile_json FROM job_dispatch WHERE job_id=?", (resp_bound.json()["id"],)
        ).fetchone()
    assert bound_dispatch is not None and json.loads(bound_dispatch["profile_json"])["kind"] == "qsim-gpu"

    # Non-qualifying circuit requests stay CPU (no GPU profile_json)
    cpu_cases = [
        ("cpu-24q", "/api/jobs/qasm3", _gpu_qasm3_body(qubits=24, two_qubit_gates=750)),
        ("cpu-26q-shallow", "/api/jobs/qasm3", _gpu_qasm3_body(qubits=26, two_qubit_gates=250)),
        ("cpu-26q-1q", "/api/jobs/qasm3", _gpu_qasm3_body(qubits=26, two_qubit_gates=0)),
        (
            "cpu-26q-custom-gate",
            "/api/jobs/qasm3",
            _gpu_qasm3_body(extra="gate mypair a, b { cx a, b; }\nmypair q[0], q[1];"),
        ),
        (
            "cpu-26q-binding-mismatch",
            "/api/jobs/qasm3",
            _gpu_qasm3_body(inputs="input float[64] theta;", bindings={}),
        ),
        (
            "cpu-26q-qasm2",
            "/api/jobs/qasm2",
            {
                "engine": "qsim",
                "operation": "basis_probabilities",
                "circuit": _make_qasm3(header="OPENQASM 2.0;", include='include "qelib1.inc";'),
                "bitstrings": ["0" * 26, "1" * 26],
            },
        ),
        (
            "cpu-26q-sample",
            "/api/jobs/qasm3",
            {
                "engine": "qsim",
                "operation": "sample",
                "circuit": _make_qasm3(classical="bit[26] c;", extra="c[0] = measure q[0];"),
                "shots": 10,
            },
        ),
        ("cpu-stim", "/api/jobs/stim", {"circuit": "H 0\nM 0"}),
    ]
    for key, route, payload in cpu_cases:
        r = client.post(route, headers=_headers(key), json=payload)
        assert r.status_code == 202, (key, r.text)
        jid = r.json()["id"]
        with store.connect() as db:
            row = db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (jid,)).fetchone()
        assert row is None or row["profile_json"] is None, key

    # Routing switch off -> qualifying 26q request routes to CPU
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "0")
    r_off = client.post("/api/jobs/qasm3", headers=_headers("gpu-disabled"), json=_gpu_qasm3_body())
    assert r_off.status_code == 202
    with store.connect() as db:
        row_off = db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (r_off.json()["id"],)).fetchone()
    assert row_off is None or row_off["profile_json"] is None


@pytest.mark.parametrize(
    "env_patch",
    [
        {"QSIM_CUDA_WORKER_IMAGE": ""},
        {"QSIM_CUDA_WORKER_IMAGE": "registry.example.invalid/wqs/worker-qsim-cuda:latest"},
        {"QSIM_CUDA_WORKER_IMAGE": "docker:" + VALID_IMAGE},
        {"QSIM_CUDA_NATIVE_SHA256": ""},
        {"QSIM_CUDA_NATIVE_SHA256": "not-a-sha256"},
        {"QSIM_CUDA_NATIVE_SHA256": "B" * 64},
        {"QSIM_SKY_INFRA": "runpod"},
        {"QSIM_SKY_INFRA": "aws/us-east-1"},
    ],
)
def test_fail_closed_503_on_missing_or_invalid_cuda_config_before_mkdir(client, monkeypatch, env_patch):
    _enable_gpu(monkeypatch)
    for k, v in env_patch.items():
        monkeypatch.setenv(k, v)

    before_entries = set(os.listdir(settings.DATA))
    resp = client.post("/api/jobs/qasm3", headers=_headers("bad-cuda-cfg"), json=_gpu_qasm3_body())
    assert resp.status_code == 503, (env_patch, resp.status_code, resp.text)
    assert resp.headers.get("Retry-After") == "60"

    # Zero silent CPU fallback, zero DB rows, zero job directory/callback-token created
    after_entries = set(os.listdir(settings.DATA))
    new_dirs = [name for name in (after_entries - before_entries) if (settings.DATA / name).is_dir()]
    assert new_dirs == []
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM job_idempotency").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM job_dispatch").fetchone()[0] == 0

    # Unrelated CPU circuit job still succeeds even when CUDA config is broken
    cpu_resp = client.post("/api/jobs/qasm3", headers=_headers("cpu-still-ok"), json=_gpu_qasm3_body(qubits=24))
    assert cpu_resp.status_code == 202


def test_idempotency_replay_invariant_across_routing_image_and_hold_toggles(client, monkeypatch):
    # 1. Enqueue GPU job with Image A
    _enable_gpu(monkeypatch, image=VALID_IMAGE)
    body = _gpu_qasm3_body()
    first = client.post("/api/jobs/qasm3", headers=_headers("gpu-idem"), json=body)
    assert first.status_code == 202
    assert first.headers["Idempotency-Replayed"] == "false"
    gpu_id = first.json()["id"]

    # Flip routing off, break image, set maintenance hold -> replay MUST succeed identically
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "0")
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", "")
    with store.connect() as db:
        db.execute("UPDATE release_control SET release='maint-1', smoke_owner='smoke' WHERE singleton=1")

    replay = client.post("/api/jobs", headers=_headers("gpu-idem"), json={**body, "input_format": "qasm3"})
    assert replay.status_code == 202
    assert replay.json()["id"] == gpu_id
    assert replay.headers["Idempotency-Replayed"] == "true"

    # Persisted immutable profile_json still holds original Image A
    with store.connect() as db:
        ctx = json.loads(db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (gpu_id,)).fetchone()[0])
    assert ctx["worker_profile"]["image"] == VALID_IMAGE

    # Conflicting request with same key -> 409 even during hold / broken config
    conflict = client.post(
        "/api/jobs/qasm3", headers=_headers("gpu-idem"), json={**body, "bit_order": "little"}
    )
    assert conflict.status_code == 409

    # Deleted job tombstone -> 410 even during hold / broken config
    with store.connect() as db:
        db.execute("DELETE FROM jobs WHERE id=?", (gpu_id,))
    assert client.post("/api/jobs/qasm3", headers=_headers("gpu-idem"), json=body).status_code == 410

    # 2. Enqueue CPU job while routing disabled, then enable routing with broken CUDA image -> replay still 202 CPU
    with store.connect() as db:
        db.execute("UPDATE release_control SET release='', smoke_owner='' WHERE singleton=1")
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "0")
    cpu_first = client.post("/api/jobs/qasm3", headers=_headers("cpu-then-gpu"), json=body)
    assert cpu_first.status_code == 202
    cpu_id = cpu_first.json()["id"]

    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "1")
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", "")
    cpu_replay = client.post("/api/jobs/qasm3", headers=_headers("cpu-then-gpu"), json=body)
    assert cpu_replay.status_code == 202
    assert cpu_replay.json()["id"] == cpu_id
    assert cpu_replay.headers["Idempotency-Replayed"] == "true"
    with store.connect() as db:
        assert db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (cpu_id,)).fetchone() is None


def test_maintenance_hold_precedes_cuda_config_check_and_allows_smoke_owner(client, monkeypatch):
    _enable_gpu(monkeypatch, image="")  # invalid CUDA config
    with store.connect() as db:
        db.execute("UPDATE release_control SET release='rel-1', smoke_owner='smoke' WHERE singleton=1")

    # Non-smoke user hits Step 2 (release maintenance), NOT Step 3 (CUDA config)
    non_smoke = client.post("/api/jobs/qasm3", headers=_headers("hold-alice", "alice"), json=_gpu_qasm3_body())
    assert non_smoke.status_code == 503
    assert non_smoke.headers.get("Retry-After") == "60"
    assert "Release maintenance" in non_smoke.json()["detail"]

    # Smoke owner bypasses Step 2 and hits Step 3 (CUDA config fail-closed)
    smoke_bad = client.post("/api/jobs/qasm3", headers=_headers("hold-smoke-bad", "smoke"), json=_gpu_qasm3_body())
    assert smoke_bad.status_code == 503
    assert smoke_bad.headers.get("Retry-After") == "60"
    assert "GPU routing configuration" in smoke_bad.json()["detail"]

    # Smoke owner succeeds when CUDA config is valid
    _enable_gpu(monkeypatch, image=VALID_IMAGE_B)
    smoke_ok = client.post("/api/jobs/qasm3", headers=_headers("hold-smoke-ok", "smoke"), json=_gpu_qasm3_body())
    assert smoke_ok.status_code == 202
    with store.connect() as db:
        ctx = json.loads(
            db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (smoke_ok.json()["id"],)).fetchone()[0]
        )
    assert ctx["worker_profile"]["image"] == VALID_IMAGE_B


def test_internal_input_job_protocol_header_for_cpu_and_gpu(client, monkeypatch):
    _enable_gpu(monkeypatch)
    gpu_id = client.post("/api/jobs/qasm3", headers=_headers("proto-gpu"), json=_gpu_qasm3_body()).json()["id"]
    cpu_id = client.post("/api/jobs/qasm3", headers=_headers("proto-cpu"), json=_gpu_qasm3_body(qubits=24)).json()["id"]

    # CPU job stays flat with or without protocol header
    cpu_no_hdr = client.get(f"/internal/jobs/{cpu_id}", headers=_callback(cpu_id))
    assert cpu_no_hdr.status_code == 200
    assert "execution_context" not in cpu_no_hdr.json()
    assert cpu_no_hdr.json()["engine"] == "qsim"

    cpu_v2 = client.get(f"/internal/jobs/{cpu_id}", headers=_callback(cpu_id, protocol="2"))
    assert cpu_v2.status_code == 200
    assert cpu_v2.json() == cpu_no_hdr.json()

    # GPU job requires X-WQSIM-Execution-Context: 2
    assert client.get(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id)).status_code == 400
    assert client.get(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id, protocol="1")).status_code == 400
    assert client.get(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id, protocol="bad")).status_code == 400

    gpu_v2 = client.get(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id, protocol="2"))
    assert gpu_v2.status_code == 200
    payload = gpu_v2.json()
    assert set(payload.keys()) == {"request", "execution_context"}
    assert payload["request"]["engine"] == "qsim"
    assert payload["execution_context"]["kind"] == "qsim-gpu"
    assert payload["execution_context"]["tier_id"] == "qsim-gpu-26q-v1"

    # Corrupted profile_json fails closed with 503
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET profile_json=? WHERE job_id=?", ("not-json", gpu_id))
    assert client.get(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id, protocol="2")).status_code == 503

    # Terminal GPU job returns 409
    assert client.post(f"/api/jobs/{gpu_id}/cancel", headers=_auth()).status_code == 202
    assert client.get(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id, protocol="2")).status_code == 409


def test_gpu_callback_success_roundtrip_redaction_and_private_telemetry(client, monkeypatch):
    _enable_gpu(monkeypatch)
    bs = ["0" * 26, "1" * 26]
    probs = [0.375, 0.625]
    gpu_id = client.post(
        "/api/jobs/qasm3",
        headers=_headers("cb-success"),
        json=_gpu_qasm3_body(bitstrings=bs, bit_order="little"),
    ).json()["id"]

    # RUNNING succeeds without telemetry
    assert client.post(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id), json={"status": "RUNNING"}).status_code == 200

    completion = _make_valid_gpu_completion(bs, probs, bit_order="little", compressed=True)
    # First SUCCEEDED + idempotent replay both return 200
    for _ in range(2):
        r = client.post(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id), json=completion)
        assert r.status_code == 200, r.text
        assert r.json() == {"status": "SUCCEEDED"}

    # Subsequent conflicting FAILED returns 409
    assert (
        client.post(
            f"/internal/jobs/{gpu_id}",
            headers=_callback(gpu_id),
            json={"status": "FAILED", "error": gpu_routing.GPU_CIRCUIT_ERRORS["cuda_runtime_error"]},
        ).status_code
        == 409
    )

    # Telemetry persisted privately in job_dispatch.gpu_telemetry_json
    with store.connect() as db:
        raw_tel = db.execute("SELECT gpu_telemetry_json FROM job_dispatch WHERE job_id=?", (gpu_id,)).fetchone()[0]
    assert raw_tel is not None
    saved_tel = json.loads(raw_tel)
    assert saved_tel["accelerator_model"] == "NVIDIA GeForce RTX 5060 Ti"
    assert saved_tel["native_sha256"] == VALID_SHA

    # Public GET /api/jobs/{id}, GET /api/jobs, and SSE events redact all private telemetry/infra fields
    pub = client.get(f"/api/jobs/{gpu_id}", headers=_auth()).json()
    assert pub["status"] == "SUCCEEDED"
    assert pub["error"] is None
    assert set(pub["summary"].keys()) == api._GPU_PROB_SUMMARY_KEYS
    assert pub["summary"]["bitstrings"] == bs
    assert pub["summary"]["probabilities"] == probs

    events_text = client.get(f"/api/jobs/{gpu_id}/events", headers=_auth()).text
    assert "event: result" in events_text
    for public_blob in (json.dumps(pub), json.dumps(client.get("/api/jobs", headers=_auth()).json()), events_text):
        for secret in (
            "gpu_telemetry",
            "telemetry",
            "accelerator_model",
            "RTX 5060",
            "vram_total_mib",
            "vram_free_before_mib",
            "compute_capability",
            "rss_peak_kib",
            "worker-qsim-cuda",
            VALID_SHA,
            "qsim-gpu-26q-v1",
            "execution_context",
        ):
            assert secret not in public_blob, secret

    # Result NPZ downloads cleanly and matches
    dl = client.get(f"/api/jobs/{gpu_id}/result", headers=_auth())
    assert dl.status_code == 200
    with np.load(io.BytesIO(dl.content), allow_pickle=False) as arrays:
        assert arrays["bitstrings"].tolist() == bs
        assert arrays["probabilities"].tolist() == pytest.approx(probs)


def test_gpu_callback_failed_allowlisted_error_and_partial_telemetry_redaction(client, monkeypatch):
    _enable_gpu(monkeypatch)
    # Case 1: FAILED with partial telemetry
    job1 = client.post("/api/jobs/qasm3", headers=_headers("cb-fail-1"), json=_gpu_qasm3_body()).json()["id"]
    partial_tel = {
        "tier_id": "qsim-gpu-26q-v1",
        "accelerator_model": "NVIDIA GeForce RTX 3060",
        "vram_total_mib": 12288.0,
        "vram_free_before_mib": 1024.0,
    }
    err_msg = gpu_routing.GPU_CIRCUIT_ERRORS["insufficient_vram"]
    r1 = client.post(
        f"/internal/jobs/{job1}",
        headers=_callback(job1),
        json={"status": "FAILED", "error": err_msg, "telemetry": partial_tel},
    )
    assert r1.status_code == 200, r1.text

    with store.connect() as db:
        saved = json.loads(db.execute("SELECT gpu_telemetry_json FROM job_dispatch WHERE job_id=?", (job1,)).fetchone()[0])
    assert saved == partial_tel

    pub = client.get(f"/api/jobs/{job1}", headers=_auth()).json()
    assert pub["status"] == "FAILED"
    assert pub["error"] == err_msg
    assert pub["summary"] is None
    events = client.get(f"/api/jobs/{job1}/events", headers=_auth()).text
    assert "RTX 3060" not in json.dumps(pub)
    assert "RTX 3060" not in events
    assert "vram_free_before_mib" not in events

    # Case 2: FAILED without telemetry
    job2 = client.post("/api/jobs/qasm3", headers=_headers("cb-fail-2"), json=_gpu_qasm3_body()).json()["id"]
    r2 = client.post(
        f"/internal/jobs/{job2}",
        headers=_callback(job2),
        json={"status": "FAILED", "error": gpu_routing.GPU_CIRCUIT_ERRORS["cuda_unavailable"]},
    )
    assert r2.status_code == 200
    with store.connect() as db:
        assert db.execute("SELECT gpu_telemetry_json FROM job_dispatch WHERE job_id=?", (job2,)).fetchone()[0] is None


def test_telemetry_rejected_422_on_running_cpu_and_physics_jobs(client, monkeypatch):
    _enable_gpu(monkeypatch)
    monkeypatch.setenv("QSIM_PHYSICS_ENABLED", "1")
    monkeypatch.setattr(settings, "WORKER_IMAGE", "registry.example.invalid/wqs/worker@sha256:" + ("d" * 64))

    gpu_id = client.post("/api/jobs/qasm3", headers=_headers("tel-gpu"), json=_gpu_qasm3_body()).json()["id"]
    cpu_id = client.post("/api/jobs/qasm3", headers=_headers("tel-cpu"), json=_gpu_qasm3_body(qubits=24)).json()["id"]
    phys_id = client.post(
        "/api/jobs/scqubits",
        headers=_headers("tel-phys"),
        json={
            "schema_version": 1,
            "operation": "spectrum",
            "evals_count": 4,
            "model": {"qubit": "Transmon", "params": {"EJ": 15.0, "EC": 0.3, "ng": 0.0, "ncut": 30}},
        },
    ).json()["id"]

    # RUNNING with telemetry (even empty dict) -> 422 on GPU, CPU, physics
    for jid in (gpu_id, cpu_id, phys_id):
        for tel in ({}, _valid_telemetry()):
            assert (
                client.post(
                    f"/internal/jobs/{jid}",
                    headers=_callback(jid),
                    json={"status": "RUNNING", "telemetry": tel},
                ).status_code
                == 422
            )

    # CPU job SUCCEEDED/FAILED with telemetry -> 422
    cpu_ok = {
        "status": "SUCCEEDED",
        "summary": _valid_summary(["0" * 24, "1" * 24], [0.5, 0.5], qubits=24),
        "artifact": _make_npz_b64(["0" * 24, "1" * 24], [0.5, 0.5]),
        "telemetry": _valid_telemetry(),
    }
    assert client.post(f"/internal/jobs/{cpu_id}", headers=_callback(cpu_id), json=cpu_ok).status_code == 422
    assert (
        client.post(
            f"/internal/jobs/{cpu_id}",
            headers=_callback(cpu_id),
            json={"status": "FAILED", "error": "boom", "telemetry": {}},
        ).status_code
        == 422
    )

    # Physics job FAILED/SUCCEEDED with telemetry -> 422
    assert (
        client.post(
            f"/internal/jobs/{phys_id}",
            headers=_callback(phys_id),
            json={"status": "FAILED", "error": "execution_failed: x", "telemetry": {}},
        ).status_code
        == 422
    )


def test_gpu_callback_negative_telemetry_errors_and_summaries(client, monkeypatch):
    _enable_gpu(monkeypatch)
    gpu_id = client.post("/api/jobs/qasm3", headers=_headers("cb-neg"), json=_gpu_qasm3_body()).json()["id"]
    base = _make_valid_gpu_completion()

    bad_payloads = [
        # Missing telemetry on SUCCEEDED
        {k: v for k, v in base.items() if k != "telemetry"},
        {**base, "telemetry": None},
        # Invalid telemetry fields
        {**base, "telemetry": {k: v for k, v in _valid_telemetry().items() if k != "elapsed_seconds"}},
        {**base, "telemetry": _valid_telemetry(compute_capability=7.0)},
        {**base, "telemetry": _valid_telemetry(accelerator_model="Tesla V100-PCIE-16GB")},
        {**base, "telemetry": _valid_telemetry(accelerator_model="RTX GPU-12345678")},
        {**base, "telemetry": _valid_telemetry(accelerator_model="RTX 0000:01:00.0")},
        {**base, "telemetry": _valid_telemetry(native_sha256="0" * 64)},
        {**base, "telemetry": _valid_telemetry(rss_peak_kib=True)},
        {**base, "telemetry": {**_valid_telemetry(), "hostname": "secret-node"}},
        # SUCCEEDED with error
        {**base, "error": "unexpected"},
        {**base, "error": ""},
        # Unallowlisted FAILED error / extra summary or artifact on FAILED
        {"status": "FAILED", "error": "raw cuda stderr: /dev/nvidia0"},
        {"status": "FAILED", "error": None},
        {"status": "FAILED", "error": gpu_routing.GPU_CIRCUIT_ERRORS["cuda_runtime_error"], "summary": {"a": 1}},
        {"status": "FAILED", "error": gpu_routing.GPU_CIRCUIT_ERRORS["cuda_runtime_error"], "artifact": base["artifact"]},
        # Invalid partial telemetry on FAILED
        {
            "status": "FAILED",
            "error": gpu_routing.GPU_CIRCUIT_ERRORS["cuda_runtime_error"],
            "telemetry": {"accelerator_model": "Tesla V100"},
        },
        # Summary mismatches and disallowed extra keys
        {**base, "summary": {**base["summary"], "accelerator_model": "RTX 5060 Ti"}},
        {**base, "summary": {k: v for k, v in base["summary"].items() if k != "precision"}},
        {**base, "summary": {**base["summary"], "qubits": 25}},
        {**base, "summary": {**base["summary"], "qubits": True}},
        {**base, "summary": {**base["summary"], "bitstrings": ["1" * 26, "0" * 26]}},
        {**base, "summary": {**base["summary"], "bit_order": "little"}},
        {**base, "summary": {**base["summary"], "precision": "double"}},
        {**base, "summary": {**base["summary"], "engine": "qsim 0.22.1 on host.local"}},
        {**base, "summary": {**base["summary"], "probabilities": [0.5, 0.5]}},
        {**base, "summary": {**base["summary"], "probabilities": [True, False]}},
        {**base, "summary": {**base["summary"], "elapsed_seconds": -0.1}},
        # RUNNING with stray summary/error
        {"status": "RUNNING", "error": "leak"},
        {"status": "RUNNING", "summary": {"leak": 1}},
    ]

    for idx, payload in enumerate(bad_payloads):
        resp = client.post(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id), json=payload)
        assert resp.status_code == 422, (idx, resp.status_code, resp.text)

    # Job remains QUEUED with no artifact and no telemetry stored
    assert client.get(f"/api/jobs/{gpu_id}", headers=_auth()).json()["status"] == "QUEUED"
    assert not (settings.DATA / gpu_id / "result.npz").exists()
    with store.connect() as db:
        assert db.execute("SELECT gpu_telemetry_json FROM job_dispatch WHERE job_id=?", (gpu_id,)).fetchone()[0] is None


def _build_zip_bytes(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data, comp in entries:
            zf.writestr(zipfile.ZipInfo(name), data, compress_type=comp)
    return buf.getvalue()


def _npy_bytes(arr: np.ndarray, *, allow_pickle: bool = False) -> bytes:
    buf = io.BytesIO()
    np.lib.format.write_array(buf, arr, allow_pickle=allow_pickle)
    return buf.getvalue()


def _patch_zip_flag_encrypted(raw: bytes) -> bytes:
    """Set bit 0 (encrypted) in both local file header and central directory header."""
    data = bytearray(raw)
    # Local file header general purpose bit flag at offset 6..8
    loc_flag = struct.unpack_from("<H", data, 6)[0] | 1
    struct.pack_into("<H", data, 6, loc_flag)
    # Central directory header signature PK\x01\x02 -> flag at +8..+10
    cd_pos = data.find(b"PK\x01\x02")
    assert cd_pos != -1
    cd_flag = struct.unpack_from("<H", data, cd_pos + 8)[0] | 1
    struct.pack_into("<H", data, cd_pos + 8, cd_flag)
    return bytes(data)


def _make_spoofed_zip_bomb(uncompressed_bytes: int = 3 * 1024 * 1024, fake_file_size: int = 128) -> bytes:
    """Craft a deflated ZIP where central directory file_size lies (< 2 MiB) but stream expands > 2 MiB."""
    bs_npy = _npy_bytes(np.asarray(["0" * 26, "1" * 26]))
    bomb_payload = b"\x00" * uncompressed_bytes
    raw = _build_zip_bytes([
        ("bitstrings.npy", bs_npy, zipfile.ZIP_DEFLATED),
        ("probabilities.npy", bomb_payload, zipfile.ZIP_DEFLATED),
    ])
    data = bytearray(raw)
    # Patch probabilities.npy uncompressed size in central directory (and local header) to fake_file_size
    needle = struct.pack("<I", uncompressed_bytes)
    pos = 0
    patched = 0
    while True:
        idx = data.find(needle, pos)
        if idx == -1:
            break
        struct.pack_into("<I", data, idx, fake_file_size)
        patched += 1
        pos = idx + 4
    assert patched >= 2
    return bytes(data)


def _make_oversized_npy_header(arr: np.ndarray) -> bytes:
    raw = bytearray(_npy_bytes(arr))
    # NPY v1.0: 6-byte magic + 2-byte version + 2-byte header_len + header
    assert raw[:6] == b"\x93NUMPY" and raw[6:8] == b"\x01\x00"
    orig_len = struct.unpack_from("<H", raw, 8)[0]
    header = bytes(raw[10 : 10 + orig_len]).rstrip(b"\n")
    body = bytes(raw[10 + orig_len :])
    # Pad header beyond 4096 bytes (keeping 64-byte alignment)
    pad = 4200 - len(header)
    new_header = header + (b" " * (pad - 1)) + b"\n"
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(new_header)) + new_header + body


def test_gpu_callback_preload_zip_and_npy_bounds_reject_before_np_load(client, monkeypatch):
    _enable_gpu(monkeypatch)
    gpu_id = client.post("/api/jobs/qasm3", headers=_headers("cb-zip-neg"), json=_gpu_qasm3_body()).json()["id"]
    base = _make_valid_gpu_completion()
    bs_npy = _npy_bytes(np.asarray(["0" * 26, "1" * 26]))
    probs_npy = _npy_bytes(np.asarray([0.25, 0.75], dtype=np.float64))

    bad_artifacts = [
        # Extra member
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_DEFLATED),
            ("probabilities.npy", probs_npy, zipfile.ZIP_DEFLATED),
            ("extra.npy", probs_npy, zipfile.ZIP_DEFLATED),
        ]),
        # Missing member
        _build_zip_bytes([("probabilities.npy", probs_npy, zipfile.ZIP_DEFLATED)]),
        # Duplicate member name
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_DEFLATED),
            ("bitstrings.npy", bs_npy, zipfile.ZIP_DEFLATED),
        ]),
        # Encrypted ZIP flag
        _patch_zip_flag_encrypted(
            _build_zip_bytes([
                ("bitstrings.npy", bs_npy, zipfile.ZIP_STORED),
                ("probabilities.npy", probs_npy, zipfile.ZIP_STORED),
            ])
        ),
        # Honest ZIP bomb (> 2 MiB uncompressed declared)
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_DEFLATED),
            ("probabilities.npy", b"\x00" * (3 * 1024 * 1024), zipfile.ZIP_DEFLATED),
        ]),
        # Spoofed-header ZIP bomb (declared 128 B, expands to 3 MiB)
        _make_spoofed_zip_bomb(3 * 1024 * 1024, 128),
        # Object dtype in probabilities.npy
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_STORED),
            ("probabilities.npy", _npy_bytes(np.array([object(), object()], dtype=object), allow_pickle=True), zipfile.ZIP_STORED),
        ]),
        # Wrong dtype float32
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_STORED),
            ("probabilities.npy", _npy_bytes(np.asarray([0.25, 0.75], dtype=np.float32)), zipfile.ZIP_STORED),
        ]),
        # Non-native big-endian float64
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_STORED),
            ("probabilities.npy", _npy_bytes(np.asarray([0.25, 0.75], dtype=">f8")), zipfile.ZIP_STORED),
        ]),
        # Bytes dtype S26 instead of Unicode U26 for bitstrings
        _build_zip_bytes([
            ("bitstrings.npy", _npy_bytes(np.asarray([b"0" * 26, b"1" * 26], dtype="S26")), zipfile.ZIP_STORED),
            ("probabilities.npy", probs_npy, zipfile.ZIP_STORED),
        ]),
        # Wrong shape
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_STORED),
            ("probabilities.npy", _npy_bytes(np.asarray([[0.25], [0.75]], dtype=np.float64)), zipfile.ZIP_STORED),
        ]),
        # Oversized NPY header > 4096 bytes
        _build_zip_bytes([
            ("bitstrings.npy", bs_npy, zipfile.ZIP_STORED),
            ("probabilities.npy", _make_oversized_npy_header(np.asarray([0.25, 0.75], dtype=np.float64)), zipfile.ZIP_STORED),
        ]),
    ]

    # Spy on api.np.load: none of the pre-load-invalid archives may ever reach np.load()!
    load_calls = 0
    real_load = api.np.load

    def spy_load(*args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(api.np, "load", spy_load)

    for idx, raw_zip in enumerate(bad_artifacts):
        payload = {**base, "artifact": base64.b64encode(raw_zip).decode("ascii")}
        resp = client.post(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id), json=payload)
        assert resp.status_code == 422, (idx, resp.status_code, resp.text)

    assert load_calls == 0, "Pre-load bounds must reject malicious NPZ archives before np.load()"

    # Also verify > 9 MiB raw artifact rejected before np.load()
    monkeypatch.setattr(api, "_GPU_MAX_NPZ_BYTES", 64)
    resp_big = client.post(f"/internal/jobs/{gpu_id}", headers=_callback(gpu_id), json=base)
    assert resp_big.status_code == 422
    assert load_calls == 0


def test_gpu_callback_terminal_guard_blocks_telemetry_on_concurrent_cancel(client, monkeypatch):
    _enable_gpu(monkeypatch)
    gpu_id = client.post("/api/jobs/qasm3", headers=_headers("cb-race"), json=_gpu_qasm3_body()).json()["id"]

    real_validate = api._validate_gpu_circuit_callback

    def racing_validate(*args, **kwargs):
        validated = real_validate(*args, **kwargs)
        # Simulate user cancelling the job after pre-validation, before BEGIN IMMEDIATE
        cancel_resp = client.post(f"/api/jobs/{gpu_id}/cancel", headers=_auth())
        assert cancel_resp.status_code == 202
        return validated

    monkeypatch.setattr(api, "_validate_gpu_circuit_callback", racing_validate)
    resp = client.post(
        f"/internal/jobs/{gpu_id}",
        headers=_callback(gpu_id),
        json=_make_valid_gpu_completion(),
    )
    assert resp.status_code == 409
    assert client.get(f"/api/jobs/{gpu_id}", headers=_auth()).json()["status"] == "CANCELLED"
    assert not (settings.DATA / gpu_id / "result.npz").exists()
    with store.connect() as db:
        assert db.execute("SELECT gpu_telemetry_json FROM job_dispatch WHERE job_id=?", (gpu_id,)).fetchone()[0] is None
