"""Tests for Increment 2 >26q admission, 131,072 char cap, 28q/30q tiers, spend ledger, and cloud retirement."""
import base64
import collections
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
import zipfile

import numpy as np
import pytest
from fastapi.testclient import TestClient

from qsim import api, controller, gpu_routing, managed_evidence, observability, settings, store, streams, worker
from qsim.auth import digest
from test_dispatch import ManagedTransport, Sky, dispatch, managed_tick
from test_gpu_controller_worker import FakeCudaDriver, _make_fake_native, _patch_gpu_runtime

VALID_IMAGE = "registry.example.invalid/wqs/worker-qsim-cuda@sha256:" + ("a" * 64)
VALID_SHA = "b" * 64


def _auth(who: str = "alice") -> dict[str, str]:
    return {"Authorization": f"Bearer {who}-key"}


def _headers(key: str, who: str = "alice") -> dict[str, str]:
    return {**_auth(who), "Idempotency-Key": key}


def _callback(job_id: str, *, protocol: str | None = None) -> dict[str, str]:
    token = (settings.DATA / job_id / "callback-token").read_text()
    hdrs = {"Authorization": f"Bearer {token}"}
    if protocol is not None:
        hdrs["X-WQSIM-Execution-Context"] = protocol
    return hdrs


def _pad_circuit(base: str, target_len: int) -> str:
    if len(base) >= target_len:
        return base
    pad = "\n// " + ("x" * (target_len - len(base) - 4))
    out = base + pad
    assert len(out) == target_len
    return out


def _make_qasm3(
    qubits: int,
    *,
    header: str = "OPENQASM 3.0;",
    include: str = 'include "stdgates.inc";',
    inputs: str = "",
    classical: str = "",
    extra: str = "",
    pad_to: int = 0,
) -> str:
    lines = [header]
    if include:
        lines.append(include)
    if inputs:
        lines.append(inputs)
    lines.append(f"qubit[{qubits}] q;")
    if classical:
        lines.append(classical)
    lines.append("x q[0];")
    if qubits >= 2:
        lines.append("cx q[0], q[1];")
    if extra:
        lines.append(extra)
    src = "\n".join(lines)
    return _pad_circuit(src, pad_to) if pad_to else src


def _make_qasm2_sample(
    qubits: int,
    *,
    classical_bits: int = 4,
    include: str = 'include "qelib1.inc";',
    extra: str = "",
    pad_to: int = 0,
) -> str:
    lines = ["OPENQASM 2.0;"]
    if include:
        lines.append(include)
    lines.append(f"qreg q[{qubits}];")
    if classical_bits > 0:
        lines.append(f"creg c[{classical_bits}];")
    lines.append("x q[0];")
    if extra:
        lines.append(extra)
    if classical_bits > 0:
        lines.append("measure q[0] -> c[0];")
    src = "\n".join(lines)
    return _pad_circuit(src, pad_to) if pad_to else src


def _make_qasm3_sample(
    qubits: int,
    *,
    classical_bits: int = 4,
    extra: str = "",
    pad_to: int = 0,
) -> str:
    classical = f"bit[{classical_bits}] c;" if classical_bits > 0 else ""
    meas = "c[0] = measure q[0];" if classical_bits > 0 else ""
    combined_extra = "\n".join(part for part in (extra, meas) if part)
    return _make_qasm3(qubits, classical=classical, extra=combined_extra, pad_to=pad_to)


def _enable_28q(
    monkeypatch,
    *,
    enabled: str = "1",
    enable_28q: str = "1",
    image: str = VALID_IMAGE,
    native_sha: str = VALID_SHA,
    infra: str = "k8s",
) -> None:
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", enabled)
    monkeypatch.setenv("QSIM_GPU_28Q_ENABLED", enable_28q)
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", image)
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", native_sha)
    monkeypatch.setenv("QSIM_SKY_INFRA", infra)
    monkeypatch.delenv("QSIM_GPU_30Q_ENABLED", raising=False)


def _enable_30q(
    monkeypatch,
    *,
    infra_30q: str = "runpod/us",
    accelerators: str = "A100-80GB",
    hourly_rate_cents: str = "360",
    reserve_cents: str = "100",
    spend_cap_cents: str = "250",
    max_inflight: str = "1",
    min_billable_seconds: str = "60",
    budget_epoch: str = "2026-12",
    image: str = VALID_IMAGE,
    native_sha: str = VALID_SHA,
) -> None:
    _enable_28q(monkeypatch, image=image, native_sha=native_sha)
    monkeypatch.setenv("QSIM_GPU_30Q_ENABLED", "1")
    monkeypatch.setenv("QSIM_GPU_30Q_INFRA", infra_30q)
    monkeypatch.setenv("QSIM_GPU_30Q_ACCELERATORS", accelerators)
    monkeypatch.setenv("QSIM_GPU_30Q_HOURLY_RATE_CENTS", hourly_rate_cents)
    monkeypatch.setenv("QSIM_GPU_30Q_RESERVE_CENTS", reserve_cents)
    monkeypatch.setenv("QSIM_GPU_30Q_SPEND_CAP_CENTS", spend_cap_cents)
    monkeypatch.setenv("QSIM_GPU_30Q_MAX_INFLIGHT", max_inflight)
    monkeypatch.setenv("QSIM_GPU_30Q_MIN_BILLABLE_SECONDS", min_billable_seconds)
    monkeypatch.setenv("QSIM_GPU_30Q_BUDGET_EPOCH", budget_epoch)


def _job_row(job_id: str):
    with store.connect() as db:
        return db.execute(
            "SELECT jobs.*, job_dispatch.* FROM jobs JOIN job_dispatch ON jobs.id=job_dispatch.job_id WHERE jobs.id=?",
            (job_id,),
        ).fetchone()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "TOKEN_FILE", tmp_path / "users.json")
    monkeypatch.setattr(settings, "WORKER_IMAGE", "registry.example.invalid/wqs/worker@sha256:" + ("f" * 64))
    for var in (
        "QSIM_GPU_ROUTING_ENABLED",
        "QSIM_GPU_28Q_ENABLED",
        "QSIM_GPU_30Q_ENABLED",
        "QSIM_CUDA_WORKER_IMAGE",
        "QSIM_CUDA_NATIVE_SHA256",
        "QSIM_SKY_INFRA",
        "QSIM_GPU_30Q_INFRA",
        "QSIM_GPU_30Q_ACCELERATORS",
        "QSIM_GPU_30Q_HOURLY_RATE_CENTS",
        "QSIM_GPU_30Q_RESERVE_CENTS",
        "QSIM_GPU_30Q_SPEND_CAP_CENTS",
        "QSIM_GPU_30Q_MAX_INFLIGHT",
        "QSIM_GPU_30Q_MIN_BILLABLE_SECONDS",
        "QSIM_GPU_30Q_BUDGET_EPOCH",
    ):
        monkeypatch.delenv(var, raising=False)
    settings.TOKEN_FILE.write_text(
        json.dumps([{"id": who, "sha256": digest(who + "-key"), "active": True} for who in ("alice", "bob")])
    )
    streams.connections.clear()
    with TestClient(api.app) as c:
        yield c
    streams.connections.clear()


# ---------------------------------------------------------------------------
# 1. Zero native simulator imports & 65,536 vs 131,072 char cap enforcement
# ---------------------------------------------------------------------------


def test_models_and_api_still_import_zero_native_simulators():
    code = (
        "import sys; import qsim.models, qsim.api; "
        "bad = {'cirq', 'qsimcirq', 'clifft', 'qiskit', 'qiskit_aer'} & set(sys.modules); "
        "assert not bad, bad"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_circuit_char_caps_65536_vs_131072_across_engines_and_widths(client, monkeypatch):
    _enable_30q(monkeypatch, max_inflight="10", spend_cap_cents="10000")

    # 1. Stim, clifft, aer, and <=26q qsim MUST remain strictly capped at 65,536 chars.
    oversized_65k = _make_qasm3(26, pad_to=65537)
    oversized_q2_26 = _make_qasm2_sample(26, pad_to=65537)
    rejected_over_65k = [
        ("/api/jobs/stim", {"circuit": "M 0\n" + (" " * 65533)}),
        ("/api/jobs", {"engine": "clifft", "input_format": "stim", "operation": "sample", "circuit": "M 0\n" + (" " * 65533)}),
        ("/api/jobs/qasm2", {"engine": "clifft", "operation": "basis_probabilities", "circuit": _make_qasm2_sample(2, classical_bits=0, pad_to=65537), "bitstrings": ["00"]}),
        ("/api/jobs/qasm2", {"engine": "clifft", "operation": "basis_probabilities", "circuit": _make_qasm2_sample(28, classical_bits=0, pad_to=65537), "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm2", {"engine": "aer", "operation": "sample", "circuit": oversized_q2_26, "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "aer", "operation": "sample", "circuit": _make_qasm3_sample(26, pad_to=65537), "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": oversized_65k, "bitstrings": ["0" * 26]}),
        ("/api/jobs", {"engine": "qsim", "input_format": "qasm3", "operation": "basis_probabilities", "circuit": oversized_65k, "bitstrings": ["0" * 26]}),
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": oversized_q2_26, "shots": 10}),
        # >65536 on 28q with unterminated comment/string, wrong header, bad include, or ^ MUST fail 422!
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, pad_to=65537) + "\n/* unclosed", "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, pad_to=65537) + '\ninclude "unterminated', "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, header="OPENQASM 2.0;", pad_to=65537), "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28, pad_to=65537), "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, include='include "evil.inc";', pad_to=65537), "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28, extra="rx(2^3) q[0];", pad_to=65537), "shots": 10}),
        # >131072 rejected even on verified 28q and 30q!
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, pad_to=131073), "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30, pad_to=131073), "bitstrings": ["0" * 30]}),
    ]
    for idx, (route, payload) in enumerate(rejected_over_65k):
        resp = client.post(route, headers=_headers(f"cap-bad-{idx}"), json=payload)
        assert resp.status_code == 422, (idx, route, resp.status_code, resp.text)

    # 2. Verified 27-28q and 29-30q qsim circuits up to exact 131,072 chars MUST be admitted!
    accepted_131k = [
        ("cap-ok-27p", "/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(27, pad_to=131072), "bitstrings": ["0" * 27]}),
        ("cap-ok-28p", "/api/jobs", {"engine": "qsim", "input_format": "qasm3", "operation": "basis_probabilities", "circuit": _make_qasm3(28, pad_to=131072), "bitstrings": ["0" * 28]}),
        ("cap-ok-28s2", "/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm2_sample(28, pad_to=131072), "shots": 16}),
        ("cap-ok-28s3", "/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28, pad_to=131072), "shots": 16}),
        ("cap-ok-30p", "/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30, pad_to=131072), "bitstrings": ["0" * 30]}),
    ]
    for key, route, payload in accepted_131k:
        resp = client.post(route, headers=_headers(key), json=payload)
        assert resp.status_code == 202, (key, resp.status_code, resp.text)


# ---------------------------------------------------------------------------
# 2. Structural >26q validation & custom gate allowance
# ---------------------------------------------------------------------------


def test_structural_gt26q_rejections_and_custom_gates_permitted(client, monkeypatch):
    _enable_30q(monkeypatch, max_inflight="10", spend_cap_cents="10000")

    bad_cases = [
        # >30q
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(31), "bitstrings": ["0" * 31]}),
        # Aer >26q (when declared)
        ("/api/jobs/qasm2", {"engine": "aer", "operation": "sample", "circuit": _make_qasm2_sample(27), "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "aer", "operation": "sample", "circuit": _make_qasm3_sample(28), "shots": 10}),
        # qasm2 basis_probabilities >26q
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm2_sample(28, classical_bits=0), "bitstrings": ["0" * 28]}),
        # 27-28q sample shots > 4096
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm2_sample(28), "shots": 4097}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(27), "shots": 4097}),
        # 29-30q sample rejected
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm2_sample(29), "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(30), "shots": 10}),
        # basis_probabilities bitstring width mismatch, classical bits != 0, or non-unitary/control
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28), "bitstrings": ["0" * 27]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, classical="bit[1] c;"), "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, extra="reset q[0];"), "bitstrings": ["0" * 28]}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30, extra="measure q[0];"), "bitstrings": ["0" * 30]}),
        # sample with declared_classical < 1 or classical * shots > 1_000_000
        ("/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm2_sample(28, classical_bits=0), "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28, classical_bits=0), "shots": 10}),
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28, classical_bits=250), "shots": 4096}),
        # Binding mismatch on 28q qasm3
        ("/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, inputs="input float[64] theta;", extra="rx(theta) q[0];"), "bitstrings": ["0" * 28], "bindings": {}}),
    ]
    for idx, (route, payload) in enumerate(bad_cases):
        resp = client.post(route, headers=_headers(f"struct-bad-{idx}"), json=payload)
        assert resp.status_code == 422, (idx, route, resp.status_code, resp.text)

    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    # Clifft qasm2 supports up to 4,096 qubits on CPU (<= 65,536 chars) with profile_json IS NULL.
    for width in (27, 100):
        resp_clifft = client.post(
            "/api/jobs/qasm2",
            headers=_headers(f"clifft-{width}q"),
            json={
                "engine": "clifft",
                "operation": "basis_probabilities",
                "circuit": _make_qasm2_sample(width, classical_bits=0),
                "bitstrings": ["0" * width],
            },
        )
        assert resp_clifft.status_code == 202, (width, resp_clifft.text)
        cid = resp_clifft.json()["id"]
        with store.connect() as db:
            row = db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (cid,)).fetchone()
        assert row is None or row["profile_json"] is None

    # Custom gate definitions permitted on 27-28q (probs + sample) and 29-30q (probs), and shots=4096 passes!
    custom_gate = "gate mypair a, b { cx a, b; }\nmypair q[0], q[1];"
    good_cases = [
        ("cg-28p", "/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28, extra=custom_gate), "bitstrings": ["0" * 28]}, "qsim-gpu-28q-v1"),
        ("cg-28s2", "/api/jobs/qasm2", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm2_sample(28, extra=custom_gate), "shots": 4096}, "qsim-gpu-28q-v1"),
        ("cg-28s3", "/api/jobs/qasm3", {"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28, extra=custom_gate), "shots": 4096}, "qsim-gpu-28q-v1"),
        ("cg-30p", "/api/jobs/qasm3", {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30, extra=custom_gate), "bitstrings": ["0" * 30]}, "qsim-gpu-30q-v1"),
    ]
    for key, route, payload, expected_tier in good_cases:
        resp = client.post(route, headers=_headers(key), json=payload)
        assert resp.status_code == 202, (key, resp.text)
        jid = resp.json()["id"]
        ctx = json.loads(dispatch(jid)["profile_json"])
        assert ctx["tier_id"] == expected_tier


# ---------------------------------------------------------------------------
# 3. 28q & 30q tier gating, capabilities, config validation, and spend ledger
# ---------------------------------------------------------------------------


def test_28q_tier_gating_and_fail_closed_cuda_config(client, monkeypatch):
    # Disabled by default -> max_qubits == 26 and 27-28q rejected 422 before queueing
    _enable_28q(monkeypatch, enable_28q="0")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 26
    r_disabled = client.post(
        "/api/jobs/qasm3",
        headers=_headers("28q-off"),
        json={"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28), "bitstrings": ["0" * 28]},
    )
    assert r_disabled.status_code == 422

    # Enabled with broken CUDA config -> fail closed 503 Retry-After: 60 (zero silent CPU fallback)
    _enable_28q(monkeypatch, enable_28q="1", image="not-a-digest")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 26
    before_dirs = set(os.listdir(settings.DATA))
    r_bad = client.post(
        "/api/jobs/qasm3",
        headers=_headers("28q-bad-cfg"),
        json={"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28), "bitstrings": ["0" * 28]},
    )
    assert r_bad.status_code == 503
    assert r_bad.headers.get("Retry-After") == "60"
    assert [n for n in (set(os.listdir(settings.DATA)) - before_dirs) if (settings.DATA / n).is_dir()] == []
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    # Valid 28q config -> max_qubits == 28, routes to qsim-gpu-28q-v1 with internal >=16 GiB accelerators
    _enable_28q(monkeypatch, enable_28q="1")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 28
    r_ok = client.post(
        "/api/jobs/qasm3",
        headers=_headers("28q-ok"),
        json={"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(28), "bitstrings": ["0" * 28]},
    )
    assert r_ok.status_code == 202, r_ok.text
    ctx = json.loads(dispatch(r_ok.json()["id"])["profile_json"])
    assert ctx["tier_id"] == "qsim-gpu-28q-v1"
    assert ctx["worker_profile"]["resources"]["accelerators"] == ["RTX5060TI", "RTX5080"]
    assert ctx["worker_profile"]["execution"]["min_free_vram_mib"] == 4096
    assert ctx["worker_profile"]["execution"]["max_circuit_chars"] == 131072
    assert ctx["worker_profile"]["execution"]["max_fused_gate_size"] == {"basis_probabilities": 4, "sample": 2}
    with store.connect() as db:
        # 28q does NOT create a spend ledger row
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger").fetchone()[0] == 0


def test_30q_disabled_default_bad_config_inflight_and_spend_cap_fail_closed(client, monkeypatch):
    # Disabled by default -> max_qubits <= 28 and 29-30q rejected 422
    _enable_28q(monkeypatch)
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 28
    body_30 = {
        "engine": "qsim",
        "operation": "basis_probabilities",
        "circuit": _make_qasm3(30),
        "bitstrings": ["0" * 30],
    }
    assert client.post("/api/jobs/qasm3", headers=_headers("30q-off"), json=body_30).status_code == 422

    # 30q enabled while 28q disabled -> capabilities max_qubits == 26 and 30q rejected 422 with zero ledger rows
    _enable_30q(monkeypatch)
    monkeypatch.setenv("QSIM_GPU_28Q_ENABLED", "0")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 26
    assert client.post("/api/jobs/qasm3", headers=_headers("30q-no-28q"), json=body_30).status_code == 422
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger").fetchone()[0] == 0

    # Enabled with missing/invalid config -> fail closed 503 Retry-After: 300 before mkdir
    bad_patches = [
        {"QSIM_GPU_30Q_INFRA": ""},
        {"QSIM_GPU_30Q_INFRA": "aws/us-east-1"},
        {"QSIM_GPU_30Q_ACCELERATORS": "V100"},
        {"QSIM_GPU_30Q_HOURLY_RATE_CENTS": "0"},
        {"QSIM_GPU_30Q_RESERVE_CENTS": ""},
        {"QSIM_GPU_30Q_SPEND_CAP_CENTS": "0"},
        {"QSIM_CUDA_WORKER_IMAGE": "worker:latest"},
    ]
    for idx, patch in enumerate(bad_patches):
        _enable_30q(monkeypatch)
        for k, v in patch.items():
            monkeypatch.setenv(k, v)
        before_dirs = set(os.listdir(settings.DATA))
        resp = client.post("/api/jobs/qasm3", headers=_headers(f"30q-bad-{idx}"), json=body_30)
        assert resp.status_code == 503, (patch, resp.status_code, resp.text)
        assert resp.headers.get("Retry-After") == "300"
        assert [n for n in (set(os.listdir(settings.DATA)) - before_dirs) if (settings.DATA / n).is_dir()] == []

    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger").fetchone()[0] == 0

    # Valid 30q config -> max_qubits == 30, atomic ledger reservation, in-flight & spend cap enforcement
    _enable_30q(monkeypatch, max_inflight="1", reserve_cents="100", spend_cap_cents="250", hourly_rate_cents="360", min_billable_seconds="60")
    assert client.get("/api/capabilities", headers=_auth()).json()["engines"]["qsim"]["max_qubits"] == 30

    r1 = client.post("/api/jobs/qasm3", headers=_headers("30q-1"), json=body_30)
    assert r1.status_code == 202, r1.text
    j1 = r1.json()["id"]
    ctx1 = json.loads(dispatch(j1)["profile_json"])
    assert ctx1["tier_id"] == "qsim-gpu-30q-v1"
    assert ctx1["worker_profile"]["resources"]["infra"] == "runpod/us"
    assert ctx1["worker_profile"]["resources"]["accelerators"] == ["A100-80GB"]
    assert ctx1["worker_profile"]["execution"]["min_free_vram_mib"] == 12288

    with store.connect() as db:
        row1 = db.execute("SELECT * FROM gpu_spend_ledger WHERE job_id=?", (j1,)).fetchone()
    assert row1 is not None
    assert row1["tier_id"] == "qsim-gpu-30q-v1"
    assert row1["budget_epoch"] == "2026-12"
    assert row1["reserved_cents"] == 100
    assert row1["hourly_rate_cents"] == 360
    assert row1["min_billable_seconds"] == 60
    assert row1["settled_cents"] is None and row1["settled_at"] is None

    # In-flight cap (max_inflight=1) rejects 2nd concurrent 30q job with 503 Retry-After: 300
    before_dirs = set(os.listdir(settings.DATA))
    r_sat = client.post("/api/jobs/qasm3", headers=_headers("30q-sat"), json=body_30)
    assert r_sat.status_code == 503
    assert r_sat.headers.get("Retry-After") == "300"
    assert [n for n in (set(os.listdir(settings.DATA)) - before_dirs) if (settings.DATA / n).is_dir()] == []

    # Raising max_inflight lets job 2 reserve (100+100=200 <= 250), but job 3 hits spend cap (200+100=300 > 250)
    monkeypatch.setenv("QSIM_GPU_30Q_MAX_INFLIGHT", "5")
    r2 = client.post("/api/jobs/qasm3", headers=_headers("30q-2"), json=body_30)
    assert r2.status_code == 202
    r3 = client.post("/api/jobs/qasm3", headers=_headers("30q-3"), json=body_30)
    assert r3.status_code == 503
    assert r3.headers.get("Retry-After") == "300"

    # Idempotent replay of 30q-1 MUST still succeed even while budget is exhausted and 30q is disabled!
    monkeypatch.setenv("QSIM_GPU_30Q_ENABLED", "0")
    replay = client.post("/api/jobs/qasm3", headers=_headers("30q-1"), json=body_30)
    assert replay.status_code == 202
    assert replay.json()["id"] == j1
    assert replay.headers["Idempotency-Replayed"] == "true"
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger").fetchone()[0] == 2


def test_delete_non_refund_and_90_day_gpu_spend_ledger_retention(client, monkeypatch):
    _enable_30q(monkeypatch, max_inflight="5", reserve_cents="100", spend_cap_cents="250")
    fake_sky = Sky()
    monkeypatch.setattr(controller, "sky_client", lambda: fake_sky)
    body_30 = {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30), "bitstrings": ["0" * 30]}

    j1 = client.post("/api/jobs/qasm3", headers=_headers("del-1"), json=body_30).json()["id"]
    now = time.time()
    # Mark job terminal + cleaned and settle spend to 200 cents (leaving only 50 cents < 100 reserve).
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='SUCCEEDED', cleaned=1, updated=? WHERE id=?", (now, j1))
        db.execute("UPDATE gpu_spend_ledger SET settled_cents=200, settled_at=? WHERE job_id=?", (now, j1))

    # DELETE /api/jobs/{id} deletes job row but NEVER deletes or refunds gpu_spend_ledger!
    assert client.delete(f"/api/jobs/{j1}", headers=_auth()).status_code == 204
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE id=?", (j1,)).fetchone()[0] == 0
        assert db.execute("SELECT settled_cents FROM gpu_spend_ledger WHERE job_id=?", (j1,)).fetchone()[0] == 200

    # Budget remains exhausted -> new 30q job rejected 503!
    assert client.post("/api/jobs/qasm3", headers=_headers("del-2"), json=body_30).status_code == 503

    # Add an unsettled row to verify retention NEVER deletes unsettled ledger rows.
    with store.connect() as db:
        db.execute(
            "INSERT INTO gpu_spend_ledger(job_id, tier_id, budget_epoch, reserved_cents, hourly_rate_cents, "
            "min_billable_seconds, settled_cents, created, settled_at) VALUES (?, 'qsim-gpu-30q-v1', '2026-12', 100, 360, 60, NULL, ?, NULL)",
            ("unsettled-old", now - 200 * 86400),
        )

    # At +31 days (past 30-day jobs retention, within 90-day ledger retention): ledger row MUST remain.
    monkeypatch.setattr(controller.time, "time", lambda: now + 31 * 86400)
    controller.tick()
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger WHERE job_id=?", (j1,)).fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger WHERE job_id='unsettled-old'").fetchone()[0] == 1

    # At +91 days (past 90-day settled retention): settled row is pruned, unsettled row still kept.
    monkeypatch.setattr(controller.time, "time", lambda: now + 91 * 86400)
    controller.tick()
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger WHERE job_id=?", (j1,)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger WHERE job_id='unsettled-old'").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 4. Controller 28q/30q task_config & atomic spend settlement
# ---------------------------------------------------------------------------


def test_controller_28q_and_30q_task_config_k8s_vs_runpod(client, monkeypatch):
    import sky

    _enable_30q(monkeypatch, infra_30q="runpod/us", accelerators="A100-80GB", max_inflight="5", spend_cap_cents="1000")
    j28 = client.post(
        "/api/jobs/qasm3",
        headers=_headers("tc-28"),
        json={"engine": "qsim", "operation": "sample", "circuit": _make_qasm3_sample(28), "shots": 16},
    ).json()["id"]
    j30_cloud = client.post(
        "/api/jobs/qasm3",
        headers=_headers("tc-30-cloud"),
        json={"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30), "bitstrings": ["0" * 30]},
    ).json()["id"]
    monkeypatch.setenv("QSIM_GPU_30Q_INFRA", "k8s/cluster-a")
    j30_k8s = client.post(
        "/api/jobs/qasm3",
        headers=_headers("tc-30-k8s"),
        json={"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30), "bitstrings": ["0" * 30]},
    ).json()["id"]

    cfg28 = controller.task_config(_job_row(j28))
    assert cfg28["resources"]["infra"] == "k8s"
    assert cfg28["resources"]["any_of"] == [{"accelerators": "RTX5060TI:1"}, {"accelerators": "RTX5080:1"}]
    assert "kubernetes" in cfg28["config"]
    assert "V100" not in json.dumps(cfg28)
    assert isinstance(sky.Task.from_yaml_config(deepcopy(cfg28)).resources, set)

    cfg30_cloud = controller.task_config(_job_row(j30_cloud))
    assert cfg30_cloud["resources"]["infra"] == "runpod/us"
    assert cfg30_cloud["resources"]["any_of"] == [{"accelerators": "A100-80GB:1"}]
    assert cfg30_cloud["resources"]["use_spot"] is False
    assert "config" not in cfg30_cloud  # K8s-only pod_config omitted on runpod!
    assert "QSIM_EXECUTION_CONTEXT" in cfg30_cloud["envs"]
    assert "sudo -n -H -u qsim --preserve-env=" in cfg30_cloud["run"]
    assert isinstance(sky.Task.from_yaml_config(deepcopy(cfg30_cloud)).resources, set)

    # Verify submit_managed strips QSIM_JOB_TOKEN into --secret on runpod too!
    cli = controller.ManagedCLI("https://sky.example.invalid", "default", "16b12ac3", "test-wqs")
    transport = ManagedTransport()
    import threading
    mid_lock = threading.Lock()
    next_mid = [100]

    def assign_mid(args, env):
        with mid_lock:
            next_mid[0] += 1
            transport.launch_output = {"job_ids": [next_mid[0]]}

    transport.on_launch = assign_mid
    monkeypatch.setattr(controller.subprocess, "run", transport)
    token = (settings.DATA / j30_cloud / "callback-token").read_text()

    def on_launch(args, env):
        assert "--secret" in args and args[args.index("--secret") + 1] == "QSIM_JOB_TOKEN"
        assert env["QSIM_JOB_TOKEN"] == token
        raw = Path(args[-1]).read_text()
        assert token not in raw
        assert "pod_config" not in raw

    transport.on_launch = on_launch
    controller.submit_managed(cli, _job_row(j30_cloud))
    assert transport.calls == ["launch"]

    cfg30_k8s = controller.task_config(_job_row(j30_k8s))
    assert cfg30_k8s["resources"]["infra"] == "k8s/cluster-a"
    assert cfg30_k8s["config"]["kubernetes"]["set_pod_resource_limits"] is True


def test_controller_immutable_rate_settlement_missing_timing_and_prelaunch_cancel(client, monkeypatch):
    _enable_30q(
        monkeypatch,
        max_inflight="10",
        hourly_rate_cents="360",
        reserve_cents="150",
        spend_cap_cents="5000",
        min_billable_seconds="60",
    )
    fake_sky = Sky()
    monkeypatch.setattr(controller, "sky_client", lambda: fake_sky)
    cli = controller.ManagedCLI("https://sky.example.invalid", "default", "16b12ac3", "test-wqs")
    transport = ManagedTransport()
    import threading
    mid_lock = threading.Lock()
    next_mid = [100]

    def assign_mid(args, env):
        with mid_lock:
            next_mid[0] += 1
            transport.launch_output = {"job_ids": [next_mid[0]]}

    transport.on_launch = assign_mid
    monkeypatch.setattr(controller.subprocess, "run", transport)

    body_30 = {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30), "bitstrings": ["0" * 30]}
    j_min = client.post("/api/jobs/qasm3", headers=_headers("settle-min"), json=body_30).json()["id"]
    j_dur = client.post("/api/jobs/qasm3", headers=_headers("settle-dur"), json=body_30).json()["id"]
    j_span = client.post("/api/jobs/qasm3", headers=_headers("settle-span"), json=body_30).json()["id"]
    j_miss = client.post("/api/jobs/qasm3", headers=_headers("settle-miss"), json=body_30).json()["id"]

    # Launch all 4 via Managed Jobs deterministically with distinct managed IDs.
    for jid in (j_min, j_dur, j_span, j_miss):
        controller.submit_managed(cli, _job_row(jid))
    assert len(transport.calls) == 4

    # Mutate controller env rates AFTER admission: settlement MUST still use immutable row rates (360, 60, 150)!
    monkeypatch.setenv("QSIM_GPU_30Q_HOURLY_RATE_CENTS", "99999")
    monkeypatch.setenv("QSIM_GPU_30Q_MIN_BILLABLE_SECONDS", "3600")
    monkeypatch.setenv("QSIM_GPU_30Q_RESERVE_CENTS", "9999")

    def qrow(jid, status, **timing):
        d = dispatch(jid)
        return {
            "job_name": d["managed_name"],
            "job_id": d["managed_id"],
            "task_id": 0,
            "workspace": "default",
            "user_hash": None,
            "status": status,
            **timing,
        }

    transport.queue_rows = [
        # min_billable_seconds wins: max(10, 20, 60) = 60s -> ceil(60*360/3600) = 6 cents
        qrow(j_min, "SUCCEEDED", job_duration=10, submitted_at=100, end_at=120),
        # job_duration wins: max(300, 100, 60) = 300s -> ceil(300*360/3600) = 30 cents
        qrow(j_dur, "FAILED", job_duration=300, submitted_at=100, end_at=200),
        # end_at - submitted_at wins: max(100, 400, 60) = 400s -> ceil(400*360/3600) = 40 cents
        qrow(j_span, "CANCELLED", job_duration=100, submitted_at=100, end_at=500),
        # missing timing -> falls back to reserved_cents = 150 (never 0!)
        qrow(j_miss, "FAILED_NO_RESOURCE", job_duration=None, submitted_at=100, end_at=None),
    ]
    managed_tick(cli, new=True)

    with store.connect() as db:
        settled = {
            r["job_id"]: (r["settled_cents"], r["settled_at"])
            for r in db.execute("SELECT job_id, settled_cents, settled_at FROM gpu_spend_ledger")
        }
    assert settled[j_min][0] == 6 and settled[j_min][1] is not None
    assert settled[j_dur][0] == 30 and settled[j_dur][1] is not None
    assert settled[j_span][0] == 40 and settled[j_span][1] is not None
    assert settled[j_miss][0] == 150 and settled[j_miss][1] is not None

    # Pre-launch cancel in managed mode AND legacy mode both settle unlaunched rows to 0 cents!
    monkeypatch.setenv("QSIM_GPU_30Q_RESERVE_CENTS", "150")
    for mode_label, route_managed, use_cli in [("managed", True, cli), ("legacy", False, None)]:
        j_cancel = client.post("/api/jobs/qasm3", headers=_headers(f"pre-cancel-{mode_label}"), json=body_30).json()["id"]
        assert client.post(f"/api/jobs/{j_cancel}/cancel", headers=_auth()).status_code == 202
        if use_cli is not None:
            managed_tick(use_cli, new=route_managed)
        else:
            controller.tick(managed=None, route_managed=False)
        with store.connect() as db:
            row = db.execute("SELECT settled_cents, settled_at FROM gpu_spend_ledger WHERE job_id=?", (j_cancel,)).fetchone()
            assert row["settled_cents"] == 0 and row["settled_at"] is not None
            assert db.execute("SELECT cleaned FROM jobs WHERE id=?", (j_cancel,)).fetchone()[0] == 1
        assert not (settings.DATA / j_cancel / "callback-token").exists()

    # DEF-05: cleanup_job() directly settles unlaunched row (managed_id IS NULL and launch_id IS NULL) to 0 cents!
    j_clean = client.post("/api/jobs/qasm3", headers=_headers("cleanup-unlaunched"), json=body_30).json()["id"]
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='CANCELLED', started=1.0 WHERE id=?", (j_clean,))
    controller.cleanup_job(fake_sky, _job_row(j_clean))
    with store.connect() as db:
        row = db.execute("SELECT settled_cents, settled_at FROM gpu_spend_ledger WHERE job_id=?", (j_clean,)).fetchone()
        assert row["settled_cents"] == 0 and row["settled_at"] is not None


# ---------------------------------------------------------------------------
# 5. Worker 28q sampling, 28q/30q execution, VRAM floors & sample callback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("input_format", ["qasm2", "qasm3"])
@pytest.mark.parametrize("seed", [42, 2**40 + 7])
def test_worker_28q_sample_execution_seed_and_api_callback_roundtrip(
    client, monkeypatch, tmp_path, input_format, seed
):
    _patch_gpu_runtime(monkeypatch)
    so_path, sha = _make_fake_native(tmp_path, monkeypatch, inside_prefix=True)
    _enable_28q(monkeypatch, native_sha=sha)

    custom_gate = "gate flip a { x a; }\nflip q[0];"
    circuit = (
        _make_qasm2_sample(28, classical_bits=3, extra=custom_gate)
        if input_format == "qasm2"
        else _make_qasm3_sample(28, classical_bits=3, extra=custom_gate)
    )
    route = "/api/jobs/qasm2" if input_format == "qasm2" else "/api/jobs/qasm3"
    resp = client.post(
        route,
        headers=_headers(f"gpu-28-sample-{input_format}-{seed}"),
        json={"engine": "qsim", "operation": "sample", "circuit": circuit, "shots": 24, "seed": seed},
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]

    envelope = client.get(f"/internal/jobs/{job_id}", headers=_callback(job_id, protocol="2")).json()
    req, ctx = envelope["request"], envelope["execution_context"]
    assert ctx["tier_id"] == "qsim-gpu-28q-v1"

    driver = FakeCudaDriver(total_mib=16384, free_before_mib=4096, free_after_mib=4000)
    captured = {}

    import qsimcirq

    fake_module = SimpleNamespace(__name__="qsimcirq.qsim_cuda", __file__=str(so_path))

    class FakeSampleSim:
        _sim_module = fake_module

        def __init__(self, *, seed=None, qsim_options=None):
            captured["seed"] = seed
            captured["opts"] = qsim_options.as_dict()

        def run(self, circuit_arg, repetitions):
            captured["repetitions"] = repetitions
            records = {"c_0": np.ones((repetitions, 1, 1), dtype=np.uint8)}
            return SimpleNamespace(records=records)

    monkeypatch.setattr(qsimcirq, "QSimSimulator", FakeSampleSim)

    out = tmp_path / f"sample_{input_format}_{seed}.json"
    worker.simulate_qsim_gpu(req, out, ctx, cuda_driver_factory=lambda: driver)

    # Verify max_fused_gate_size=2 and deterministic native_seed handling matching simulate_qasm_sample()
    assert captured["opts"]["t"] == 1
    assert captured["opts"]["g"] is True
    assert captured["opts"]["gmode"] == 0
    assert captured["opts"]["f"] == 2
    assert captured["repetitions"] == 24
    if seed < 2**32:
        assert captured["seed"] == seed
    else:
        assert isinstance(captured["seed"], np.random.RandomState)
        expected_rs = np.random.RandomState([seed & 0xFFFFFFFF, seed >> 32])
        assert captured["seed"].randint(0, 10**9) == expected_rs.randint(0, 10**9)

    payload = worker._read_gpu_circuit_payload(out, ctx)
    assert payload["status"] == "SUCCEEDED"
    assert set(payload["summary"].keys()) == api._GPU_SAMPLE_SUMMARY_KEYS
    assert payload["summary"]["result_schema"] == "qasm-samples/1"
    assert payload["summary"]["qubits"] == 28
    assert payload["summary"]["shots"] == 24
    assert payload["summary"]["seed"] == seed
    assert payload["summary"]["counts"] == {"100": 24}
    assert payload["summary"]["counts_truncated"] is False
    assert len(payload["summary"]["preview"]) == 20
    assert payload["summary"]["preview_truncated"] is True

    # End-to-end callback validation and public redaction
    cb = client.post(f"/internal/jobs/{job_id}", headers=_callback(job_id), json=payload)
    assert cb.status_code == 200, cb.text
    pub = client.get(f"/api/jobs/{job_id}", headers=_auth()).json()
    assert pub["status"] == "SUCCEEDED"
    assert pub["summary"] == payload["summary"]
    assert "accelerator_model" not in json.dumps(pub)
    assert "vram_total_mib" not in json.dumps(pub)
    dl = client.get(f"/api/jobs/{job_id}/result", headers=_auth())
    assert dl.status_code == 200
    with np.load(io.BytesIO(dl.content), allow_pickle=False) as arrays:
        assert set(arrays.files) == {"classical_memory"}
        assert arrays["classical_memory"].dtype == np.uint8
        assert arrays["classical_memory"].shape == (24, 3)
        assert arrays["classical_memory"].tolist() == [[1, 0, 0]] * 24


@pytest.mark.parametrize(
    "qubits,tier_id,vram_floor",
    [
        (28, "qsim-gpu-28q-v1", 4096),
        (30, "qsim-gpu-30q-v1", 12288),
    ],
)
def test_worker_28q_and_30q_vram_floors_and_131kb_execution(
    client, monkeypatch, tmp_path, qubits, tier_id, vram_floor
):
    _patch_gpu_runtime(monkeypatch)
    so_path, sha = _make_fake_native(tmp_path, monkeypatch, inside_prefix=True)
    _enable_30q(monkeypatch, native_sha=sha, max_inflight="5", spend_cap_cents="1000")

    # Guard against any silent CPU fallback
    monkeypatch.setattr(worker, "simulate_qsim", lambda *a, **k: pytest.fail("CPU fallback called"))
    monkeypatch.setattr(worker, "simulate_qasm_sample", lambda *a, **k: pytest.fail("CPU fallback called"))

    custom_gate = "gate mypair a, b { cx a, b; }\nmypair q[0], q[1];"
    circuit = _make_qasm3(qubits, extra=custom_gate, pad_to=70000)
    resp = client.post(
        "/api/jobs/qasm3",
        headers=_headers(f"vram-floor-{qubits}"),
        json={"engine": "qsim", "operation": "basis_probabilities", "circuit": circuit, "bitstrings": ["0" * qubits, "1" * qubits]},
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    envelope = client.get(f"/internal/jobs/{job_id}", headers=_callback(job_id, protocol="2")).json()
    req, ctx = envelope["request"], envelope["execution_context"]
    assert ctx["tier_id"] == tier_id

    fake_module = SimpleNamespace(__name__="qsimcirq.qsim_cuda", __file__=str(so_path))

    class FakeProbSim:
        _sim_module = fake_module

        def compute_amplitudes(self, circuit_arg, indices, qubit_order):
            assert len(qubit_order) == qubits
            return [complex(np.sqrt(0.4), 0.0), complex(np.sqrt(0.6), 0.0)]

    # 1 MiB below floor -> insufficient_vram FAILED, zero CPU fallback
    low_driver = FakeCudaDriver(total_mib=81920, free_before_mib=vram_floor - 1, free_after_mib=vram_floor - 1)
    fail_out = tmp_path / f"fail_{qubits}.json"
    with pytest.raises(SystemExit) as exc:
        worker.simulate_qsim_gpu(
            req,
            fail_out,
            ctx,
            cuda_driver_factory=lambda: low_driver,
            simulator_factory=lambda _m, _o: FakeProbSim(),
        )
    assert exc.value.code == 1
    fail_payload = json.loads(fail_out.read_text())
    assert fail_payload["status"] == "FAILED"
    assert fail_payload["error"] == gpu_routing.GPU_CIRCUIT_ERRORS["insufficient_vram"]
    assert fail_payload["telemetry"]["vram_free_before_mib"] == float(vram_floor - 1)

    # Exact floor -> SUCCEEDED and accepted by API callback
    ok_driver = FakeCudaDriver(total_mib=81920, free_before_mib=vram_floor, free_after_mib=vram_floor - 100)
    ok_out = tmp_path / f"ok_{qubits}.json"
    worker.simulate_qsim_gpu(
        req,
        ok_out,
        ctx,
        cuda_driver_factory=lambda: ok_driver,
        simulator_factory=lambda _m, _o: FakeProbSim(),
    )
    ok_payload = worker._read_gpu_circuit_payload(ok_out, ctx)
    assert ok_payload["status"] == "SUCCEEDED"
    assert ok_payload["summary"]["qubits"] == qubits
    cb = client.post(f"/internal/jobs/{job_id}", headers=_callback(job_id), json=ok_payload)
    assert cb.status_code == 200, cb.text


def _npy_bytes(arr: np.ndarray, *, allow_pickle: bool = False) -> bytes:
    buf = io.BytesIO()
    np.lib.format.write_array(buf, arr, allow_pickle=allow_pickle)
    return buf.getvalue()


def _zip_bytes(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data, comp in entries:
            zf.writestr(zipfile.ZipInfo(name), data, compress_type=comp)
    return buf.getvalue()


def test_gpu_sample_callback_negative_summary_and_preload_zip_npy_bounds(client, monkeypatch):
    _enable_28q(monkeypatch)
    circuit = _make_qasm3_sample(28, classical_bits=2)
    job_id = client.post(
        "/api/jobs/qasm3",
        headers=_headers("cb-sample-neg"),
        json={"engine": "qsim", "operation": "sample", "circuit": circuit, "shots": 4, "seed": 42},
    ).json()["id"]

    good_mem = np.array([[1, 0], [1, 0], [1, 0], [1, 0]], dtype=np.uint8)
    good_buf = io.BytesIO()
    np.savez_compressed(good_buf, classical_memory=good_mem)
    good_art = base64.b64encode(good_buf.getvalue()).decode("ascii")
    good_summary = {
        "result_schema": "qasm-samples/1",
        "engine": "qsim 0.22.1",
        "importer": "cirq 1.7.0",
        "input_format": "qasm3",
        "operation": "sample",
        "shots": 4,
        "seed": 42,
        "qubits": 28,
        "registers": [{"name": "c", "size": 2, "offset": 0}],
        "counts": {"10": 4},
        "counts_truncated": False,
        "preview": [[1, 0], [1, 0], [1, 0], [1, 0]],
        "preview_truncated": False,
        "compile_seconds": 0.1,
        "execution_seconds": 0.2,
        "elapsed_seconds": 0.3,
    }
    good_tel = {
        "tier_id": "qsim-gpu-28q-v1",
        "native_module": "qsimcirq.qsim_cuda",
        "native_sha256": VALID_SHA,
        "accelerator_model": "NVIDIA GeForce RTX 5080",
        "compute_capability": 12.0,
        "vram_total_mib": 16384.0,
        "vram_free_before_mib": 14000.0,
        "vram_free_after_mib": 13500.0,
        "rss_peak_kib": 512000,
        "compile_seconds": 0.1,
        "execution_seconds": 0.2,
        "elapsed_seconds": 0.3,
    }
    base = {"status": "SUCCEEDED", "summary": good_summary, "artifact": good_art, "telemetry": good_tel}

    # Summary / semantic mismatches -> 422
    bad_summary_payloads = [
        {**base, "summary": {**good_summary, "extra_field": "leak"}},
        {**base, "summary": {k: v for k, v in good_summary.items() if k != "result_schema"}},
        {**base, "summary": {**good_summary, "counts": {"01": 4}}},
        {**base, "summary": {**good_summary, "counts_truncated": True}},
        {**base, "summary": {**good_summary, "preview": [[0, 1], [1, 0], [1, 0], [1, 0]]}},
        {**base, "summary": {**good_summary, "preview_truncated": True}},
        {**base, "summary": {**good_summary, "shots": 5}},
        {**base, "summary": {**good_summary, "registers": [{"name": "c", "size": 3, "offset": 0}]}},
        # Invalid bit value (2) inside uint8 classical_memory -> 422
        {
            **base,
            "artifact": base64.b64encode(
                _zip_bytes([("classical_memory.npy", _npy_bytes(np.array([[2, 0], [1, 0], [1, 0], [1, 0]], dtype=np.uint8)), zipfile.ZIP_STORED)])
            ).decode("ascii"),
        },
    ]
    for idx, payload in enumerate(bad_summary_payloads):
        r = client.post(f"/internal/jobs/{job_id}", headers=_callback(job_id), json=payload)
        assert r.status_code == 422, (idx, r.status_code, r.text)

    # Pre-load ZIP / NPY bounds MUST reject before np.load()!
    bomb_uncompressed = 3 * 1024 * 1024
    spoofed_raw = bytearray(
        _zip_bytes([("classical_memory.npy", b"\x00" * bomb_uncompressed, zipfile.ZIP_DEFLATED)])
    )
    needle = struct.pack("<I", bomb_uncompressed)
    pos = 0
    while (idx := spoofed_raw.find(needle, pos)) != -1:
        struct.pack_into("<I", spoofed_raw, idx, 128)
        pos = idx + 4

    preload_bad_zips = [
        # Wrong member name
        _zip_bytes([("measurements.npy", _npy_bytes(good_mem), zipfile.ZIP_STORED)]),
        # Honest ZIP bomb (> 2 MiB)
        _zip_bytes([("classical_memory.npy", b"\x00" * bomb_uncompressed, zipfile.ZIP_DEFLATED)]),
        # Spoofed-header ZIP bomb
        bytes(spoofed_raw),
        # Wrong dtype int64
        _zip_bytes([("classical_memory.npy", _npy_bytes(good_mem.astype(np.int64)), zipfile.ZIP_STORED)]),
        # Object dtype
        _zip_bytes([("classical_memory.npy", _npy_bytes(np.empty((4, 2), dtype=object), allow_pickle=True), zipfile.ZIP_STORED)]),
        # Wrong shape
        _zip_bytes([("classical_memory.npy", _npy_bytes(np.zeros((5, 2), dtype=np.uint8)), zipfile.ZIP_STORED)]),
    ]
    load_calls = 0
    real_load = api.np.load

    def spy_load(*a, **k):
        nonlocal load_calls
        load_calls += 1
        return real_load(*a, **k)

    monkeypatch.setattr(api.np, "load", spy_load)
    for idx, raw_zip in enumerate(preload_bad_zips):
        payload = {**base, "artifact": base64.b64encode(raw_zip).decode("ascii")}
        r = client.post(f"/internal/jobs/{job_id}", headers=_callback(job_id), json=payload)
        assert r.status_code == 422, (idx, r.status_code, r.text)
    assert load_calls == 0

    # Valid completion still succeeds!
    monkeypatch.setattr(api.np, "load", real_load)
    assert client.post(f"/internal/jobs/{job_id}", headers=_callback(job_id), json=base).status_code == 200


# ---------------------------------------------------------------------------
# 6. End-to-end 30q cloud lifecycle: admit -> dispatch -> settle -> retire -> delete
# ---------------------------------------------------------------------------


def test_end_to_end_30q_cloud_lifecycle_settlement_retirement_and_delete_non_refund(client, monkeypatch):
    _enable_30q(
        monkeypatch,
        infra_30q="runpod/us",
        accelerators="A100-80GB",
        hourly_rate_cents="360",
        reserve_cents="100",
        spend_cap_cents="120",
        max_inflight="1",
        min_billable_seconds="60",
    )
    fake_sky_ctrl = Sky()
    monkeypatch.setattr(controller, "sky_client", lambda: fake_sky_ctrl)
    cli = controller.ManagedCLI("https://sky.example.invalid", "default", "16b12ac3", "test-wqs")
    transport = ManagedTransport()
    import threading
    mid_lock = threading.Lock()
    next_mid = [100]

    def assign_mid(args, env):
        with mid_lock:
            next_mid[0] += 1
            transport.launch_output = {"job_ids": [next_mid[0]]}

    transport.on_launch = assign_mid
    monkeypatch.setattr(controller.subprocess, "run", transport)

    body_30 = {"engine": "qsim", "operation": "basis_probabilities", "circuit": _make_qasm3(30), "bitstrings": ["0" * 30]}
    job_id = client.post("/api/jobs/qasm3", headers=_headers("e2e-30q"), json=body_30).json()["id"]

    # Dispatch via Managed Jobs
    managed_tick(cli, new=True)
    d = dispatch(job_id)
    assert d["method"] == "managed" and d["managed_id"] is not None

    # Observe terminal state -> settles spend to ceil(300*360/3600) = 30 cents
    monkeypatch.setattr(controller.time, "time", lambda: 100.0)
    transport.queue_rows = [{
        "job_name": d["managed_name"],
        "job_id": d["managed_id"],
        "task_id": 0,
        "workspace": "default",
        "user_hash": None,
        "status": "SUCCEEDED",
        "submitted_at": 50.0,
        "start_at": 60.0,
        "end_at": 90.0,
        "job_duration": 300.0,
    }]
    managed_tick(cli, new=True)
    with store.connect() as db:
        assert db.execute("SELECT settled_cents FROM gpu_spend_ledger WHERE job_id=?", (job_id,)).fetchone()[0] == 30

    # Non-K8s cloud retirement via observability.collect_managed()
    expected_cluster = managed_evidence.cluster_name(d["managed_name"], d["managed_id"])

    class FakeObsSky:
        def status(self, *, all_users=False):
            assert all_users is True
            return "obs-req"

        def get(self, req_id):
            return []

    monkeypatch.setattr(observability, "_sky_client", lambda: FakeObsSky())
    monkeypatch.setattr(observability.time, "time", lambda: 105.0)
    observability.collect_managed()

    with store.connect() as db:
        assert db.execute("SELECT cleaned FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == 1
        alloc = json.loads(
            db.execute("SELECT allocation_json FROM managed_allocations WHERE job_id=?", (job_id,)).fetchone()[0]
        )
    assert alloc == {
        "allocation_kind": "cloud_managed",
        "provider": "runpod",
        "cluster": expected_cluster,
        "worker_image": VALID_IMAGE,
        "gpus": 1,
        "observed_at": 105.0,
        "retired_at": 105.0,
    }
    assert not (settings.DATA / job_id / "callback-token").exists()

    # Delete job (204) -> ledger NOT refunded (30 + 100 = 130 > 120 spend cap -> 503!)
    assert client.delete(f"/api/jobs/{job_id}", headers=_auth()).status_code == 204
    assert client.post("/api/jobs/qasm3", headers=_headers("e2e-30q-2"), json=body_30).status_code == 503
