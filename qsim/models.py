import math
from typing import Literal, Annotated, ClassVar
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, BeforeValidator
from . import gpu_routing
from .qasm_adapter import SUPPORTED_COMBINATIONS


MAX_BINDINGS = 256
MAX_BINDING_NAME_LENGTH = 256


def finite_bindings(value):
    if not isinstance(value, dict):
        raise ValueError("bindings must be a mapping of names to finite numbers")
    if len(value) > MAX_BINDINGS:
        raise ValueError("bindings accept at most 256 entries")
    if any(not isinstance(name, str) or not 1 <= len(name) <= MAX_BINDING_NAME_LENGTH for name in value):
        raise ValueError("binding names must contain 1–256 characters")
    normalized = {}
    for name, number in value.items():
        if not isinstance(name, str) or type(number) not in (int, float):
            raise ValueError("bindings require string names and finite numeric values")
        try:
            number = float(number)
        except (OverflowError, ValueError):
            raise ValueError("binding values must be representable as finite floats") from None
        if not math.isfinite(number):
            raise ValueError("binding values must be finite")
        normalized[name] = 0.0 if number == 0 else number
    return normalized


Bindings = Annotated[
    dict[Annotated[str, Field(min_length=1, max_length=MAX_BINDING_NAME_LENGTH)], float],
    Field(max_length=MAX_BINDINGS), BeforeValidator(finite_bindings),
]

class Submission(BaseModel):
    engine: Literal["clifft", "qsim", "aer"] = "clifft"
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(default="Untitled circuit", min_length=1, max_length=80)
    circuit: str = Field(min_length=1, max_length=131072)
    shots: int = Field(default=1000, ge=1, le=10000)
    seed: int = Field(default=42, ge=0, le=2**63-1)
    input_format: Literal["stim", "qasm2", "qasm3"] = "stim"
    operation: Literal["sample", "basis_probabilities"] = "sample"
    bitstrings: list[Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[01]+$")]] | None = Field(default=None, min_length=1, max_length=256)
    bit_order: Literal["big", "little"] = "big"
    bindings: Bindings = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_operation(self):
        if self.engine == "aer":
            if self.input_format not in ("qasm2", "qasm3") or self.operation != "sample":
                raise ValueError("Aer supports only OpenQASM sampling")
            if self.bindings:
                raise ValueError("Aer does not accept parameter bindings")
        if self.engine == "qsim" and self.input_format == "stim":
            raise ValueError("qsim supports OpenQASM requests")
        if self.input_format != "qasm3" and "bindings" in self.model_fields_set:
            raise ValueError("bindings are only accepted for OpenQASM 3")
        if self.input_format == "qasm3":
            if "operation" not in self.model_fields_set:
                raise ValueError("OpenQASM 3 requires an explicit operation")
            if self.operation == "basis_probabilities" and self.model_fields_set & {"shots", "seed"}:
                raise ValueError("Probability requests do not accept shots or seed")
        if self.operation == "basis_probabilities":
            if not self.bitstrings:
                raise ValueError("basis_probabilities requires bitstrings")
            if len({len(value) for value in self.bitstrings}) != 1:
                raise ValueError("bitstrings must have equal lengths")
        elif self.bitstrings is not None:
            raise ValueError("bitstrings is only valid for basis_probabilities")
        if self.input_format in ("qasm2", "qasm3") and self.operation == "sample":
            if self.model_fields_set & {"bitstrings", "bit_order"}:
                raise ValueError("QASM sampling does not accept bitstrings or bit_order")
        if self.input_format == "qasm3" or (self.input_format == "qasm2" and self.operation == "sample"):
            if self.operation not in SUPPORTED_COMBINATIONS.get(self.engine, {}).get(self.input_format, ()):
                raise ValueError("This QASM operation requires a supported engine; select a documented engine and operation")
        self._validate_circuit_length_and_tier()
        return self

    def _validate_circuit_length_and_tier(self):
        if self.input_format not in ("qasm2", "qasm3"):
            if len(self.circuit) > 65536:
                raise ValueError("Circuit exceeds the 65,536-character limit")
            return

        classification = gpu_routing.classify_qasm(self.circuit, self.input_format)
        width = classification.declared_qubits
        expected_header = "2.0" if self.input_format == "qasm2" else "3.0"

        if len(self.circuit) > 65536:
            if (
                self.engine != "qsim"
                or width not in (27, 28, 29, 30)
                or classification.header_version != expected_header
                or classification.has_unsupported_include
                or classification.uncertain
            ):
                raise ValueError(
                    "Circuits exceeding 65,536 characters require verified 27–30 qubit qsim OpenQASM"
                )

        if self.engine == "clifft" or width is None or width <= 26:
            return

        if self.engine != "qsim":
            raise ValueError("Circuits with more than 26 qubits are not supported on this engine")
        if width > 30:
            raise ValueError("Circuits exceeding 30 qubits are not supported")
        if (
            classification.header_version != expected_header
            or classification.has_unsupported_include
            or classification.uncertain
        ):
            raise ValueError(
                "Circuits with 27–30 qubits require a matching OpenQASM header, allowlisted includes, and supported syntax"
            )
        if self.input_format == "qasm3" and set(classification.declared_inputs) != set(self.bindings):
            raise ValueError("Declared OpenQASM 3 inputs must match provided bindings for 27–30 qubit circuits")

        if self.operation == "basis_probabilities":
            if self.input_format != "qasm3":
                raise ValueError("Basis probabilities for 27–30 qubits require OpenQASM 3")
            if not self.bitstrings or len(self.bitstrings[0]) != width:
                raise ValueError("Bitstring length must match declared qubit count")
            if classification.declared_classical != 0:
                raise ValueError("Basis probabilities for 27–30 qubits do not allow classical registers")
            if classification.has_disallowed_control_or_nonunitary:
                raise ValueError(
                    "Basis probabilities for 27–30 qubits require unitary OpenQASM 3 without control flow or non-unitary statements"
                )
        elif self.operation == "sample":
            if width > 28:
                raise ValueError("Sampling is not supported for 29–30 qubit circuits")
            if self.shots > 4096:
                raise ValueError("Sampling for 27–28 qubit circuits accepts at most 4,096 shots")
            if classification.declared_classical < 1:
                raise ValueError("Sampling for 27–28 qubit circuits requires at least one declared classical bit")
            if classification.declared_classical * self.shots > 1_000_000:
                raise ValueError("Classical sample output exceeds 1,000,000 cells")


class StimSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(default="Untitled circuit", min_length=1, max_length=80)
    circuit: str = Field(min_length=1, max_length=65536)
    shots: int = Field(default=1000, ge=1, le=10000)
    seed: int = Field(default=42, ge=0, le=2**63-1)


class QasmSubmission(BaseModel):
    _input_format: ClassVar[str] = "qasm2"
    engine: Literal["clifft", "qsim", "aer"] = "clifft"
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(default="Untitled circuit", min_length=1, max_length=80)
    circuit: str = Field(min_length=1, max_length=131072)
    operation: Literal["sample", "basis_probabilities"] = "basis_probabilities"
    shots: int = Field(default=1000, ge=1, le=10000)
    seed: int = Field(default=42, ge=0, le=2**63-1)
    bitstrings: list[Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[01]+$")]] | None = Field(default=None, min_length=1, max_length=256)
    bit_order: Literal["big", "little"] = "big"

    @model_validator(mode="after")
    def valid_operation(self):
        if self.operation == "basis_probabilities" and self.model_fields_set & {"shots", "seed"}:
            raise ValueError("Probability requests do not accept shots or seed")
        Submission(**{**self.model_dump(exclude_unset=True), "operation": self.operation,
                      "input_format": self._input_format})
        return self


class Qasm3Submission(QasmSubmission):
    _input_format: ClassVar[str] = "qasm3"
    operation: Literal["sample", "basis_probabilities"]
    bindings: Bindings = Field(default_factory=dict)


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["RUNNING", "SUCCEEDED", "FAILED"]
    error: str | None = Field(default=None, max_length=2000)
    summary: dict | None = None
    artifact: str | None = Field(default=None, max_length=12 * 1024 * 1024)
    telemetry: dict | None = None


class KeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")
    purpose: str = Field(min_length=10, max_length=2000)

    @field_validator("name", "email", "purpose", mode="before")
    @classmethod
    def trim_fields(cls, value):
        return value.strip() if isinstance(value, str) else value
