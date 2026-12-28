import ast
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from qsim import gpu_routing, settings, store

VALID_IMAGE = "registry.example.invalid/wqs/worker-qsim-cuda@sha256:" + ("a" * 64)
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
    gate_name: str = "cx",
    self_operand: bool = False,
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
        b = a if self_operand else (a + 1)
        lines.append(f"{gate_name} q[{a}], q[{b}];")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def _prob_request(circuit: str, width: int = 26, **overrides) -> dict:
    req = {
        "engine": "qsim",
        "input_format": "qasm3",
        "operation": "basis_probabilities",
        "circuit": circuit,
        "bitstrings": ["0" * width, "1" * width],
        "bit_order": "big",
        "bindings": {},
    }
    req.update(overrides)
    return req


def _valid_context(tier_id: str = "qsim-gpu-26q-v1", *, width: int = 26, infra: str = "k8s") -> dict:
    circuit = _make_qasm3(qubits=width, two_qubit_gates=750)
    req = _prob_request(circuit, width=width)
    cls = gpu_routing.classify_qasm(circuit, "qasm3")
    return gpu_routing.make_gpu_execution_context(
        tier_id,
        cls,
        req,
        image=VALID_IMAGE,
        native_sha256=VALID_SHA,
        infra=infra,
    )


def _valid_telemetry(tier_id: str = "qsim-gpu-26q-v1") -> dict:
    return {
        "tier_id": tier_id,
        "native_module": "qsimcirq.qsim_cuda",
        "native_sha256": VALID_SHA,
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


def test_gpu_routing_imports_strictly_stdlib_allowlist():
    allowed = {"collections.abc", "dataclasses", "hashlib", "json", "math", "re", "typing"}
    source = Path(gpu_routing.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "Relative imports are forbidden in qsim/gpu_routing.py"
            assert node.module is not None
            imported.add(node.module)
    assert imported <= allowed, f"Disallowed imports in gpu_routing.py: {imported - allowed}"


def test_constants_and_non_v100_accelerators():
    assert gpu_routing.INTERNAL_26Q_ACCELERATORS == ("RTX3060", "RTX5060TI", "RTX5080")
    assert gpu_routing.INTERNAL_28Q_ACCELERATORS == ("RTX5060TI", "RTX5080")
    assert gpu_routing.DEFAULT_30Q_ACCELERATORS == ("A100-80GB",)
    assert gpu_routing.GPU_ROUTING_POLICY_REVISION == "qsim-gpu-routing-v1"
    for group in (
        gpu_routing.INTERNAL_26Q_ACCELERATORS,
        gpu_routing.INTERNAL_28Q_ACCELERATORS,
        gpu_routing.DEFAULT_30Q_ACCELERATORS,
        gpu_routing._ALLOWED_NON_V100_ACCELERATORS,
    ):
        assert all("v100" not in item.lower() for item in group)
    assert "cx" in gpu_routing.STD_MULTI_QUBIT_GATES
    assert "ccx" in gpu_routing.STD_MULTI_QUBIT_GATES
    assert len(gpu_routing.GPU_CIRCUIT_ERRORS) >= 10


def test_classifier_and_26q_routing_boundary_matrix():
    # 24q depth-60 -> CPU
    c24 = _make_qasm3(qubits=24, two_qubit_gates=750)
    cls24 = gpu_routing.classify_qasm(c24, "qasm3")
    assert cls24.declared_qubits == 24 and cls24.multi_qubit_gate_statements == 750 and not cls24.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c24, 24), cls24, gpu_enabled=True) is None

    # 26q depth-20 (250 2q gates) -> CPU
    c26_250 = _make_qasm3(qubits=26, two_qubit_gates=250)
    cls26_250 = gpu_routing.classify_qasm(c26_250, "qasm3")
    assert cls26_250.declared_qubits == 26 and cls26_250.multi_qubit_gate_statements == 250
    assert gpu_routing.select_qsim_tier(_prob_request(c26_250, 26), cls26_250, gpu_enabled=True) is None

    # 26q 1q-only (0 2q gates) -> CPU
    c26_1q = _make_qasm3(qubits=26, two_qubit_gates=0)
    cls26_1q = gpu_routing.classify_qasm(c26_1q, "qasm3")
    assert cls26_1q.multi_qubit_gate_statements == 0 and not cls26_1q.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c26_1q, 26), cls26_1q, gpu_enabled=True) is None

    # Exact threshold 599 -> CPU, 600 -> GPU
    c26_599 = _make_qasm3(qubits=26, two_qubit_gates=599)
    cls599 = gpu_routing.classify_qasm(c26_599, "qasm3")
    assert cls599.multi_qubit_gate_statements == 599
    assert gpu_routing.select_qsim_tier(_prob_request(c26_599, 26), cls599, gpu_enabled=True) is None

    c26_600 = _make_qasm3(qubits=26, two_qubit_gates=600)
    cls600 = gpu_routing.classify_qasm(c26_600, "qasm3")
    assert cls600.multi_qubit_gate_statements == 600 and not cls600.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c26_600, 26), cls600, gpu_enabled=True) == "qsim-gpu-26q-v1"

    # 26q depth-60 (750 2q gates) -> GPU when enabled, CPU when disabled
    c26_750 = _make_qasm3(qubits=26, two_qubit_gates=750)
    cls750 = gpu_routing.classify_qasm(c26_750, "qasm3")
    assert cls750.multi_qubit_gate_statements == 750 and not cls750.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c26_750, 26), cls750, gpu_enabled=True) == "qsim-gpu-26q-v1"
    assert gpu_routing.select_qsim_tier(_prob_request(c26_750, 26), cls750, gpu_enabled=False) is None

    # Non-qsim engines, qasm2, sample -> CPU
    for engine in ("clifft", "aer", "lindblad", "scqubits", "josim"):
        assert gpu_routing.select_qsim_tier(
            _prob_request(c26_750, 26, engine=engine), cls750, gpu_enabled=True
        ) is None
    c26_qasm2 = _make_qasm3(qubits=26, two_qubit_gates=750, header="OPENQASM 2.0;", include='include "qelib1.inc";')
    cls_q2 = gpu_routing.classify_qasm(c26_qasm2, "qasm2")
    assert cls_q2.header_version == "2.0"
    assert gpu_routing.select_qsim_tier(
        _prob_request(c26_qasm2, 26, input_format="qasm2"), cls_q2, gpu_enabled=True
    ) is None
    c26_sample = _make_qasm3(qubits=26, two_qubit_gates=750, classical="bit[26] c;", extra="c[0] = measure q[0];")
    cls_sample = gpu_routing.classify_qasm(c26_sample, "qasm3")
    assert gpu_routing.select_qsim_tier(
        {"engine": "qsim", "input_format": "qasm3", "operation": "sample", "circuit": c26_sample, "shots": 100},
        cls_sample,
        gpu_enabled=True,
    ) is None


def test_classifier_self_operand_unknown_gate_and_operand_errors():
    # Self-operand cx q[0], q[0] -> not counted, uncertain -> CPU
    c_self = _make_qasm3(qubits=26, two_qubit_gates=750, self_operand=True)
    cls_self = gpu_routing.classify_qasm(c_self, "qasm3")
    assert cls_self.multi_qubit_gate_statements == 0 and cls_self.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c_self, 26), cls_self, gpu_enabled=True) is None

    # Unknown multi-qubit gate -> uncertain, not counted -> CPU
    c_unk = _make_qasm3(qubits=26, two_qubit_gates=750, gate_name="my_unknown_2q")
    cls_unk = gpu_routing.classify_qasm(c_unk, "qasm3")
    assert cls_unk.multi_qubit_gate_statements == 0 and cls_unk.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c_unk, 26), cls_unk, gpu_enabled=True) is None

    # Broadcast register, out-of-range index, unknown register, non-integer index -> uncertain -> CPU
    for bad_stmt in (
        "h q;",
        "cx q, q;",
        "cx q[0], q[26];",
        "cx q[0], r[1];",
        "cx q[0], q[1+1];",
    ):
        src = _make_qasm3(qubits=26, two_qubit_gates=750, extra=bad_stmt)
        cls = gpu_routing.classify_qasm(src, "qasm3")
        assert cls.uncertain, bad_stmt
        assert gpu_routing.select_qsim_tier(_prob_request(src, 26), cls, gpu_enabled=True) is None


def test_classifier_custom_gates_disallowed_constructs_includes_and_bindings():
    # Custom gate -> CPU on 26q
    c_custom = _make_qasm3(
        qubits=26,
        two_qubit_gates=750,
        extra="gate mypair a, b { cx a, b; }\nmypair q[0], q[1];",
    )
    cls_custom = gpu_routing.classify_qasm(c_custom, "qasm3")
    assert cls_custom.has_custom_gate and not cls_custom.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c_custom, 26), cls_custom, gpu_enabled=True) is None

    # Opaque gate -> CPU on 26q
    c_opaque = _make_qasm3(qubits=26, two_qubit_gates=750, extra="opaque opq a, b;")
    cls_opaque = gpu_routing.classify_qasm(c_opaque, "qasm3")
    assert cls_opaque.has_custom_gate
    assert gpu_routing.select_qsim_tier(_prob_request(c_opaque, 26), cls_opaque, gpu_enabled=True) is None

    # Exponent operator ^ -> has_disallowed_control_or_nonunitary=True -> CPU
    c_caret = _make_qasm3(qubits=26, two_qubit_gates=750, extra="rx(2^3) q[0];")
    cls_caret = gpu_routing.classify_qasm(c_caret, "qasm3")
    assert cls_caret.has_disallowed_control_or_nonunitary and cls_caret.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c_caret, 26), cls_caret, gpu_enabled=True) is None

    # Disallowed keywords and @ modifier -> has_disallowed_control_or_nonunitary=True -> CPU
    for bad in (
        "reset q[0];",
        "measure q[0];",
        "if (c == 1) x q[0];",
        "for int i in [0:1] { x q[0]; }",
        "while (true) { x q[0]; }",
        "ctrl @ x q[0], q[1];",
        "delay[10ns] q[0];",
        "def foo() { }",
        "cal { }",
        "defcal x q[0] { }",
        "extern f();",
        "box { x q[0]; }",
        "let alias = q[0];",
    ):
        src = _make_qasm3(qubits=26, two_qubit_gates=750, extra=bad)
        cls = gpu_routing.classify_qasm(src, "qasm3")
        assert cls.has_disallowed_control_or_nonunitary, bad
        assert gpu_routing.select_qsim_tier(_prob_request(src, 26), cls, gpu_enabled=True) is None

    # const and barrier are skipped cleanly -> still GPU
    c_const_bar = _make_qasm3(
        qubits=26,
        two_qubit_gates=750,
        extra="const float[64] k = 1.5;\nbarrier q[0], q[1];\nbarrier q;",
    )
    cls_cb = gpu_routing.classify_qasm(c_const_bar, "qasm3")
    assert not cls_cb.uncertain and not cls_cb.has_disallowed_control_or_nonunitary
    assert gpu_routing.select_qsim_tier(_prob_request(c_const_bar, 26), cls_cb, gpu_enabled=True) == "qsim-gpu-26q-v1"

    # Non-allowlisted includes (including strings with // or /* that re.sub would corrupt)
    for bad_inc in (
        'include "custom.inc";',
        'include "dir//stdgates.inc";',
        'include "dir/*comment*/stdgates.inc";',
    ):
        src = _make_qasm3(qubits=26, two_qubit_gates=750, include=bad_inc)
        cls = gpu_routing.classify_qasm(src, "qasm3")
        assert cls.has_unsupported_include and cls.uncertain
        assert gpu_routing.select_qsim_tier(_prob_request(src, 26), cls, gpu_enabled=True) is None

    # Valid input declarations & binding matching
    c_bound = _make_qasm3(
        qubits=26,
        two_qubit_gates=750,
        inputs="input float[64] theta;\ninput angle[32] phi;",
        extra="rx(theta) q[0];\nrz(phi) q[1];",
    )
    cls_bound = gpu_routing.classify_qasm(c_bound, "qasm3")
    assert cls_bound.declared_inputs == ("theta", "phi") and not cls_bound.uncertain
    assert (
        gpu_routing.select_qsim_tier(
            _prob_request(c_bound, 26, bindings={"theta": 0.5, "phi": 1.0}),
            cls_bound,
            gpu_enabled=True,
        )
        == "qsim-gpu-26q-v1"
    )
    # Binding mismatch -> CPU
    assert gpu_routing.select_qsim_tier(_prob_request(c_bound, 26, bindings={"theta": 0.5}), cls_bound, gpu_enabled=True) is None
    assert gpu_routing.select_qsim_tier(_prob_request(c_bound, 26, bindings={"theta": 0.5, "phi": 1.0, "extra": 0.0}), cls_bound, gpu_enabled=True) is None

    # Unsupported input type -> uncertain -> CPU
    c_bad_inp = _make_qasm3(qubits=26, two_qubit_gates=750, inputs="input int[32] n;")
    cls_bad_inp = gpu_routing.classify_qasm(c_bad_inp, "qasm3")
    assert cls_bad_inp.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c_bad_inp, 26), cls_bad_inp, gpu_enabled=True) is None


def test_classifier_comments_strings_nesting_registers_and_linear_adversarial_runtime():
    # Comments containing /*, //, ", ^ do not corrupt valid circuit
    commented = (
        "// leading comment with /* unterminated and \" quote and ^\n"
        "/* block comment with // and \" quote and ^ */\n"
        + _make_qasm3(qubits=26, two_qubit_gates=750)
    )
    cls_ok = gpu_routing.classify_qasm(commented, "qasm3")
    assert not cls_ok.uncertain and not cls_ok.has_disallowed_control_or_nonunitary
    assert gpu_routing.select_qsim_tier(_prob_request(commented, 26), cls_ok, gpu_enabled=True) == "qsim-gpu-26q-v1"

    # Unterminated block comment -> immediate uncertain abort
    cls_unterm_blk = gpu_routing.classify_qasm(_make_qasm3(qubits=26, two_qubit_gates=750, extra="/* unclosed"), "qasm3")
    assert cls_unterm_blk.uncertain and cls_unterm_blk.declared_qubits is None

    # Unterminated string (EOF and newline) -> immediate uncertain abort
    for bad_str in ('OPENQASM 3.0; include "stdgates.inc', 'OPENQASM 3.0; include "stdgates\n.inc";'):
        cls_s = gpu_routing.classify_qasm(bad_str, "qasm3")
        assert cls_s.uncertain and cls_s.declared_qubits is None

    # Iterative nesting depth boundary: 32 ok vs 33 uncertain (outer rx(...) adds 1 level)
    expr31 = "(" * 31 + "0.5" + ")" * 31
    cls_d32 = gpu_routing.classify_qasm(_make_qasm3(qubits=26, two_qubit_gates=750, extra=f"rx({expr31}) q[0];"), "qasm3")
    assert not cls_d32.uncertain

    expr32 = "(" * 32 + "0.5" + ")" * 32
    cls_d33 = gpu_routing.classify_qasm(_make_qasm3(qubits=26, two_qubit_gates=750, extra=f"rx({expr32}) q[0];"), "qasm3")
    assert cls_d33.uncertain and cls_d33.declared_qubits is None

    brace33 = "gate g a { " + "{" * 32 + "x a;" + "}" * 32 + " }"
    cls_b33 = gpu_routing.classify_qasm("OPENQASM 3.0; qubit[2] q; " + brace33, "qasm3")
    assert cls_b33.uncertain and cls_b33.declared_qubits is None

    # Duplicate / out-of-range registers
    for bad_reg in (
        "OPENQASM 3.0; qubit[13] q; qubit[13] q;",
        "OPENQASM 3.0; qubit[0] q;",
        "OPENQASM 3.0; qubit[1025] q;",
        "OPENQASM 3.0; qreg q[26]; creg q[1];",
    ):
        cls_r = gpu_routing.classify_qasm(bad_reg, "qasm3")
        assert cls_r.uncertain and cls_r.declared_qubits is None

    # Multi-register + scalar qubit declarations
    multi_reg = (
        'OPENQASM 3.0; include "stdgates.inc"; qubit[24] a; qubit b; qubit c;\n'
        + "\n".join("cx a[0], b;" for _ in range(300))
        + "\n"
        + "\n".join("cz b, c;" for _ in range(300))
    )
    cls_mr = gpu_routing.classify_qasm(multi_reg, "qasm3")
    assert cls_mr.declared_qubits == 26 and cls_mr.multi_qubit_gate_statements == 600 and not cls_mr.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(multi_reg, 26), cls_mr, gpu_enabled=True) == "qsim-gpu-26q-v1"

    # Linear runtime on adversarial 131 KB inputs
    adversarial_inputs = [
        "/*" + ("a" * 131070),
        '"' + ("a" * 131070),
        "(" * 33 + ("a" * 131039),
        "{" * 33 + ("a" * 131039),
        "OPENQASM 3.0; qubit[26] q; " + ("cx q[0],q[1];" * 10000),
        "// " + ("x" * 131069),
    ]
    start = time.perf_counter()
    for payload in adversarial_inputs:
        res = gpu_routing.classify_qasm(payload, "qasm3")
        assert isinstance(res, gpu_routing.QasmClassification)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.5, f"Adversarial 131 KB classification too slow: {elapsed:.3f}s"


def test_increment2_tier_selection_rules():
    # 28q probs with custom gate allowed when enable_28q=True
    c28 = _make_qasm3(
        qubits=28,
        two_qubit_gates=10,
        extra="gate myg a, b { cx a, b; }\nmyg q[0], q[1];",
    )
    cls28 = gpu_routing.classify_qasm(c28, "qasm3")
    assert cls28.declared_qubits == 28 and cls28.has_custom_gate and not cls28.uncertain
    assert gpu_routing.select_qsim_tier(_prob_request(c28, 28), cls28, gpu_enabled=True, enable_28q=False) is None
    assert gpu_routing.select_qsim_tier(_prob_request(c28, 28), cls28, gpu_enabled=True, enable_28q=True) == "qsim-gpu-28q-v1"

    # 28q sample (qasm2 and qasm3) with shots <= 4096 vs 4097
    c28_s3 = _make_qasm3(qubits=28, two_qubit_gates=10, classical="bit[28] c;", extra="c = measure q;")
    cls28_s3 = gpu_routing.classify_qasm(c28_s3, "qasm3")
    assert cls28_s3.declared_qubits == 28 and cls28_s3.declared_classical == 28 and not cls28_s3.uncertain
    req_s3 = {"engine": "qsim", "input_format": "qasm3", "operation": "sample", "circuit": c28_s3, "shots": 4096}
    assert gpu_routing.select_qsim_tier(req_s3, cls28_s3, gpu_enabled=True, enable_28q=True) == "qsim-gpu-28q-v1"
    assert gpu_routing.select_qsim_tier({**req_s3, "shots": 4097}, cls28_s3, gpu_enabled=True, enable_28q=True) is None
    assert gpu_routing.select_qsim_tier({**req_s3, "shots": True}, cls28_s3, gpu_enabled=True, enable_28q=True) is None

    c28_s2 = (
        'OPENQASM 2.0; include "qelib1.inc"; qreg q[28]; creg c[28]; '
        "h q[0]; cx q[0], q[1]; measure q -> c;"
    )
    cls28_s2 = gpu_routing.classify_qasm(c28_s2, "qasm2")
    req_s2 = {"engine": "qsim", "input_format": "qasm2", "operation": "sample", "circuit": c28_s2, "shots": 4096}
    assert gpu_routing.select_qsim_tier(req_s2, cls28_s2, gpu_enabled=True, enable_28q=True) == "qsim-gpu-28q-v1"
    # qasm2 basis_probabilities rejected on 28q
    assert gpu_routing.select_qsim_tier(_prob_request(c28_s2, 28, input_format="qasm2"), cls28_s2, gpu_enabled=True, enable_28q=True) is None
    # ^ rejected even on 28q sample
    c28_caret = c28_s2 + " rx(2^3) q[0];"
    cls28_caret = gpu_routing.classify_qasm(c28_caret, "qasm2")
    assert gpu_routing.select_qsim_tier({**req_s2, "circuit": c28_caret}, cls28_caret, gpu_enabled=True, enable_28q=True) is None

    # 30q probs only when enable_30q=True; 30q sample rejected; 31q rejected
    c30 = _make_qasm3(qubits=30, two_qubit_gates=10)
    cls30 = gpu_routing.classify_qasm(c30, "qasm3")
    assert gpu_routing.select_qsim_tier(_prob_request(c30, 30), cls30, gpu_enabled=True, enable_28q=True, enable_30q=False) is None
    assert gpu_routing.select_qsim_tier(_prob_request(c30, 30), cls30, gpu_enabled=True, enable_28q=True, enable_30q=True) == "qsim-gpu-30q-v1"
    c30_s = _make_qasm3(qubits=30, two_qubit_gates=10, classical="bit[30] c;", extra="c = measure q;")
    cls30_s = gpu_routing.classify_qasm(c30_s, "qasm3")
    assert gpu_routing.select_qsim_tier(
        {"engine": "qsim", "input_format": "qasm3", "operation": "sample", "circuit": c30_s, "shots": 10},
        cls30_s,
        gpu_enabled=True,
        enable_28q=True,
        enable_30q=True,
    ) is None


def test_gpu_execution_context_build_and_strict_validation():
    ctx = _valid_context("qsim-gpu-26q-v1", width=26, infra="k8s")
    assert gpu_routing.is_gpu_circuit_context(ctx) is True
    assert gpu_routing.is_gpu_circuit_context(None) is False
    assert gpu_routing.is_gpu_circuit_context({"version": 2, "worker_profile": {}}) is False
    assert ctx["worker_profile"]["isolation"]["address_space_bytes"] is None
    assert ctx["worker_profile"]["resources"]["accelerators"] == list(gpu_routing.INTERNAL_26Q_ACCELERATORS)

    # 28q and 30q valid contexts
    ctx28 = _valid_context("qsim-gpu-28q-v1", width=28, infra="k8s/cluster-a")
    assert ctx28["worker_profile"]["execution"]["min_free_vram_mib"] == 4096
    ctx30 = _valid_context("qsim-gpu-30q-v1", width=30, infra="runpod/us")
    assert ctx30["worker_profile"]["execution"]["min_free_vram_mib"] == 12288

    # Rejects mutations: extra key, bool-as-int, bad image/sha, V100, bad infra, non-None address_space_bytes
    mutations = [
        lambda c: c.update({"extra": 1}),
        lambda c: c.update({"version": True}),
        lambda c: c["worker_profile"].update({"image": "docker:" + VALID_IMAGE}),
        lambda c: c["worker_profile"].update({"image": "registry.example.invalid/wqs/worker:latest"}),
        lambda c: c["worker_profile"].update({"native_sha256": "deadbeef"}),
        lambda c: c["worker_profile"]["resources"].update({"gpus": True}),
        lambda c: c["worker_profile"]["resources"].update({"cpus": True}),
        lambda c: c["worker_profile"]["resources"].update({"use_spot": True}),
        lambda c: c["worker_profile"]["resources"].update({"accelerators": ["V100"]}),
        lambda c: c["worker_profile"]["resources"].update({"accelerators": ["RTX3060", "RTX3060"]}),
        lambda c: c["worker_profile"]["resources"].update({"accelerators": ["A100-80GB"]}),
        lambda c: c["worker_profile"]["resources"].update({"infra": "runpod"}),
        lambda c: c["worker_profile"]["isolation"].update({"address_space_bytes": 3 * 1024**3}),
        lambda c: c["worker_profile"]["isolation"].update({"uid": True}),
        lambda c: c["worker_profile"]["execution"]["max_fused_gate_size"].update({"basis_probabilities": True}),
        lambda c: c["admission_summary"].update({"declared_qubits": True}),
        lambda c: c["admission_summary"].update({"multi_qubit_gate_statements": 599}),
    ]
    for mutate in mutations:
        broken = json.loads(json.dumps(ctx))
        mutate(broken)
        with pytest.raises(ValueError, match="execution_policy_mismatch"):
            gpu_routing.validate_gpu_execution_context(broken)

    # 30q rejects non-allowlisted infra (e.g., aws) and V100
    bad30_infra = json.loads(json.dumps(ctx30))
    bad30_infra["worker_profile"]["resources"]["infra"] = "aws"
    with pytest.raises(ValueError, match="execution_policy_mismatch"):
        gpu_routing.validate_gpu_execution_context(bad30_infra)

    # Request consistency check
    req_bad_width = _prob_request(_make_qasm3(26, 750), width=25)
    with pytest.raises(ValueError, match="execution_policy_mismatch"):
        gpu_routing.validate_gpu_execution_context(ctx, req_bad_width)


def test_validate_gpu_telemetry_complete_partial_and_rejections():
    ctx = _valid_context("qsim-gpu-26q-v1", width=26)
    tel = _valid_telemetry("qsim-gpu-26q-v1")
    validated = gpu_routing.validate_gpu_telemetry(tel, ctx, require_complete=True)
    assert validated == tel

    # Partial diagnostic telemetry allowed when require_complete=False (including SM < 8.0)
    partial = {
        "tier_id": "qsim-gpu-26q-v1",
        "accelerator_model": "NVIDIA RTX 2080",
        "compute_capability": 7.5,
        "vram_total_mib": 8192.0,
        "vram_free_before_mib": 1024.0,
    }
    validated_partial = gpu_routing.validate_gpu_telemetry(partial, ctx, require_complete=False)
    assert validated_partial["compute_capability"] == 7.5

    # Missing field rejected when require_complete=True
    with pytest.raises(ValueError, match="invalid_result"):
        gpu_routing.validate_gpu_telemetry(partial, ctx, require_complete=True)

    # Rejections: extra key, bools, NaN/Inf, V100, GPU- UUID, PCI bus, SM < 8.0 on complete, >4096 bytes, free > total
    bad_cases = [
        {**tel, "unexpected": 1},
        {**tel, "tier_id": "qsim-gpu-28q-v1"},
        {**tel, "native_sha256": "c" * 64},
        {**tel, "compute_capability": 7.5},
        {**tel, "compute_capability": True},
        {**tel, "vram_total_mib": True},
        {**tel, "rss_peak_kib": False},
        {**tel, "elapsed_seconds": float("nan")},
        {**tel, "elapsed_seconds": float("inf")},
        {**tel, "vram_free_before_mib": tel["vram_total_mib"] + 1},
        {**tel, "accelerator_model": "Tesla V100-SXM2-32GB"},
        {**tel, "accelerator_model": "GPU-12345678-1234-1234-1234-1234567890ab"},
        {**tel, "accelerator_model": "MIG-GPU-abcdef12"},
        {**tel, "accelerator_model": "0000:01:00.0"},
        {**tel, "accelerator_model": "01:00.0"},
        {**tel, "accelerator_model": "0000.01.00.0"},
        {**tel, "accelerator_model": "X" * 129},
        {**tel, "rss_peak_kib": 10**4200},
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError, match="invalid_result"):
            gpu_routing.validate_gpu_telemetry(bad, ctx, require_complete=True)


def test_settings_gpu_routing_config_and_qsim_max_qubits(monkeypatch):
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

    assert settings.qsim_max_qubits() == 26
    assert settings.gpu_routing_config()["enabled"] is False

    # 28q enabled without valid CUDA config stays at 26
    monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "1")
    monkeypatch.setenv("QSIM_GPU_28Q_ENABLED", "1")
    assert settings.qsim_max_qubits() == 26

    # Invalid docker: prefix or short SHA stays at 26
    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", "docker:" + VALID_IMAGE)
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", VALID_SHA)
    assert settings.qsim_max_qubits() == 26

    monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", VALID_IMAGE)
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", "abc")
    assert settings.qsim_max_qubits() == 26

    # Valid CUDA config unlocks 28
    monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", VALID_SHA)
    assert settings.qsim_max_qubits() == 28

    # 30q enabled with incomplete config stays at 28
    monkeypatch.setenv("QSIM_GPU_30Q_ENABLED", "1")
    assert settings.qsim_max_qubits() == 28

    # Complete valid 30q config unlocks 30
    monkeypatch.setenv("QSIM_GPU_30Q_INFRA", "runpod/us")
    monkeypatch.setenv("QSIM_GPU_30Q_ACCELERATORS", "A100-80GB")
    monkeypatch.setenv("QSIM_GPU_30Q_HOURLY_RATE_CENTS", "200")
    monkeypatch.setenv("QSIM_GPU_30Q_RESERVE_CENTS", "50")
    monkeypatch.setenv("QSIM_GPU_30Q_SPEND_CAP_CENTS", "5000")
    monkeypatch.setenv("QSIM_GPU_30Q_MAX_INFLIGHT", "2")
    monkeypatch.setenv("QSIM_GPU_30Q_MIN_BILLABLE_SECONDS", "0")
    assert settings.qsim_max_qubits() == 30

    # V100 or invalid infra or non-positive spend cap drops back to 28
    monkeypatch.setenv("QSIM_GPU_30Q_ACCELERATORS", "V100")
    assert settings.qsim_max_qubits() == 28
    monkeypatch.setenv("QSIM_GPU_30Q_ACCELERATORS", "A100-80GB")
    monkeypatch.setenv("QSIM_GPU_30Q_INFRA", "aws/us-east-1")
    assert settings.qsim_max_qubits() == 28
    monkeypatch.setenv("QSIM_GPU_30Q_INFRA", "k8s")
    monkeypatch.setenv("QSIM_GPU_30Q_SPEND_CAP_CENTS", "0")
    assert settings.qsim_max_qubits() == 28
    monkeypatch.setenv("QSIM_GPU_30Q_SPEND_CAP_CENTS", "5000")
    assert settings.qsim_max_qubits() == 30

    # Disabling 28q disables 30q too
    monkeypatch.setenv("QSIM_GPU_28Q_ENABLED", "0")
    assert settings.qsim_max_qubits() == 26


def test_settings_standalone_run_path_isolated(tmp_path):
    """Ensure qsim/settings.py stays standalone-evaluable under python3 -I for Docker builds."""
    standalone = tmp_path / "physics-settings.py"
    standalone.write_text(Path(settings.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import json, runpy, sys; "
                "p = runpy.run_path(sys.argv[1])['_certified_physics_profiles']; "
                "print(json.dumps(p, sort_keys=True))"
            ),
            str(standalone),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = json.loads(proc.stdout)
    assert loaded == settings._certified_physics_profiles


def test_store_idempotent_gpu_migrations_and_constraints(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA", tmp_path)
    store.init()
    store.init()  # Idempotent re-run

    with store.connect() as db:
        dispatch_cols = {r["name"]: r for r in db.execute("PRAGMA table_info(job_dispatch)")}
        assert "gpu_telemetry_json" in dispatch_cols
        assert dispatch_cols["gpu_telemetry_json"]["notnull"] == 0

        ledger_cols = {r["name"] for r in db.execute("PRAGMA table_info(gpu_spend_ledger)")}
        assert ledger_cols == {
            "job_id",
            "tier_id",
            "budget_epoch",
            "reserved_cents",
            "hourly_rate_cents",
            "min_billable_seconds",
            "settled_cents",
            "created",
            "settled_at",
        }
        indexes = {r["name"] for r in db.execute("PRAGMA index_list(gpu_spend_ledger)")}
        assert "gpu_spend_epoch" in indexes

        # Insert job + dispatch telemetry + spend ledger row; verify public() & job_events exclude telemetry
        now = time.time()
        db.execute(
            "INSERT INTO jobs(id,owner,name,status,created,updated,request,callback_hash) VALUES (?,?,?,?,?,?,?,?)",
            ("job-1", "alice", "gpu-test", "QUEUED", now, now, "{}", "h" * 64),
        )
        db.execute(
            "INSERT INTO job_dispatch(job_id, gpu_telemetry_json) VALUES (?, ?)",
            ("job-1", json.dumps(_valid_telemetry())),
        )
        db.execute(
            """INSERT INTO gpu_spend_ledger
               (job_id, tier_id, budget_epoch, reserved_cents, hourly_rate_cents,
                min_billable_seconds, settled_cents, created, settled_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("job-1", "qsim-gpu-30q-v1", "2026-12", 50, 200, 60, None, now, None),
        )
        job_row = db.execute("SELECT * FROM jobs WHERE id='job-1'").fetchone()
        pub = store.public(job_row)
        assert "gpu_telemetry_json" not in pub
        event_payload = db.execute("SELECT payload FROM job_events WHERE job_id='job-1'").fetchone()[0]
        assert "gpu_telemetry_json" not in event_payload
        assert "RTX 5060" not in event_payload

        # Deleting the job does NOT delete the gpu_spend_ledger row (non-refund invariant)
        db.execute("DELETE FROM jobs WHERE id='job-1'")
        assert db.execute("SELECT COUNT(*) FROM gpu_spend_ledger WHERE job_id='job-1'").fetchone()[0] == 1

    # CHECK constraints reject invalid ledger amounts
    for bad_values in (
        ("bad-1", "qsim-gpu-30q-v1", "2026-12", 0, 200, 60, None, 1.0, None),
        ("bad-2", "qsim-gpu-30q-v1", "2026-12", 50, 0, 60, None, 1.0, None),
        ("bad-3", "qsim-gpu-30q-v1", "2026-12", 50, 200, -1, None, 1.0, None),
        ("bad-4", "qsim-gpu-30q-v1", "2026-12", 50, 200, 60, -1, 1.0, 2.0),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            with store.connect() as db:
                db.execute(
                    """INSERT INTO gpu_spend_ledger
                       (job_id, tier_id, budget_epoch, reserved_cents, hourly_rate_cents,
                        min_billable_seconds, settled_cents, created, settled_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    bad_values,
                )


@pytest.mark.parametrize(
    "snippet",
    [
        "rx(θ) q[0];",
        "rx(π) q[0];",
        "rx(α) q[0];",
        "rx(é) q[0];",
        "rx(²) q[0];",
        "rx(٢) q[0];",
        "rx(.²) q[0];",
        "qubit[٢] q;",
    ],
)
def test_classifier_non_ascii_unicode_letters_and_digits_default_to_cpu(snippet):
    src = _make_qasm3(qubits=26, two_qubit_gates=750, extra=snippet)
    cls = gpu_routing.classify_qasm(src, "qasm3")
    assert cls.uncertain is True
    assert gpu_routing.select_qsim_tier(_prob_request(src, 26), cls, gpu_enabled=True) is None
    assert gpu_routing.select_qsim_tier(_prob_request(src, 26), cls, gpu_enabled=False) is None
    assert gpu_routing._parse_bounded_int("٢", lo=0, hi=10) is None
    assert gpu_routing._parse_bounded_int("²", lo=0, hi=10) is None


@pytest.mark.parametrize("gpu_enabled", [False, True])
@pytest.mark.parametrize("snippet", ["rx(θ) q[0];", "rx(²) q[0];", "rx(.²) q[0];"])
def test_api_enqueue_non_ascii_qasm_admits_cpu_without_500(tmp_path, monkeypatch, gpu_enabled, snippet):
    from fastapi.testclient import TestClient
    from qsim import api, auth, streams

    monkeypatch.setattr(settings, "DATA", tmp_path)
    monkeypatch.setattr(settings, "TOKEN_FILE", tmp_path / "users.json")
    settings.TOKEN_FILE.write_text(
        json.dumps([{"id": "alice", "sha256": auth.digest("alice-key"), "active": True}]),
        encoding="utf-8",
    )
    if gpu_enabled:
        monkeypatch.setenv("QSIM_GPU_ROUTING_ENABLED", "1")
        monkeypatch.setenv("QSIM_CUDA_WORKER_IMAGE", VALID_IMAGE)
        monkeypatch.setenv("QSIM_CUDA_NATIVE_SHA256", VALID_SHA)
    else:
        monkeypatch.delenv("QSIM_GPU_ROUTING_ENABLED", raising=False)
        monkeypatch.delenv("QSIM_CUDA_WORKER_IMAGE", raising=False)
        monkeypatch.delenv("QSIM_CUDA_NATIVE_SHA256", raising=False)

    circuit = _make_qasm3(qubits=26, two_qubit_gates=750, extra=snippet)
    payload = {
        "engine": "qsim",
        "operation": "basis_probabilities",
        "circuit": circuit,
        "bitstrings": ["0" * 26, "1" * 26],
    }
    streams.connections.clear()
    with TestClient(api.app) as client:
        resp = client.post(
            "/api/jobs/qasm3",
            headers={"Authorization": "Bearer alice-key", "Idempotency-Key": "unicode-test-1"},
            json=payload,
        )
    streams.connections.clear()
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    with store.connect() as db:
        job_row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        assert job_row is not None and job_row["status"] == "QUEUED"
        dispatch_row = db.execute("SELECT profile_json FROM job_dispatch WHERE job_id=?", (job_id,)).fetchone()
        assert dispatch_row is None or dispatch_row["profile_json"] is None
