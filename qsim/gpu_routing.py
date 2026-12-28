"""Pure-Python single-pass QASM admission classifier and qsim GPU routing policy."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Any

__all__ = (
    "INTERNAL_26Q_ACCELERATORS",
    "INTERNAL_28Q_ACCELERATORS",
    "DEFAULT_30Q_ACCELERATORS",
    "GPU_ROUTING_POLICY_REVISION",
    "STD_MULTI_QUBIT_GATES",
    "GPU_CIRCUIT_ERRORS",
    "QasmClassification",
    "GpuTierSpec",
    "classify_qasm",
    "select_qsim_tier",
    "make_gpu_execution_context",
    "validate_gpu_execution_context",
    "validate_gpu_telemetry",
    "is_gpu_circuit_context",
)

INTERNAL_26Q_ACCELERATORS: tuple[str, ...] = ("RTX3060", "RTX5060TI", "RTX5080")
INTERNAL_28Q_ACCELERATORS: tuple[str, ...] = ("RTX5060TI", "RTX5080")
DEFAULT_30Q_ACCELERATORS: tuple[str, ...] = ("A100-80GB",)
GPU_ROUTING_POLICY_REVISION: str = "qsim-gpu-routing-v1"

STD_MULTI_QUBIT_GATES: frozenset[str] = frozenset({
    "cx", "cy", "cz", "ch", "cp", "crx", "cry", "crz", "cu", "cu1", "cu3", "csx",
    "swap", "cswap", "ccx", "rxx", "ryy", "rzz", "dcx", "ecr", "iswap",
    "xx_plus_yy", "xx_minus_yy", "c3x", "c4x", "mcx",
})

GPU_CIRCUIT_ERRORS: Mapping[str, str] = {
    "policy_mismatch": "execution_policy_mismatch: admitted GPU context differs from runtime policy",
    "native_module_mismatch": "execution_policy_mismatch: native CUDA simulator verification failed",
    "context_mismatch": "execution_policy_mismatch: worker execution context mismatch",
    "circuit_mismatch": "execution_policy_mismatch: parsed circuit differs from admitted GPU tier",
    "cuda_unavailable": "execution_failed: CUDA driver or compatible GPU device unavailable",
    "cuda_device_invalid": "execution_failed: assigned GPU device does not meet tier requirements",
    "insufficient_vram": "resource_limit: insufficient free GPU memory for admitted tier",
    "cuda_runtime_error": "execution_failed: CUDA simulation failed on device",
    "cuda_sync_error": "execution_failed: CUDA device synchronization failed",
    "invalid_circuit": "invalid_circuit: unsupported or malformed QASM",
    "invalid_binding": "invalid_binding: invalid QASM parameter bindings",
    "unsupported_feature": "unsupported_feature: QASM feature not supported on GPU tier",
    "resource_limit": "resource_limit: circuit exceeds GPU tier resource limits",
    "output_invalid": "execution_failed: worker simulation output exceeded limits or was invalid",
    "legacy_dispatch_refused": "GPU execution profile requires Managed Jobs; contact the service operator",
}

_ALLOWED_INCLUDES: frozenset[str] = frozenset({"qelib1.inc", "stdgates.inc"})
_ALLOWED_INPUT_TYPES: frozenset[tuple[str, str]] = frozenset({
    ("float", "32"), ("float", "64"), ("angle", "32"), ("angle", "64"),
})
_DISALLOWED_CONTROL_KEYWORDS: frozenset[str] = frozenset({
    "if", "else", "for", "while", "switch", "def", "cal", "defcal",
    "extern", "delay", "box", "let",
})
_DISALLOWED_NONUNITARY_KEYWORDS: frozenset[str] = frozenset({"measure", "reset"})
_DISALLOWED_KEYWORDS: frozenset[str] = _DISALLOWED_CONTROL_KEYWORDS | _DISALLOWED_NONUNITARY_KEYWORDS

_TIER_30Q_ALLOWED_ACCELERATORS: frozenset[str] = frozenset({
    "A100-80GB", "A100", "A100-80GB-SXM", "A100-SXM",
    "A40", "A6000", "RTXA6000", "RTX-A6000",
    "RTX5060TI", "RTX5080", "RTX5090",
})
_ALLOWED_NON_V100_ACCELERATORS: frozenset[str] = (
    frozenset(INTERNAL_26Q_ACCELERATORS)
    | frozenset(INTERNAL_28Q_ACCELERATORS)
    | _TIER_30Q_ALLOWED_ACCELERATORS
)

_MAX_NESTING_DEPTH = 32
_MAX_REGISTER_SIZE = 1024
_MIN_26Q_MULTI_QUBIT_GATES = 600
_MAX_TELEMETRY_BYTES = 4096
_GPU_FILE_BYTES = 12 * 1024 * 1024

_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_INT_RE = re.compile(r"[0-9]+")
_NUM_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_IMAGE_RE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ACCEL_MODEL_RE = re.compile(r"[A-Za-z0-9 _./+-]{1,128}")
_GPU_UUID_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:MIG-)?GPU-[0-9a-fA-F]{4,}(?:-[0-9a-fA-F]+)*",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_PCI_BUS_RE = re.compile(
    r"(?:^|[^0-9a-fA-F])(?:[0-9a-fA-F]{4}[:._-])?[0-9a-fA-F]{2}[:._-][0-9a-fA-F]{2}\.[0-7](?:$|[^0-9a-fA-F])"
)
_TWO_CHAR_OPS = frozenset({
    "->", "==", "!=", "<=", ">=", "**", "<<", ">>", "&&", "||", "+=", "-=", "*=", "/=",
})
_SINGLE_CHAR_TOKENS = frozenset(";,(){}[]+-*/%:<>&|~!=")


@dataclass(frozen=True)
class QasmClassification:
    header_version: str | None
    declared_qubits: int | None
    declared_classical: int
    declared_inputs: tuple[str, ...]
    has_custom_gate: bool
    has_disallowed_control_or_nonunitary: bool
    has_unsupported_include: bool
    multi_qubit_gate_statements: int
    uncertain: bool


@dataclass(frozen=True)
class GpuTierSpec:
    tier_id: str
    min_qubits: int
    max_qubits: int
    max_circuit_chars: int
    allowed_formats: tuple[str, ...]
    allowed_operations: tuple[str, ...]
    max_shots: int | None
    min_free_vram_mib: int
    cpus: int
    memory_gb: int
    ephemeral_storage_gb: int
    infra_pattern: str
    accelerators: tuple[str, ...]
    max_fused_gate_size: Mapping[str, int]


_TIERS: dict[str, GpuTierSpec] = {
    "qsim-gpu-26q-v1": GpuTierSpec(
        tier_id="qsim-gpu-26q-v1",
        min_qubits=26,
        max_qubits=26,
        max_circuit_chars=65536,
        allowed_formats=("qasm3",),
        allowed_operations=("basis_probabilities",),
        max_shots=None,
        min_free_vram_mib=2048,
        cpus=2,
        memory_gb=16,
        ephemeral_storage_gb=30,
        infra_pattern=r"^k8s(?:/[A-Za-z0-9_.-]+)?$",
        accelerators=INTERNAL_26Q_ACCELERATORS,
        max_fused_gate_size={"basis_probabilities": 4},
    ),
    "qsim-gpu-28q-v1": GpuTierSpec(
        tier_id="qsim-gpu-28q-v1",
        min_qubits=27,
        max_qubits=28,
        max_circuit_chars=131072,
        allowed_formats=("qasm2", "qasm3"),
        allowed_operations=("basis_probabilities", "sample"),
        max_shots=4096,
        min_free_vram_mib=4096,
        cpus=2,
        memory_gb=16,
        ephemeral_storage_gb=30,
        infra_pattern=r"^k8s(?:/[A-Za-z0-9_.-]+)?$",
        accelerators=INTERNAL_28Q_ACCELERATORS,
        max_fused_gate_size={"basis_probabilities": 4, "sample": 2},
    ),
    "qsim-gpu-30q-v1": GpuTierSpec(
        tier_id="qsim-gpu-30q-v1",
        min_qubits=29,
        max_qubits=30,
        max_circuit_chars=131072,
        allowed_formats=("qasm3",),
        allowed_operations=("basis_probabilities",),
        max_shots=None,
        min_free_vram_mib=12288,
        cpus=2,
        memory_gb=16,
        ephemeral_storage_gb=30,
        infra_pattern=r"^(?:k8s|runpod)(?:/[A-Za-z0-9_.-]+)?$",
        accelerators=DEFAULT_30Q_ACCELERATORS,
        max_fused_gate_size={"basis_probabilities": 4},
    ),
}

_TIER_ALLOWED_ACCELERATORS: dict[str, frozenset[str]] = {
    "qsim-gpu-26q-v1": frozenset(INTERNAL_26Q_ACCELERATORS),
    "qsim-gpu-28q-v1": frozenset(INTERNAL_28Q_ACCELERATORS),
    "qsim-gpu-30q-v1": _TIER_30Q_ALLOWED_ACCELERATORS,
}

_TELEMETRY_KEYS: frozenset[str] = frozenset({
    "tier_id",
    "native_module",
    "native_sha256",
    "accelerator_model",
    "compute_capability",
    "vram_total_mib",
    "vram_free_before_mib",
    "vram_free_after_mib",
    "rss_peak_kib",
    "compile_seconds",
    "execution_seconds",
    "elapsed_seconds",
})


def _tokenize_qasm(source: str) -> tuple[list[tuple[str, str]], bool, bool]:
    """Single-pass linear tokenizer; returns (tokens, saw_caret_or_at, uncertain)."""
    tokens: list[tuple[str, str]] = []
    n = len(source)
    pos = 0
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0
    saw_disallowed_op = False
    uncertain = False

    while pos < n:
        ch = source[pos]
        if ch in " \t\r\n\f\v":
            pos += 1
            continue
        if ch == "/" and pos + 1 < n:
            nxt = source[pos + 1]
            if nxt == "/":
                nl = source.find("\n", pos + 2)
                pos = n if nl == -1 else nl + 1
                continue
            if nxt == "*":
                end = source.find("*/", pos + 2)
                if end == -1:
                    return [], saw_disallowed_op, True
                pos = end + 2
                continue
        if ch == '"':
            j = pos + 1
            chars: list[str] = []
            closed = False
            while j < n:
                sc = source[j]
                if sc == "\n" or sc == "\r":
                    return [], saw_disallowed_op, True
                if sc == "\\":
                    if j + 1 >= n or source[j + 1] in "\n\r":
                        return [], saw_disallowed_op, True
                    chars.append(source[j + 1])
                    j += 2
                    continue
                if sc == '"':
                    closed = True
                    j += 1
                    break
                chars.append(sc)
                j += 1
            if not closed:
                return [], saw_disallowed_op, True
            tokens.append(("STRING", "".join(chars)))
            pos = j
            continue
        if ch == "^":
            saw_disallowed_op = True
            uncertain = True
            tokens.append(("CARET", "^"))
            pos += 1
            continue
        if ch == "@":
            saw_disallowed_op = True
            uncertain = True
            tokens.append(("AT", "@"))
            pos += 1
            continue
        if ch == "{":
            brace_depth += 1
            if brace_depth > _MAX_NESTING_DEPTH:
                return [], saw_disallowed_op, True
            tokens.append(("{", "{"))
            pos += 1
            continue
        if ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return [], saw_disallowed_op, True
            tokens.append(("}", "}"))
            pos += 1
            continue
        if ch == "(":
            paren_depth += 1
            if paren_depth > _MAX_NESTING_DEPTH:
                return [], saw_disallowed_op, True
            tokens.append(("(", "("))
            pos += 1
            continue
        if ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return [], saw_disallowed_op, True
            tokens.append((")", ")"))
            pos += 1
            continue
        if ch == "[":
            bracket_depth += 1
            if bracket_depth > _MAX_NESTING_DEPTH:
                return [], saw_disallowed_op, True
            tokens.append(("[", "["))
            pos += 1
            continue
        if ch == "]":
            bracket_depth -= 1
            if bracket_depth < 0:
                return [], saw_disallowed_op, True
            tokens.append(("]", "]"))
            pos += 1
            continue
        if ch.isascii() and (ch.isalpha() or ch == "_"):
            m = _ID_RE.match(source, pos)
            if m is not None:
                tokens.append(("ID", m.group(0)))
                pos = m.end()
                continue
        if (ch.isascii() and ch.isdigit()) or (
            ch == "." and pos + 1 < n and source[pos + 1].isascii() and source[pos + 1].isdigit()
        ):
            m = _NUM_RE.match(source, pos)
            if m is not None:
                text = m.group(0)
                kind = "INT" if _INT_RE.fullmatch(text) else "NUMBER"
                tokens.append((kind, text))
                pos = m.end()
                continue
        if pos + 1 < n and source[pos:pos + 2] in _TWO_CHAR_OPS:
            op = source[pos:pos + 2]
            tokens.append(("OP", op))
            pos += 2
            continue
        if ch in _SINGLE_CHAR_TOKENS or ch == ".":
            tokens.append((ch, ch))
            pos += 1
            continue
        uncertain = True
        tokens.append(("UNKNOWN", ch))
        pos += 1

    if brace_depth != 0 or paren_depth != 0 or bracket_depth != 0:
        return [], saw_disallowed_op, True
    return tokens, saw_disallowed_op, uncertain


def _parse_bounded_int(text: str, *, lo: int, hi: int) -> int | None:
    if len(text) > 10 or not text.isascii() or not text.isdigit():
        return None
    val = int(text)
    return val if lo <= val <= hi else None


def _parse_register_declaration(
    tokens: Sequence[tuple[str, str]],
    index: int,
) -> tuple[bool, str | None, str | None, int | None, int]:
    """Parse qreg/creg/qubit/bit declaration at index.

    Returns (ok, kind, name, size, next_index) where kind is 'q' or 'c'.
    """
    n = len(tokens)
    kw = tokens[index][1]
    kind = "q" if kw in ("qreg", "qubit") else "c"
    if kw in ("qreg", "creg"):
        if (
            index + 5 < n
            and tokens[index + 1][0] == "ID"
            and tokens[index + 2][0] == "["
            and tokens[index + 3][0] == "INT"
            and tokens[index + 4][0] == "]"
            and tokens[index + 5][0] == ";"
        ):
            size = _parse_bounded_int(tokens[index + 3][1], lo=1, hi=_MAX_REGISTER_SIZE)
            if size is not None:
                return True, kind, tokens[index + 1][1], size, index + 6
    else:
        if (
            index + 2 < n
            and tokens[index + 1][0] == "ID"
            and tokens[index + 2][0] == ";"
        ):
            return True, kind, tokens[index + 1][1], 1, index + 3
        if (
            index + 5 < n
            and tokens[index + 1][0] == "["
            and tokens[index + 2][0] == "INT"
            and tokens[index + 3][0] == "]"
            and tokens[index + 4][0] == "ID"
            and tokens[index + 5][0] == ";"
        ):
            size = _parse_bounded_int(tokens[index + 2][1], lo=1, hi=_MAX_REGISTER_SIZE)
            if size is not None:
                return True, kind, tokens[index + 4][1], size, index + 6

    j = index + 1
    while j < n and tokens[j][0] != ";":
        j += 1
    return False, kind, None, None, (j + 1 if j < n else n)


def _parse_input_declaration(
    tokens: Sequence[tuple[str, str]],
    index: int,
) -> tuple[bool, str | None, int]:
    """Parse top-level QASM3 input declaration: input <float|angle>[32|64] <name>;"""
    n = len(tokens)
    if (
        index + 6 < n
        and tokens[index + 1][0] == "ID"
        and tokens[index + 2][0] == "["
        and tokens[index + 3][0] == "INT"
        and tokens[index + 4][0] == "]"
        and tokens[index + 5][0] == "ID"
        and tokens[index + 6][0] == ";"
        and (tokens[index + 1][1], tokens[index + 3][1]) in _ALLOWED_INPUT_TYPES
    ):
        return True, tokens[index + 5][1], index + 7

    j = index + 1
    while j < n and tokens[j][0] != ";":
        j += 1
    return False, None, (j + 1 if j < n else n)


def _resolve_qubit_operand(
    op_tokens: Sequence[tuple[str, str]],
    qregs: Mapping[str, int],
) -> tuple[str, int] | None:
    if len(op_tokens) == 1 and op_tokens[0][0] == "ID":
        reg = op_tokens[0][1]
        if qregs.get(reg) == 1:
            return (reg, 0)
        return None
    if (
        len(op_tokens) == 4
        and op_tokens[0][0] == "ID"
        and op_tokens[1][0] == "["
        and op_tokens[2][0] == "INT"
        and op_tokens[3][0] == "]"
    ):
        reg = op_tokens[0][1]
        size = qregs.get(reg)
        if size is None:
            return None
        idx = _parse_bounded_int(op_tokens[2][1], lo=0, hi=size - 1)
        if idx is not None:
            return (reg, idx)
    return None


def _skip_to_semicolon(tokens: Sequence[tuple[str, str]], index: int) -> tuple[int, bool, bool]:
    """Advance past next top-level semicolon; returns (next_index, saw_disallowed, saw_control_or_op)."""
    n = len(tokens)
    j = index
    saw_disallowed = False
    saw_control = False
    while j < n:
        tk, tv = tokens[j]
        if tk == ";":
            return j + 1, saw_disallowed, saw_control
        if tk in ("CARET", "AT"):
            saw_disallowed = True
            saw_control = True
        elif tk == "ID" and tv in _DISALLOWED_KEYWORDS:
            saw_disallowed = True
            if tv in _DISALLOWED_CONTROL_KEYWORDS:
                saw_control = True
        j += 1
    return n, saw_disallowed, saw_control


def _skip_brace_block(tokens: Sequence[tuple[str, str]], index: int) -> tuple[int, bool, bool, bool]:
    """Skip a balanced { ... } block starting at '{'.

    Returns (next_index, balanced, saw_disallowed, saw_control).
    """
    n = len(tokens)
    if index >= n or tokens[index][0] != "{":
        return index, False, False, False
    depth = 1
    j = index + 1
    saw_disallowed = False
    saw_control = False
    while j < n and depth > 0:
        tk, tv = tokens[j]
        if tk == "{":
            depth += 1
        elif tk == "}":
            depth -= 1
        elif tk in ("CARET", "AT"):
            saw_disallowed = True
            saw_control = True
        elif tk == "ID" and tv in _DISALLOWED_KEYWORDS:
            saw_disallowed = True
            if tv in _DISALLOWED_CONTROL_KEYWORDS:
                saw_control = True
        j += 1
    return j, depth == 0, saw_disallowed, saw_control


def _is_assignment_measure(tokens: Sequence[tuple[str, str]], index: int) -> bool:
    """Detect QASM3 assignment measurement: <id> [ '[' <int> ']' ] = measure ..."""
    n = len(tokens)
    if index >= n or tokens[index][0] != "ID":
        return False
    j = index + 1
    if (
        j + 2 < n
        and tokens[j][0] == "["
        and tokens[j + 1][0] == "INT"
        and tokens[j + 2][0] == "]"
    ):
        j += 3
    return (
        j + 1 < n
        and tokens[j][0] == "="
        and tokens[j + 1] == ("ID", "measure")
    )


def classify_qasm(source: str, input_format: str) -> QasmClassification:
    """Classify QASM2/QASM3 source in linear time with zero solver imports."""
    if not isinstance(source, str) or not isinstance(input_format, str):
        return QasmClassification(
            header_version=None,
            declared_qubits=None,
            declared_classical=0,
            declared_inputs=(),
            has_custom_gate=False,
            has_disallowed_control_or_nonunitary=False,
            has_unsupported_include=False,
            multi_qubit_gate_statements=0,
            uncertain=True,
        )

    tokens, saw_disallowed_op, tok_uncertain = _tokenize_qasm(source)
    uncertain = tok_uncertain or input_format not in ("qasm2", "qasm3")
    has_disallowed = saw_disallowed_op
    if not tokens:
        return QasmClassification(
            header_version=None,
            declared_qubits=None,
            declared_classical=0,
            declared_inputs=(),
            has_custom_gate=False,
            has_disallowed_control_or_nonunitary=has_disallowed,
            has_unsupported_include=False,
            multi_qubit_gate_statements=0,
            uncertain=True,
        )

    n = len(tokens)
    i = 0
    header_version: str | None = None
    if (
        i + 2 < n
        and tokens[i] == ("ID", "OPENQASM")
        and tokens[i + 1][0] == "NUMBER"
        and tokens[i + 1][1] in ("2.0", "3.0")
        and tokens[i + 2][0] == ";"
    ):
        header_version = tokens[i + 1][1]
        i = 3
    else:
        uncertain = True
        if tokens[0] == ("ID", "OPENQASM"):
            i, d_flag, c_flag = _skip_to_semicolon(tokens, 1)
            has_disallowed = has_disallowed or d_flag
            uncertain = uncertain or c_flag

    qregs: dict[str, int] = {}
    cregs: dict[str, int] = {}
    invalid_registers = False
    declared_inputs_list: list[str] = []
    declared_inputs_seen: set[str] = set()
    custom_gate_names: set[str] = set()
    has_custom_gate = False
    has_unsupported_include = False
    multi_qubit_gate_statements = 0

    while i < n:
        tk, tv = tokens[i]
        if tk == ";":
            i += 1
            continue

        if tk == "ID" and tv == "include":
            if (
                i + 2 < n
                and tokens[i + 1][0] == "STRING"
                and tokens[i + 2][0] == ";"
            ):
                inc_name = tokens[i + 1][1]
                if inc_name not in _ALLOWED_INCLUDES:
                    has_unsupported_include = True
                    uncertain = True
                i += 3
            else:
                has_unsupported_include = True
                uncertain = True
                i, d_flag, _ = _skip_to_semicolon(tokens, i + 1)
                has_disallowed = has_disallowed or d_flag
            continue

        if tk == "ID" and tv == "input":
            ok, inp_name, next_i = _parse_input_declaration(tokens, i)
            if ok and inp_name is not None:
                if inp_name in declared_inputs_seen or input_format != "qasm3":
                    uncertain = True
                else:
                    declared_inputs_seen.add(inp_name)
                    declared_inputs_list.append(inp_name)
            else:
                uncertain = True
            i = next_i
            continue

        if tk == "ID" and tv in ("qreg", "creg", "qubit", "bit"):
            ok, reg_kind, reg_name, reg_size, next_i = _parse_register_declaration(tokens, i)
            if not ok or reg_name is None or reg_size is None:
                invalid_registers = True
                uncertain = True
            elif reg_name in qregs or reg_name in cregs:
                invalid_registers = True
                uncertain = True
            elif reg_kind == "q":
                qregs[reg_name] = reg_size
            else:
                cregs[reg_name] = reg_size
            i = next_i
            continue

        if tk == "ID" and tv in ("gate", "opaque"):
            has_custom_gate = True
            if i + 1 < n and tokens[i + 1][0] == "ID":
                custom_gate_names.add(tokens[i + 1][1])
            else:
                uncertain = True
            if tv == "opaque":
                i, d_flag, c_flag = _skip_to_semicolon(tokens, i + 1)
                has_disallowed = has_disallowed or d_flag
                uncertain = uncertain or c_flag
            else:
                j = i + 1
                while j < n and tokens[j][0] not in ("{", ";"):
                    if tokens[j][0] in ("CARET", "AT"):
                        has_disallowed = True
                        uncertain = True
                    j += 1
                if j < n and tokens[j][0] == "{":
                    next_i, balanced, d_flag, c_flag = _skip_brace_block(tokens, j)
                    has_disallowed = has_disallowed or d_flag
                    uncertain = uncertain or (not balanced) or c_flag
                    i = next_i
                else:
                    uncertain = True
                    i = j + 1 if j < n else n
            continue

        if tk == "ID" and tv in ("const", "barrier"):
            i, d_flag, c_flag = _skip_to_semicolon(tokens, i + 1)
            has_disallowed = has_disallowed or d_flag
            uncertain = uncertain or c_flag
            continue

        if tk == "ID" and tv in _DISALLOWED_NONUNITARY_KEYWORDS:
            has_disallowed = True
            i, d_flag, c_flag = _skip_to_semicolon(tokens, i + 1)
            has_disallowed = has_disallowed or d_flag
            uncertain = uncertain or c_flag
            continue

        if _is_assignment_measure(tokens, i):
            has_disallowed = True
            i, d_flag, c_flag = _skip_to_semicolon(tokens, i + 1)
            has_disallowed = has_disallowed or d_flag
            uncertain = uncertain or c_flag
            continue

        if tk == "ID" and tv in _DISALLOWED_CONTROL_KEYWORDS:
            has_disallowed = True
            uncertain = True
            j = i + 1
            if j < n and tokens[j][0] == "(":
                pdepth = 1
                j += 1
                while j < n and pdepth > 0:
                    if tokens[j][0] == "(":
                        pdepth += 1
                    elif tokens[j][0] == ")":
                        pdepth -= 1
                    j += 1
            while j < n and tokens[j][0] not in ("{", ";"):
                j += 1
            if j < n and tokens[j][0] == "{":
                next_i, _, _, _ = _skip_brace_block(tokens, j)
                i = next_i
            else:
                i = j + 1 if j < n else n
            continue

        if tk != "ID":
            uncertain = True
            if tk == "{":
                next_i, _, d_flag, _ = _skip_brace_block(tokens, i)
                has_disallowed = has_disallowed or d_flag
                i = next_i
            else:
                i, d_flag, _ = _skip_to_semicolon(tokens, i + 1)
                has_disallowed = has_disallowed or d_flag
            continue

        # Gate application statement: <gate_name> [ ( <balanced_params> ) ] <op_1> , <op_2> ... ;
        gate_name = tv
        j = i + 1
        stmt_bad = False

        if j < n and tokens[j][0] == "(":
            pdepth = 1
            j += 1
            while j < n and pdepth > 0:
                ptk, ptv = tokens[j]
                if ptk == "(":
                    pdepth += 1
                elif ptk == ")":
                    pdepth -= 1
                elif ptk in ("CARET", "AT"):
                    has_disallowed = True
                    uncertain = True
                    stmt_bad = True
                elif ptk == "ID" and ptv in _DISALLOWED_KEYWORDS:
                    has_disallowed = True
                    if ptv in _DISALLOWED_CONTROL_KEYWORDS:
                        uncertain = True
                    stmt_bad = True
                j += 1
            if pdepth != 0:
                uncertain = True
                break

        # Scan operand tokens up to ';'
        operand_groups: list[list[tuple[str, str]]] = []
        current_group: list[tuple[str, str]] = []
        found_semi = False
        while j < n:
            otk, otv = tokens[j]
            if otk == ";":
                found_semi = True
                j += 1
                break
            if otk == ",":
                operand_groups.append(current_group)
                current_group = []
                j += 1
                continue
            if otk in ("CARET", "AT"):
                has_disallowed = True
                uncertain = True
                stmt_bad = True
            elif otk == "ID" and otv in _DISALLOWED_KEYWORDS:
                has_disallowed = True
                if otv in _DISALLOWED_CONTROL_KEYWORDS:
                    uncertain = True
                stmt_bad = True
            elif otk == "{":
                # Unexpected block inside statement
                uncertain = True
                stmt_bad = True
                next_j, _, d_flag, _ = _skip_brace_block(tokens, j)
                has_disallowed = has_disallowed or d_flag
                j = next_j
                found_semi = True
                break
            current_group.append((otk, otv))
            j += 1

        if current_group:
            operand_groups.append(current_group)
        elif operand_groups:
            # Trailing comma before ';'
            uncertain = True
            stmt_bad = True

        if not found_semi:
            uncertain = True
            stmt_bad = True

        i = j

        if stmt_bad:
            continue

        if not operand_groups:
            # Zero-operand statement such as gphase(theta);
            if gate_name != "gphase" and gate_name not in custom_gate_names:
                uncertain = True
            continue

        resolved: list[tuple[str, int]] = []
        all_resolved = True
        for group in operand_groups:
            op = _resolve_qubit_operand(group, qregs)
            if op is None:
                all_resolved = False
                break
            resolved.append(op)

        if not all_resolved:
            uncertain = True
            continue

        if len(resolved) >= 2:
            distinct_count = len(set(resolved))
            if distinct_count != len(resolved):
                uncertain = True
            elif gate_name in custom_gate_names:
                pass
            elif gate_name in STD_MULTI_QUBIT_GATES:
                if distinct_count >= 2:
                    multi_qubit_gate_statements += 1
            else:
                uncertain = True

    declared_qubits: int | None = None if invalid_registers else sum(qregs.values())
    declared_classical = 0 if invalid_registers else sum(cregs.values())

    return QasmClassification(
        header_version=header_version,
        declared_qubits=declared_qubits,
        declared_classical=declared_classical,
        declared_inputs=tuple(declared_inputs_list),
        has_custom_gate=has_custom_gate,
        has_disallowed_control_or_nonunitary=has_disallowed,
        has_unsupported_include=has_unsupported_include,
        multi_qubit_gate_statements=multi_qubit_gate_statements,
        uncertain=uncertain,
    )


def _valid_bitstrings_for_width(bitstrings: object, width: int) -> bool:
    if not isinstance(bitstrings, Sequence) or isinstance(bitstrings, (str, bytes)) or not bitstrings:
        return False
    return all(
        isinstance(bs, str) and len(bs) == width and set(bs) <= {"0", "1"}
        for bs in bitstrings
    )


def _bindings_match(
    request: Mapping[str, object],
    classification: QasmClassification,
    input_format: str,
) -> bool:
    raw_bindings = request.get("bindings")
    if raw_bindings is None:
        bindings: Mapping[str, object] = {}
    elif isinstance(raw_bindings, Mapping):
        bindings = raw_bindings
    else:
        return False
    if input_format == "qasm2":
        return not classification.declared_inputs and not bindings
    return set(classification.declared_inputs) == set(bindings.keys())


def select_qsim_tier(
    request: Mapping[str, object],
    classification: QasmClassification,
    *,
    gpu_enabled: bool,
    enable_28q: bool = False,
    enable_30q: bool = False,
) -> str | None:
    """Return the certified GPU tier ID for a request, or None for CPU dispatch."""
    if not gpu_enabled or not isinstance(request, Mapping) or not isinstance(classification, QasmClassification):
        return None
    if request.get("engine") != "qsim":
        return None

    input_format = request.get("input_format")
    operation = request.get("operation")
    if input_format not in ("qasm2", "qasm3") or operation not in ("basis_probabilities", "sample"):
        return None

    expected_header = "2.0" if input_format == "qasm2" else "3.0"
    if (
        classification.uncertain
        or classification.has_unsupported_include
        or classification.header_version != expected_header
        or classification.declared_qubits is None
    ):
        return None

    width = classification.declared_qubits
    circuit = request.get("circuit")
    if circuit is not None and not isinstance(circuit, str):
        return None

    if width == 26:
        tier = _TIERS["qsim-gpu-26q-v1"]
        if circuit is not None and len(circuit) > tier.max_circuit_chars:
            return None
        if (
            input_format == "qasm3"
            and operation == "basis_probabilities"
            and classification.declared_classical == 0
            and not classification.has_custom_gate
            and not classification.has_disallowed_control_or_nonunitary
            and classification.multi_qubit_gate_statements >= _MIN_26Q_MULTI_QUBIT_GATES
            and _valid_bitstrings_for_width(request.get("bitstrings"), 26)
            and _bindings_match(request, classification, input_format)
        ):
            return tier.tier_id
        return None

    if 27 <= width <= 28:
        if not enable_28q:
            return None
        tier = _TIERS["qsim-gpu-28q-v1"]
        if circuit is not None and len(circuit) > tier.max_circuit_chars:
            return None
        if not _bindings_match(request, classification, input_format):
            return None
        if operation == "basis_probabilities":
            if (
                input_format == "qasm3"
                and classification.declared_classical == 0
                and not classification.has_disallowed_control_or_nonunitary
                and _valid_bitstrings_for_width(request.get("bitstrings"), width)
            ):
                return tier.tier_id
            return None
        if operation == "sample":
            shots = request.get("shots")
            if (
                type(shots) is int
                and tier.max_shots is not None
                and 1 <= shots <= tier.max_shots
                and classification.declared_classical >= 1
                and classification.declared_classical * shots <= 1_000_000
            ):
                return tier.tier_id
            return None
        return None

    if 29 <= width <= 30:
        if not enable_30q:
            return None
        tier = _TIERS["qsim-gpu-30q-v1"]
        if circuit is not None and len(circuit) > tier.max_circuit_chars:
            return None
        if (
            input_format == "qasm3"
            and operation == "basis_probabilities"
            and classification.declared_classical == 0
            and not classification.has_disallowed_control_or_nonunitary
            and _valid_bitstrings_for_width(request.get("bitstrings"), width)
            and _bindings_match(request, classification, input_format)
        ):
            return tier.tier_id
        return None

    return None


def make_gpu_execution_context(
    tier_id: str,
    classification: QasmClassification,
    request: Mapping[str, object],
    *,
    image: str,
    native_sha256: str,
    infra: str,
    accelerators: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build and strictly validate an immutable kind='qsim-gpu' profile_json context."""
    tier = _TIERS.get(tier_id)
    if tier is None or not isinstance(classification, QasmClassification) or not isinstance(request, Mapping):
        raise ValueError("execution_policy_mismatch: unknown GPU tier or invalid admission inputs")
    accel_list = list(tier.accelerators) if accelerators is None else list(accelerators)
    context: dict[str, Any] = {
        "kind": "qsim-gpu",
        "version": 1,
        "tier_id": tier.tier_id,
        "policy_revision": GPU_ROUTING_POLICY_REVISION,
        "worker_profile": {
            "version": 1,
            "id": tier.tier_id,
            "backend": "cuda",
            "image": image,
            "native_module": "qsimcirq.qsim_cuda",
            "native_sha256": native_sha256,
            "resources": {
                "infra": infra,
                "cpus": tier.cpus,
                "memory": tier.memory_gb,
                "ephemeral_storage_gb": tier.ephemeral_storage_gb,
                "use_spot": False,
                "gpus": 1,
                "accelerators": accel_list,
            },
            "isolation": {
                "address_space_bytes": None,
                "file_bytes": _GPU_FILE_BYTES,
                "core_bytes": 0,
                "native_threads": 1,
                "uid": 1000,
            },
            "execution": {
                "min_qubits": tier.min_qubits,
                "max_qubits": tier.max_qubits,
                "max_circuit_chars": tier.max_circuit_chars,
                "allowed_formats": list(tier.allowed_formats),
                "allowed_operations": list(tier.allowed_operations),
                "max_shots": tier.max_shots,
                "min_free_vram_mib": tier.min_free_vram_mib,
                "gpu_mode": 0,
                "max_fused_gate_size": dict(tier.max_fused_gate_size),
            },
        },
        "admission_summary": {
            "declared_qubits": classification.declared_qubits,
            "multi_qubit_gate_statements": classification.multi_qubit_gate_statements,
            "input_format": request.get("input_format"),
            "operation": request.get("operation"),
        },
    }
    return validate_gpu_execution_context(context, request)


def _is_valid_image_digest(image: object) -> bool:
    return (
        isinstance(image, str)
        and not image.startswith("docker:")
        and _IMAGE_RE.fullmatch(image) is not None
    )


def _is_valid_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _is_valid_non_v100_accelerator(name: object, allowed: frozenset[str]) -> bool:
    return (
        isinstance(name, str)
        and "v100" not in name.lower()
        and name in allowed
    )


def validate_gpu_execution_context(
    context: Mapping[str, object],
    request: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Strictly validate a persisted or transported kind='qsim-gpu' execution context."""
    try:
        if not isinstance(context, Mapping):
            raise ValueError()
        if set(context.keys()) != {
            "kind", "version", "tier_id", "policy_revision", "worker_profile", "admission_summary",
        }:
            raise ValueError()
        if context["kind"] != "qsim-gpu":
            raise ValueError()
        if type(context["version"]) is not int or context["version"] != 1:
            raise ValueError()
        tier_id = context["tier_id"]
        if not isinstance(tier_id, str) or tier_id not in _TIERS:
            raise ValueError()
        tier = _TIERS[tier_id]
        if context["policy_revision"] != GPU_ROUTING_POLICY_REVISION:
            raise ValueError()

        wp = context["worker_profile"]
        if not isinstance(wp, Mapping) or set(wp.keys()) != {
            "version", "id", "backend", "image", "native_module",
            "native_sha256", "resources", "isolation", "execution",
        }:
            raise ValueError()
        if (
            type(wp["version"]) is not int
            or wp["version"] != 1
            or wp["id"] != tier.tier_id
            or wp["backend"] != "cuda"
            or not _is_valid_image_digest(wp["image"])
            or wp["native_module"] != "qsimcirq.qsim_cuda"
            or not _is_valid_sha256(wp["native_sha256"])
        ):
            raise ValueError()

        res = wp["resources"]
        if not isinstance(res, Mapping) or set(res.keys()) != {
            "infra", "cpus", "memory", "ephemeral_storage_gb",
            "use_spot", "gpus", "accelerators",
        }:
            raise ValueError()
        infra = res["infra"]
        if not isinstance(infra, str) or re.fullmatch(tier.infra_pattern, infra) is None:
            raise ValueError()
        if (
            type(res["cpus"]) is not int or res["cpus"] != tier.cpus
            or type(res["memory"]) is not int or res["memory"] != tier.memory_gb
            or type(res["ephemeral_storage_gb"]) is not int or res["ephemeral_storage_gb"] != tier.ephemeral_storage_gb
            or type(res["use_spot"]) is not bool or res["use_spot"] is not False
            or type(res["gpus"]) is not int or res["gpus"] != 1
        ):
            raise ValueError()
        accels = res["accelerators"]
        allowed_accels = _TIER_ALLOWED_ACCELERATORS[tier.tier_id]
        if (
            type(accels) is not list
            or not accels
            or len(accels) != len(set(accels))
            or any(not _is_valid_non_v100_accelerator(a, allowed_accels) for a in accels)
        ):
            raise ValueError()

        iso = wp["isolation"]
        if not isinstance(iso, Mapping) or set(iso.keys()) != {
            "address_space_bytes", "file_bytes", "core_bytes", "native_threads", "uid",
        }:
            raise ValueError()
        if (
            iso["address_space_bytes"] is not None
            or type(iso["file_bytes"]) is not int or iso["file_bytes"] != _GPU_FILE_BYTES
            or type(iso["core_bytes"]) is not int or iso["core_bytes"] != 0
            or type(iso["native_threads"]) is not int or iso["native_threads"] != 1
            or type(iso["uid"]) is not int or iso["uid"] != 1000
        ):
            raise ValueError()

        exe = wp["execution"]
        if not isinstance(exe, Mapping) or set(exe.keys()) != {
            "min_qubits", "max_qubits", "max_circuit_chars",
            "allowed_formats", "allowed_operations", "max_shots",
            "min_free_vram_mib", "gpu_mode", "max_fused_gate_size",
        }:
            raise ValueError()
        if (
            type(exe["min_qubits"]) is not int or exe["min_qubits"] != tier.min_qubits
            or type(exe["max_qubits"]) is not int or exe["max_qubits"] != tier.max_qubits
            or type(exe["max_circuit_chars"]) is not int or exe["max_circuit_chars"] != tier.max_circuit_chars
            or type(exe["allowed_formats"]) is not list or exe["allowed_formats"] != list(tier.allowed_formats)
            or type(exe["allowed_operations"]) is not list or exe["allowed_operations"] != list(tier.allowed_operations)
            or type(exe["min_free_vram_mib"]) is not int or exe["min_free_vram_mib"] != tier.min_free_vram_mib
            or type(exe["gpu_mode"]) is not int or exe["gpu_mode"] != 0
        ):
            raise ValueError()
        if tier.max_shots is None:
            if exe["max_shots"] is not None:
                raise ValueError()
        elif type(exe["max_shots"]) is not int or exe["max_shots"] != tier.max_shots:
            raise ValueError()
        fused = exe["max_fused_gate_size"]
        if (
            type(fused) is not dict
            or set(fused.keys()) != set(tier.max_fused_gate_size.keys())
            or any(type(v) is not int or v != tier.max_fused_gate_size[k] for k, v in fused.items())
        ):
            raise ValueError()

        adm = context["admission_summary"]
        if not isinstance(adm, Mapping) or set(adm.keys()) != {
            "declared_qubits", "multi_qubit_gate_statements", "input_format", "operation",
        }:
            raise ValueError()
        declared_qubits = adm["declared_qubits"]
        mq_gates = adm["multi_qubit_gate_statements"]
        adm_format = adm["input_format"]
        adm_op = adm["operation"]
        if (
            type(declared_qubits) is not int
            or not (tier.min_qubits <= declared_qubits <= tier.max_qubits)
            or type(mq_gates) is not int
            or mq_gates < 0
            or (tier.tier_id == "qsim-gpu-26q-v1" and mq_gates < _MIN_26Q_MULTI_QUBIT_GATES)
            or not isinstance(adm_format, str) or adm_format not in tier.allowed_formats
            or not isinstance(adm_op, str) or adm_op not in tier.allowed_operations
            or (adm_format == "qasm2" and adm_op == "basis_probabilities")
        ):
            raise ValueError()

        if request is not None:
            if not isinstance(request, Mapping):
                raise ValueError()
            if (
                request.get("engine") != "qsim"
                or request.get("input_format") != adm_format
                or request.get("operation") != adm_op
            ):
                raise ValueError()
            if "circuit" in request:
                circuit = request["circuit"]
                if not isinstance(circuit, str) or not (1 <= len(circuit) <= tier.max_circuit_chars):
                    raise ValueError()
            if adm_op == "basis_probabilities":
                if not _valid_bitstrings_for_width(request.get("bitstrings"), declared_qubits):
                    raise ValueError()
            elif adm_op == "sample":
                shots = request.get("shots")
                if type(shots) is not int or tier.max_shots is None or not (1 <= shots <= tier.max_shots):
                    raise ValueError()

        encoded = json.dumps(context, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return json.loads(encoded)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError("execution_policy_mismatch: invalid GPU execution context") from None


def _is_finite_nonbool_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_sanitized_accelerator_model(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if _ACCEL_MODEL_RE.fullmatch(value) is None:
        return False
    if "v100" in value.lower():
        return False
    if _GPU_UUID_RE.search(value) is not None or _UUID_RE.search(value) is not None:
        return False
    if _PCI_BUS_RE.search(value) is not None:
        return False
    return True


def validate_gpu_telemetry(
    telemetry: Mapping[str, object],
    context: Mapping[str, object],
    *,
    require_complete: bool = True,
) -> dict[str, Any]:
    """Validate bounded worker GPU telemetry against an admitted GPU execution context."""
    valid_ctx = validate_gpu_execution_context(context)
    try:
        if not isinstance(telemetry, Mapping):
            raise ValueError()
        keys = set(telemetry.keys())
        if not keys <= _TELEMETRY_KEYS:
            raise ValueError()
        if require_complete and keys != _TELEMETRY_KEYS:
            raise ValueError()
        for raw_val in telemetry.values():
            if raw_val is not None and type(raw_val) not in (str, int, float):
                raise ValueError()
            if isinstance(raw_val, str) and len(raw_val) > 256:
                raise ValueError()

        raw_encoded = json.dumps(telemetry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(raw_encoded) > _MAX_TELEMETRY_BYTES:
            raise ValueError()

        wp = valid_ctx["worker_profile"]
        cleaned: dict[str, Any] = {}

        def _require_or_none(field: str) -> tuple[bool, Any]:
            if field not in telemetry or telemetry[field] is None:
                if require_complete:
                    raise ValueError()
                return False, None
            return True, telemetry[field]

        present, val = _require_or_none("tier_id")
        if present:
            if not isinstance(val, str) or val != valid_ctx["tier_id"]:
                raise ValueError()
            cleaned["tier_id"] = val

        present, val = _require_or_none("native_module")
        if present:
            if not isinstance(val, str) or val != wp["native_module"]:
                raise ValueError()
            cleaned["native_module"] = val

        present, val = _require_or_none("native_sha256")
        if present:
            if not isinstance(val, str) or val != wp["native_sha256"]:
                raise ValueError()
            cleaned["native_sha256"] = val

        present, val = _require_or_none("accelerator_model")
        if present:
            if not _is_sanitized_accelerator_model(val):
                raise ValueError()
            cleaned["accelerator_model"] = val

        present, val = _require_or_none("compute_capability")
        if present:
            if not _is_finite_nonbool_number(val) or not (0.0 < float(val) < 100.0):
                raise ValueError()
            if require_complete and float(val) < 8.0:
                raise ValueError()
            cleaned["compute_capability"] = val

        present, vram_total = _require_or_none("vram_total_mib")
        if present:
            if not _is_finite_nonbool_number(vram_total) or float(vram_total) <= 0.0:
                raise ValueError()
            cleaned["vram_total_mib"] = vram_total

        for vram_field in ("vram_free_before_mib", "vram_free_after_mib"):
            present, val = _require_or_none(vram_field)
            if present:
                if not _is_finite_nonbool_number(val) or float(val) < 0.0:
                    raise ValueError()
                if "vram_total_mib" in cleaned and float(val) > float(cleaned["vram_total_mib"]):
                    raise ValueError()
                cleaned[vram_field] = val

        present, val = _require_or_none("rss_peak_kib")
        if present:
            if type(val) is not int or val < 0:
                raise ValueError()
            cleaned["rss_peak_kib"] = val

        for time_field in ("compile_seconds", "execution_seconds", "elapsed_seconds"):
            present, val = _require_or_none(time_field)
            if present:
                if not _is_finite_nonbool_number(val) or float(val) < 0.0:
                    raise ValueError()
                cleaned[time_field] = val

        final_encoded = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(final_encoded) > _MAX_TELEMETRY_BYTES:
            raise ValueError()
        return json.loads(final_encoded.decode("utf-8"))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError("invalid_result: invalid GPU telemetry") from None


def is_gpu_circuit_context(context: object) -> bool:
    """Return True if context is a kind='qsim-gpu' mapping."""
    return isinstance(context, Mapping) and context.get("kind") == "qsim-gpu"
