"""Fixed remote worker. Circuit and physics inputs are data, never executable code."""
import base64
import collections
import ctypes
import io
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from qsim import gpu_routing


_GPU_ALLOWED_ERRORS = frozenset(gpu_routing.GPU_CIRCUIT_ERRORS.values())
_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_MAX_OUTPUT_BYTES = 12 * 1024 * 1024
_CPU_AS_LIMIT = 3 * 1024**3
_CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR = 75
_CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR = 76


_PHYSICS_FORMATS = {'lindblad': 'lindblad_model', 'scqubits': 'scqubits_model', 'josim': 'josim_netlist'}
_PHYSICS_ERRORS = {
    'physical_validation': 'check the versioned model schema, units and parameters',
    'invalid_model': 'check the versioned model schema, units and parameters',
    'resource_limit': 'request exceeds the current certified execution or result envelope',
    'execution_policy_mismatch': 'worker policy or runtime does not match certified execution',
    'nonunique_stationary_state': 'stationary state is nonunique or numerically ambiguous',
    'invalid_result': 'simulation did not produce a complete valid numeric result',
    'native_nonconvergence': 'native solver did not converge to a valid result',
    'native_failure': 'native execution did not produce a valid result',
    'execution_failed': 'physics execution failed; check the supported model and service limits',
}


def _is_physics(request):
    return ((type(request.get('engine')) is str and request['engine'] in _PHYSICS_FORMATS)
            or request.get('input_format') in _PHYSICS_FORMATS.values())


def _physics_failure(error):
    category = (str(error).partition(':')[0] if isinstance(error, (ValueError, RuntimeError))
                else 'resource_limit' if isinstance(error, MemoryError) else 'execution_failed')
    if category not in _PHYSICS_ERRORS:
        category = 'execution_failed'
    payload = {'status': 'FAILED', 'error': category+': '+_PHYSICS_ERRORS[category]}
    work = getattr(error, 'work', None)
    counters = {'set_state_calls', 'integrate_calls', 'mcstep_calls', 'completed_segments',
        'output_points', 'rhs_evaluations_upper_bound', 'trajectories_requested',
        'trajectories_completed', 'collapse_events', 'eigensolver_calls', 'svd_calls',
        'stationary_solver_calls', 'eigensystem_calls', 'operator_transforms',
        'raw_basis_dimension', 'requested_levels'}
    if (type(work) is dict and work and set(work) <= counters
            and all(type(v) is str and v.isascii() and v.isdecimal() for v in work.values())
            and len(json.dumps({'work': work}).encode()) <= 65536):
        payload['summary'] = {'work': dict(work)}
    return payload


def _runtime_policy():
    """Check installed source identity; immutable image assignment is proven by SkyPilot/CD."""
    try:
        policy = json.loads(Path('/opt/josim/share/physics-policy.json').read_text())
        root = Path(__file__).resolve().parent
        if set(policy['source_sha256']) != {p.name for p in root.glob('*.py')}:
            raise ValueError()
        for name,digest in policy['source_sha256'].items():
            if hashlib.sha256((root/name).read_bytes()).hexdigest() != digest:
                raise ValueError()
        return policy
    except (OSError,ValueError,TypeError,KeyError):
        raise ValueError('execution_policy_mismatch: installed runtime provenance unavailable') from None


def _prepare_physics(request, context):
    runtime = _runtime_policy()
    engine = request.get('engine')
    if engine == 'lindblad':
        from qsim.lindblad_models import LindbladRequest as Model
    elif engine == 'scqubits':
        from qsim.scqubits_models import ScqubitsRequest as Model
    elif engine == 'josim':
        from qsim.josim_models import JoSIMRequest as Model
    else:
        raise ValueError('invalid_model: unsupported physics engine')
    normalized = Model.model_validate(request)
    plan = normalized.admission_plan()
    from qsim.physics_results import validate_execution_context
    validate_execution_context(context,plan,expected_profile=runtime['worker'])
    if runtime['operations'].get(engine,{}).get(normalized.operation) != plan.policy_revision:
        raise ValueError('execution_policy_mismatch: operation policy differs from installed runtime')
    for item in plan.coefficient_plan.get('runtime_files',[]):
        installed = importlib.metadata.distribution(item['distribution']).locate_file(item['path']).resolve()
        if not installed.is_relative_to(Path(sys.prefix).resolve()):
            raise ValueError('execution_policy_mismatch: native provenance path differs')
        with installed.open('rb') as source:
            actual = hashlib.file_digest(source,'sha256').hexdigest()
        if actual != item['sha256']:
            raise ValueError('execution_policy_mismatch: native runtime identity differs')
    return normalized,plan


def simulate_physics(request, output, execution_context=None):
    """Reproduce admission and serialize numeric results inside the fresh child."""
    result = None
    try:
        if os.geteuid() == 0:
            raise ValueError('execution_policy_mismatch: nonroot physics child required')
        normalized,plan = _prepare_physics(request, execution_context)
        engine = normalized.engine
        if engine == 'lindblad':
            from qsim.lindblad_adapter import run_lindblad as execute
        elif engine == 'scqubits':
            from qsim.scqubits_adapter import run_scqubits as execute
        else:
            from qsim.josim_adapter import run_josim as execute
        from qsim.physics_results import ArraySpec, plan_result, serialize_physics_result
        result = execute(normalized, plan, execution_context={'backend': execution_context['worker_profile']['backend']})
        exact = plan.result
        if engine == 'josim':
            # Native adaptive integration may emit fewer rows than the reserved ceiling.
            times, traces = result.arrays['times'], result.arrays['traces']
            if (times.ndim != 1 or traces.ndim != 2 or not 0 < times.size <= exact.arrays[0].shape[0]
                    or traces.shape != (times.size, exact.arrays[1].shape[1])):
                raise ValueError('invalid_result: native transient shape differs from reservation')
            exact = plan_result(tuple(ArraySpec(spec.name, spec.dtype, result.arrays[spec.name].shape, spec.units)
                                      for spec in exact.arrays),
                                metadata_characters=65536, summary_bytes=65536)
            if any(getattr(exact, key) > getattr(plan.result, key) for key in
                   ('numeric_bytes', 'npz_upper_bytes', 'callback_upper_bytes')):
                raise ValueError('resource_limit: native transient result exceeds reservation')
        summary, artifact = serialize_physics_result(result, exact)
        payload = {'status': 'SUCCEEDED', 'summary': summary, 'artifact': artifact}
        if len(json.dumps(payload, allow_nan=False).encode()) > exact.callback_upper_bytes:
            raise ValueError('resource_limit: actual physics callback exceeds reservation')
    except Exception as error:
        if result is not None and getattr(error, 'work', None) is None:
            error.work = getattr(result, 'work', None)
        payload = _physics_failure(error)
    output.write_text(json.dumps(payload, allow_nan=False), encoding='utf-8')


def _read_physics_payload(output):
    try:
        if output.is_symlink() or not output.is_file() or output.stat().st_size > 12*1024**2:
            raise ValueError
        payload = json.loads(output.read_text(encoding='utf-8'))
        if type(payload) is not dict:
            raise ValueError
        if payload.get('status') == 'SUCCEEDED':
            if (set(payload) != {'status', 'summary', 'artifact'} or type(payload['summary']) is not dict
                    or type(payload['artifact']) is not str or not payload['artifact']
                    or len(base64.b64decode(payload['artifact'], validate=True)) > 9*1024**2):
                raise ValueError
        elif payload.get('status') == 'FAILED':
            if (set(payload) not in ({'status', 'error'}, {'status', 'error', 'summary'})
                    or payload['error'] not in {k+': '+v for k, v in _PHYSICS_ERRORS.items()}):
                raise ValueError
            if 'summary' in payload:
                error = ValueError('execution_failed')
                if type(payload['summary']) is not dict or set(payload['summary']) != {'work'}:
                    raise ValueError
                error.work = payload['summary']['work']
                safe = _physics_failure(error)
                if safe.get('summary') != payload['summary']:
                    raise ValueError
        else:
            raise ValueError
        if ('summary' in payload and len(json.dumps(payload['summary'], allow_nan=False).encode()) > 65536):
            raise ValueError
        if len(json.dumps(payload, allow_nan=False).encode()) > 12*1024**2:
            raise ValueError
        return payload
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return _physics_failure(ValueError('invalid_result'))


class _GpuCircuitError(ValueError):
    def __init__(self, key, partial_telemetry=None):
        super().__init__(key)
        self.key = key
        self.partial_telemetry = partial_telemetry


def _gpu_circuit_failure(error_key="cuda_runtime_error", *, context=None, telemetry=None):
    message = gpu_routing.GPU_CIRCUIT_ERRORS.get(
        error_key, gpu_routing.GPU_CIRCUIT_ERRORS["cuda_runtime_error"]
    )
    validated = None
    if telemetry is not None and context is not None:
        try:
            candidate = gpu_routing.validate_gpu_telemetry(telemetry, context, require_complete=False)
            if candidate:
                validated = candidate
        except ValueError:
            validated = None
    return {"status": "FAILED", "error": message, "telemetry": validated}


def _configure_cuda_driver(driver):
    if not isinstance(driver, ctypes.CDLL):
        return
    driver.cuInit.argtypes = [ctypes.c_uint]
    driver.cuInit.restype = ctypes.c_int
    driver.cuDeviceGetCount.argtypes = [ctypes.POINTER(ctypes.c_int)]
    driver.cuDeviceGetCount.restype = ctypes.c_int
    driver.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    driver.cuDeviceGet.restype = ctypes.c_int
    driver.cuDeviceGetName.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
    driver.cuDeviceGetName.restype = ctypes.c_int
    driver.cuDeviceGetAttribute.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int]
    driver.cuDeviceGetAttribute.restype = ctypes.c_int
    driver.cuDevicePrimaryCtxRetain.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
    driver.cuDevicePrimaryCtxRetain.restype = ctypes.c_int
    driver.cuCtxSetCurrent.argtypes = [ctypes.c_void_p]
    driver.cuCtxSetCurrent.restype = ctypes.c_int
    driver.cuMemGetInfo_v2.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
    driver.cuMemGetInfo_v2.restype = ctypes.c_int
    driver.cuCtxSynchronize.argtypes = []
    driver.cuCtxSynchronize.restype = ctypes.c_int
    release = getattr(driver, "cuDevicePrimaryCtxRelease_v2", None) or getattr(
        driver, "cuDevicePrimaryCtxRelease", None
    )
    if release is not None:
        release.argtypes = [ctypes.c_int]
        release.restype = ctypes.c_int


def _release_cuda_primary_ctx(driver, device):
    try:
        release = getattr(driver, "cuDevicePrimaryCtxRelease_v2", None) or getattr(
            driver, "cuDevicePrimaryCtxRelease", None
        )
        if release is not None:
            release(device)
    except Exception:
        pass


def _cuda_preflight(min_free_vram_mib, *, driver_factory=None):
    try:
        driver = ctypes.CDLL("libcuda.so.1") if driver_factory is None else driver_factory()
        _configure_cuda_driver(driver)
    except (OSError, AttributeError):
        raise _GpuCircuitError("cuda_unavailable") from None

    try:
        if driver.cuInit(0) != 0:
            raise _GpuCircuitError("cuda_unavailable")
        count = ctypes.c_int(0)
        if driver.cuDeviceGetCount(ctypes.pointer(count)) != 0:
            raise _GpuCircuitError("cuda_unavailable")
        if count.value != 1:
            raise _GpuCircuitError("cuda_device_invalid")
        device = ctypes.c_int(0)
        if driver.cuDeviceGet(ctypes.pointer(device), 0) != 0:
            raise _GpuCircuitError("cuda_device_invalid")
        name_buf = ctypes.create_string_buffer(256)
        if driver.cuDeviceGetName(name_buf, len(name_buf), device.value) != 0:
            raise _GpuCircuitError("cuda_device_invalid")
        model = name_buf.value.decode("ascii", errors="ignore").strip()
        if not gpu_routing._is_sanitized_accelerator_model(model):
            raise _GpuCircuitError("cuda_device_invalid")
        major = ctypes.c_int(0)
        minor = ctypes.c_int(0)
        if (
            driver.cuDeviceGetAttribute(
                ctypes.pointer(major), _CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR, device.value
            ) != 0
            or driver.cuDeviceGetAttribute(
                ctypes.pointer(minor), _CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR, device.value
            ) != 0
        ):
            raise _GpuCircuitError("cuda_device_invalid")
        if (major.value, minor.value) < (8, 0) or not (0 <= minor.value < 10):
            raise _GpuCircuitError("cuda_device_invalid")
        compute_capability = float(f"{major.value}.{minor.value}")
    except _GpuCircuitError:
        raise
    except (OSError, AttributeError, ValueError, TypeError):
        raise _GpuCircuitError("cuda_unavailable") from None

    ctx = ctypes.c_void_p()
    retained = False
    try:
        if driver.cuDevicePrimaryCtxRetain(ctypes.pointer(ctx), device.value) != 0:
            raise _GpuCircuitError("cuda_unavailable")
        retained = True
        if driver.cuCtxSetCurrent(ctx) != 0:
            raise _GpuCircuitError("cuda_unavailable")
        free_bytes = ctypes.c_size_t(0)
        total_bytes = ctypes.c_size_t(0)
        if driver.cuMemGetInfo_v2(ctypes.pointer(free_bytes), ctypes.pointer(total_bytes)) != 0:
            raise _GpuCircuitError("cuda_unavailable")
        if total_bytes.value <= 0 or free_bytes.value > total_bytes.value:
            raise _GpuCircuitError("cuda_unavailable")
        vram_total_mib = round(total_bytes.value / (1024 * 1024), 3)
        vram_free_before_mib = round(free_bytes.value / (1024 * 1024), 3)
        if free_bytes.value < min_free_vram_mib * 1024 * 1024:
            raise _GpuCircuitError(
                "insufficient_vram",
                partial_telemetry={
                    "accelerator_model": model,
                    "compute_capability": compute_capability,
                    "vram_total_mib": vram_total_mib,
                    "vram_free_before_mib": vram_free_before_mib,
                },
            )
    except Exception as exc:
        if retained:
            _release_cuda_primary_ctx(driver, device.value)
        if isinstance(exc, _GpuCircuitError):
            raise
        raise _GpuCircuitError("cuda_unavailable") from None

    return {
        "driver": driver,
        "device": device.value,
        "ctx": ctx,
        "accelerator_model": model,
        "compute_capability": compute_capability,
        "vram_total_mib": vram_total_mib,
        "vram_free_before_mib": vram_free_before_mib,
    }


def _cuda_postflight_sync(cuda_state):
    driver = cuda_state["driver"]
    try:
        if driver.cuCtxSynchronize() != 0:
            raise _GpuCircuitError("cuda_sync_error")
        free_bytes = ctypes.c_size_t(0)
        total_bytes = ctypes.c_size_t(0)
        if driver.cuMemGetInfo_v2(ctypes.pointer(free_bytes), ctypes.pointer(total_bytes)) != 0:
            raise _GpuCircuitError("cuda_sync_error")
        if total_bytes.value <= 0 or free_bytes.value > total_bytes.value:
            raise _GpuCircuitError("cuda_sync_error")
        vram_free_after_mib = round(free_bytes.value / (1024 * 1024), 3)
        if vram_free_after_mib > cuda_state["vram_total_mib"]:
            vram_free_after_mib = cuda_state["vram_total_mib"]
        return vram_free_after_mib
    except _GpuCircuitError:
        raise
    except (OSError, AttributeError, ValueError, TypeError):
        raise _GpuCircuitError("cuda_sync_error") from None


def _read_gpu_circuit_payload(output, context, *, allow_succeeded=True):
    try:
        output = Path(output)
        if output.is_symlink() or not output.is_file() or output.stat().st_size > _MAX_OUTPUT_BYTES:
            raise ValueError()
        payload = json.loads(output.read_text(encoding="utf-8"))
        if type(payload) is not dict:
            raise ValueError()
        status = payload.get("status")
        if status == "SUCCEEDED":
            if not allow_succeeded:
                raise ValueError()
            if (
                set(payload) != {"status", "summary", "artifact", "telemetry"}
                or type(payload["summary"]) is not dict
                or type(payload["artifact"]) is not str
                or not payload["artifact"]
                or type(payload["telemetry"]) is not dict
            ):
                raise ValueError()
            if len(base64.b64decode(payload["artifact"], validate=True)) > 9 * 1024 * 1024:
                raise ValueError()
            if len(json.dumps(payload["summary"], allow_nan=False).encode("utf-8")) > 2 * 1024 * 1024:
                raise ValueError()
            validated_telemetry = gpu_routing.validate_gpu_telemetry(
                payload["telemetry"], context, require_complete=True
            )
            result = {
                "status": "SUCCEEDED",
                "summary": payload["summary"],
                "artifact": payload["artifact"],
                "telemetry": validated_telemetry,
            }
        elif status == "FAILED":
            if set(payload) not in ({"status", "error"}, {"status", "error", "telemetry"}):
                raise ValueError()
            error_msg = payload.get("error")
            if not isinstance(error_msg, str) or error_msg not in _GPU_ALLOWED_ERRORS:
                raise ValueError()
            raw_tel = payload.get("telemetry")
            if raw_tel is None:
                validated_telemetry = None
            else:
                validated_telemetry = gpu_routing.validate_gpu_telemetry(
                    raw_tel, context, require_complete=False
                )
            result = {"status": "FAILED", "error": error_msg, "telemetry": validated_telemetry}
        else:
            raise ValueError()
        if len(json.dumps(result, allow_nan=False).encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise ValueError()
        return result
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return _gpu_circuit_failure("output_invalid")


def simulate_qsim_gpu(request, output, execution_context, *, cuda_driver_factory=None, simulator_factory=None):
    """Execute a verified kind='qsim-gpu' circuit exclusively on native qsim_cuda with zero CPU fallback."""
    output = Path(output)
    started = time.monotonic()
    valid_ctx = None
    cuda_state = None
    partial_telemetry = {}
    try:
        try:
            valid_ctx = gpu_routing.validate_gpu_execution_context(execution_context, request)
        except ValueError:
            raise _GpuCircuitError("policy_mismatch") from None

        wp = valid_ctx["worker_profile"]
        iso = wp["isolation"]
        exe = wp["execution"]
        adm = valid_ctx["admission_summary"]
        partial_telemetry["tier_id"] = valid_ctx["tier_id"]

        if os.geteuid() != iso["uid"]:
            raise _GpuCircuitError("policy_mismatch")
        try:
            _runtime_policy()
        except ValueError:
            raise _GpuCircuitError("policy_mismatch") from None

        operation = adm["operation"]
        if operation not in ("basis_probabilities", "sample") or operation not in exe["max_fused_gate_size"]:
            raise _GpuCircuitError("unsupported_feature")

        cuda_state = _cuda_preflight(exe["min_free_vram_mib"], driver_factory=cuda_driver_factory)
        partial_telemetry.update({
            "accelerator_model": cuda_state["accelerator_model"],
            "compute_capability": cuda_state["compute_capability"],
            "vram_total_mib": cuda_state["vram_total_mib"],
            "vram_free_before_mib": cuda_state["vram_free_before_mib"],
        })

        import cirq
        import numpy as np
        import qsimcirq
        from qsim.qasm_adapter import final_memory, prepare

        seed = None
        native_seed = None
        if operation == "sample":
            seed = request.get("seed", 42)
            if type(seed) is not int or not (0 <= seed <= 2**63 - 1):
                raise _GpuCircuitError("invalid_circuit")
            native_seed = (
                seed
                if seed < 2**32
                else np.random.RandomState([seed & 0xFFFFFFFF, seed >> 32])
            )

        qsim_options = qsimcirq.QSimOptions(
            cpu_threads=iso["native_threads"],
            use_gpu=True,
            gpu_mode=exe["gpu_mode"],
            max_fused_gate_size=exe["max_fused_gate_size"][operation],
        )
        try:
            if simulator_factory is not None:
                simulator = simulator_factory(qsimcirq, qsim_options)
            elif operation == "sample":
                simulator = qsimcirq.QSimSimulator(seed=native_seed, qsim_options=qsim_options)
            else:
                simulator = qsimcirq.QSimSimulator(qsim_options=qsim_options)
        except (ImportError, ValueError, RuntimeError, AttributeError):
            raise _GpuCircuitError("native_module_mismatch") from None

        native = getattr(simulator, "_sim_module", None)
        if native is None or getattr(native, "__name__", None) != wp["native_module"]:
            raise _GpuCircuitError("native_module_mismatch")
        native_file = getattr(native, "__file__", None)
        if not isinstance(native_file, str) or not native_file:
            raise _GpuCircuitError("native_module_mismatch")
        resolved_native = Path(native_file).resolve()
        if not resolved_native.is_relative_to(Path(sys.prefix).resolve()) or not resolved_native.is_file():
            raise _GpuCircuitError("native_module_mismatch")
        with resolved_native.open("rb") as native_stream:
            actual_sha = hashlib.file_digest(native_stream, "sha256").hexdigest()
        if actual_sha != wp["native_sha256"]:
            raise _GpuCircuitError("native_module_mismatch")
        partial_telemetry["native_module"] = native.__name__
        partial_telemetry["native_sha256"] = actual_sha

        try:
            if exe["max_qubits"] == 26 and exe["max_circuit_chars"] == 65536:
                circuit, metadata = prepare(request)
            else:
                circuit, metadata = prepare(
                    request,
                    max_qubits=exe["max_qubits"],
                    max_circuit_chars=exe["max_circuit_chars"],
                )
        except ValueError as err:
            prefix = str(err).partition(":")[0]
            if prefix in ("invalid_circuit", "invalid_binding", "unsupported_feature", "resource_limit"):
                raise _GpuCircuitError(prefix) from None
            raise _GpuCircuitError("invalid_circuit") from None

        qubits = metadata["qubits"]
        if (
            not (exe["min_qubits"] <= len(qubits) <= exe["max_qubits"])
            or len(qubits) != adm["declared_qubits"]
            or metadata.get("input_format") != adm["input_format"]
        ):
            raise _GpuCircuitError("circuit_mismatch")
        if valid_ctx["tier_id"] == "qsim-gpu-26q-v1" and metadata.get("custom_gates"):
            raise _GpuCircuitError("circuit_mismatch")

        if operation == "basis_probabilities":
            bitstrings = request.get("bitstrings")
            if (
                not isinstance(bitstrings, list)
                or not 1 <= len(bitstrings) <= 256
                or any(not isinstance(bits, str) or len(bits) != len(qubits) or set(bits) - {"0", "1"} for bits in bitstrings)
            ):
                raise _GpuCircuitError("invalid_circuit")
            order = request.get("bit_order", "big")
            if order not in ("big", "little"):
                raise _GpuCircuitError("invalid_circuit")

            circuit += cirq.Circuit(cirq.I(q) for q in qubits)
            indices = [int(bits if order == "big" else bits[::-1], 2) for bits in bitstrings]
            compiled = time.monotonic()

            try:
                amplitudes = simulator.compute_amplitudes(circuit, indices, qubit_order=qubits)
            except MemoryError:
                raise _GpuCircuitError("resource_limit") from None
            except Exception:
                raise _GpuCircuitError("cuda_runtime_error") from None

            vram_free_after_mib = _cuda_postflight_sync(cuda_state)
            executed = time.monotonic()

            probabilities = np.asarray(np.abs(np.asarray(amplitudes, dtype=np.complex128)) ** 2, dtype=np.float64)
            if (
                probabilities.shape != (len(bitstrings),)
                or probabilities.dtype != np.dtype("float64")
                or not np.all(np.isfinite(probabilities))
                or np.any(probabilities < 0.0)
                or np.any(probabilities > 1.001)
            ):
                raise _GpuCircuitError("cuda_runtime_error")

            buffer = io.BytesIO()
            np.savez_compressed(
                buffer,
                bitstrings=np.asarray(bitstrings, dtype=f"U{len(qubits)}"),
                probabilities=probabilities,
            )
            raw_npz = buffer.getvalue()
            if len(raw_npz) > 9 * 1024 * 1024:
                raise _GpuCircuitError("resource_limit")

            compile_seconds = round(max(0.0, compiled - started), 6)
            execution_seconds = round(max(0.0, executed - compiled), 6)
            elapsed_seconds = round(max(0.0, time.monotonic() - started), 6)
            summary = {
                "engine": "qsim " + metadata["engine_version"],
                "importer": "cirq " + metadata["importer_version"],
                "input_format": request["input_format"],
                "operation": "basis_probabilities",
                "qubits": len(qubits),
                "bitstrings": bitstrings,
                "bit_order": order,
                "probabilities": probabilities.tolist(),
                "precision": "single",
                "compile_seconds": compile_seconds,
                "execution_seconds": execution_seconds,
                "elapsed_seconds": elapsed_seconds,
            }
        else:
            shots = request.get("shots")
            if type(shots) is not int or exe["max_shots"] is None or not (1 <= shots <= exe["max_shots"]):
                raise _GpuCircuitError("resource_limit")
            classical_bits = metadata.get("classical_bits")
            if type(classical_bits) is not int or classical_bits < 1 or classical_bits * shots > 1_000_000:
                raise _GpuCircuitError("resource_limit")

            compiled = time.monotonic()
            try:
                native_result = simulator.run(circuit, repetitions=shots)
            except MemoryError:
                raise _GpuCircuitError("resource_limit") from None
            except Exception:
                raise _GpuCircuitError("cuda_runtime_error") from None

            vram_free_after_mib = _cuda_postflight_sync(cuda_state)
            executed = time.monotonic()

            try:
                memory = final_memory(native_result, metadata, shots)
            except ValueError:
                raise _GpuCircuitError("cuda_runtime_error") from None
            if (
                memory.dtype != np.uint8
                or memory.shape != (shots, classical_bits)
                or not np.all((memory == 0) | (memory == 1))
            ):
                raise _GpuCircuitError("cuda_runtime_error")

            counts = collections.Counter("".join(map(str, row)) for row in memory)
            buffer = io.BytesIO()
            np.savez_compressed(buffer, classical_memory=memory)
            raw_npz = buffer.getvalue()
            if len(raw_npz) > 9 * 1024 * 1024:
                raise _GpuCircuitError("resource_limit")

            compile_seconds = round(max(0.0, compiled - started), 6)
            execution_seconds = round(max(0.0, executed - compiled), 6)
            elapsed_seconds = round(max(0.0, time.monotonic() - started), 6)
            summary = {
                "result_schema": "qasm-samples/1",
                "engine": "qsim " + metadata["engine_version"],
                "importer": "cirq " + metadata["importer_version"],
                "input_format": request["input_format"],
                "operation": "sample",
                "shots": shots,
                "seed": seed,
                "qubits": len(qubits),
                "registers": metadata["registers"],
                **qasm_sample_preview(memory, counts),
                "compile_seconds": compile_seconds,
                "execution_seconds": execution_seconds,
                "elapsed_seconds": elapsed_seconds,
            }
        if len(json.dumps(summary, allow_nan=False).encode("utf-8")) > 2 * 1024 * 1024:
            raise _GpuCircuitError("resource_limit")

        rss_peak_kib = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        raw_telemetry = {
            "tier_id": valid_ctx["tier_id"],
            "native_module": native.__name__,
            "native_sha256": actual_sha,
            "accelerator_model": cuda_state["accelerator_model"],
            "compute_capability": cuda_state["compute_capability"],
            "vram_total_mib": cuda_state["vram_total_mib"],
            "vram_free_before_mib": cuda_state["vram_free_before_mib"],
            "vram_free_after_mib": vram_free_after_mib,
            "rss_peak_kib": rss_peak_kib,
            "compile_seconds": compile_seconds,
            "execution_seconds": execution_seconds,
            "elapsed_seconds": elapsed_seconds,
        }
        try:
            validated_telemetry = gpu_routing.validate_gpu_telemetry(
                raw_telemetry, valid_ctx, require_complete=True
            )
        except ValueError:
            raise _GpuCircuitError("output_invalid") from None

        payload = {
            "status": "SUCCEEDED",
            "summary": summary,
            "artifact": base64.b64encode(raw_npz).decode("ascii"),
            "telemetry": validated_telemetry,
        }
        encoded = json.dumps(payload, allow_nan=False)
        if len(encoded.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise _GpuCircuitError("resource_limit")
        output.write_text(encoded, encoding="utf-8")
    except Exception as exc:
        if isinstance(exc, _GpuCircuitError):
            error_key = exc.key
            if exc.partial_telemetry:
                partial_telemetry.update(exc.partial_telemetry)
        elif isinstance(exc, MemoryError):
            error_key = "resource_limit"
        else:
            error_key = "cuda_runtime_error"
        payload = _gpu_circuit_failure(error_key, context=valid_ctx, telemetry=partial_telemetry or None)
        output.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        raise SystemExit(1) from None
    finally:
        if cuda_state is not None:
            _release_cuda_primary_ctx(cuda_state["driver"], cuda_state["device"])


def simulate(source: Path, output: Path):
    # Step 1: Unconditionally bound file writes and disable core dumps first.
    resource.setrlimit(resource.RLIMIT_FSIZE, (_MAX_OUTPUT_BYTES, _MAX_OUTPUT_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Step 2: Verify source is a non-symlink regular file <= 16 MiB.
    source = Path(source)
    output = Path(output)
    if source.is_symlink() or not source.is_file() or source.stat().st_size > _MAX_SOURCE_BYTES:
        resource.setrlimit(resource.RLIMIT_AS, (_CPU_AS_LIMIT, _CPU_AS_LIMIT))
        raise ValueError("invalid_circuit: invalid simulation input file")
    # Step 3: Parse JSON from source.
    try:
        raw_payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        resource.setrlimit(resource.RLIMIT_AS, (_CPU_AS_LIMIT, _CPU_AS_LIMIT))
        raise
    # Step 4: Omit RLIMIT_AS ONLY for a strictly validated CUDA GPU circuit execution context.
    request = raw_payload
    context = None
    validated_gpu_context = None
    if type(raw_payload) is dict and set(raw_payload) == {'request', 'execution_context'}:
        request, context = raw_payload['request'], raw_payload['execution_context']
        if gpu_routing.is_gpu_circuit_context(context):
            try:
                candidate = gpu_routing.validate_gpu_execution_context(context, request)
                wp = candidate['worker_profile']
                if wp['backend'] == 'cuda' and wp['isolation']['address_space_bytes'] is None:
                    validated_gpu_context = candidate
            except ValueError:
                validated_gpu_context = None
    if validated_gpu_context is not None:
        return simulate_qsim_gpu(request, output, validated_gpu_context)
    # Step 5: Enforce 3 GiB RLIMIT_AS for all CPU, physics, and unvalidated children.
    resource.setrlimit(resource.RLIMIT_AS, (_CPU_AS_LIMIT, _CPU_AS_LIMIT))
    if gpu_routing.is_gpu_circuit_context(context):
        payload = _gpu_circuit_failure("policy_mismatch")
        output.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        raise SystemExit(1)
    if isinstance(request, dict) and _is_physics(request):
        return simulate_physics(request, output, context)
    if request.get("engine") == "aer":
        return simulate_aer(request, output)
    if request.get("engine", "clifft") == "qsim":
        if request.get('operation') == 'sample' or request.get('input_format') == 'qasm3':
            return simulate_qasm_sample(request, output)
        return simulate_qsim(request, output)
    import clifft
    import numpy as np
    started = time.monotonic()
    program = clifft.compile(request["circuit"], input_format=request["input_format"])
    if program.peak_active_width > 22:
        raise ValueError("Active width exceeds the CPU service limit of 22")
    if program.num_qubits > 4096:
        raise ValueError("Circuit exceeds the service limit of 4096 qubits")
    if request.get('operation','sample') == 'basis_probabilities':
        bitstrings=request['bitstrings']
        if not 1<=len(bitstrings)<=256 or any(len(value)!=program.num_qubits for value in bitstrings):
            raise ValueError('Provide 1–256 bitstrings, each matching the circuit qubit count')
        bit_order=request.get('bit_order','big')
        probabilities=clifft.basis_probabilities(program,bitstrings,bit_order=bit_order)
        buffer=io.BytesIO()
        np.savez_compressed(buffer,bitstrings=np.asarray(bitstrings),probabilities=probabilities)
        summary={'engine':f'clifft {clifft.__version__}','operation':'basis_probabilities',
                 'qubits':program.num_qubits,'bitstrings':bitstrings,'bit_order':bit_order,
                 'probabilities':probabilities.tolist(),'peak_active_width':program.peak_active_width,
                 'elapsed_seconds':round(time.monotonic()-started,6)}
        output.write_text(json.dumps({'status':'SUCCEEDED','summary':summary,'artifact':base64.b64encode(buffer.getvalue()).decode()}))
        return
    cells = request["shots"] * (program.num_measurements + program.num_detectors + program.num_observables + program.num_exp_vals)
    if cells > 1_000_000:
        raise ValueError("Output exceeds 1,000,000 cells; reduce shots or circuit measurements")
    if program.has_postselection:
        raise ValueError("Post-selection is not supported by this fixed-shot service")
    result = clifft.sample(program, shots=request["shots"], seed=request["seed"], threads=1)
    arrays = {name: getattr(result, name) for name in ("measurements", "detectors", "observables", "exp_vals")}
    buffer = io.BytesIO()
    np.savez_compressed(buffer, **arrays)
    counts = collections.Counter("".join(map(str, row)) for row in result.measurements)
    summary = {
        "engine": f"clifft {clifft.__version__}", "operation": "sample", "shots": request["shots"], "seed": request["seed"],
        "qubits": program.num_qubits, "measurements": program.num_measurements,
        "detectors": program.num_detectors, "observables": program.num_observables,
        "peak_active_width": program.peak_active_width,
        "elapsed_seconds": round(time.monotonic() - started, 6),
        "counts": dict(counts.most_common(256)), "counts_truncated": len(counts) > 256,
        "preview": result.measurements[:20].tolist(),
    }
    output.write_text(json.dumps({"status": "SUCCEEDED", "summary": summary, "artifact": base64.b64encode(buffer.getvalue()).decode()}))


def simulate_qsim(request, output, *, simulator_factory=None):
    """Translate data-only QASM to Cirq and run Google's CPU state-vector engine."""
    import re
    import importlib.metadata
    started = time.monotonic()
    if request['input_format'] != 'qasm2' or request['operation'] != 'basis_probabilities':
        raise ValueError('qsim supports OpenQASM 2 basis probabilities')
    text = re.sub(r'//[^\n]*', '', request['circuit'])
    if not re.match(r'^\s*OPENQASM\s+2\.0\s*;', text):
        raise ValueError('Expected OpenQASM 2.0')
    if re.search(r'\b(creg|measure|reset|if|gate|opaque)\b', text):
        raise ValueError('Only unitary QASM without classical registers or custom gates is supported')
    declared = re.findall(r'\bqreg\s+[a-zA-Z_]\w*\s*\[\s*(\d+)\s*\]\s*;', text)
    if not declared or not 1 <= sum(map(int, declared)) <= 26:
        raise ValueError('qsim supports 1–26 declared qubits on this CPU profile')
    import cirq
    import qsimcirq
    import numpy as np
    from cirq.contrib.qasm_import._parser import QasmParser
    parsed = QasmParser().parse(text)
    # Explicit numeric register order includes idle qubits and avoids lexicographic q_10 ordering.
    qubits = [cirq.NamedQubit(f'{name}_{index}') for name, size in parsed.qregs.items() for index in range(size)]
    if not 1 <= len(qubits) <= 26 or parsed.cregs:
        raise ValueError('Invalid register declarations')
    circuit = parsed.circuit
    if not all(cirq.has_unitary(op) for op in circuit.all_operations()):
        raise ValueError('Only unitary operations are supported')
    circuit += cirq.Circuit(cirq.I(q) for q in qubits)
    bitstrings = request['bitstrings']
    if not 1 <= len(bitstrings) <= 256 or any(len(bits) != len(qubits) or set(bits)-{'0','1'} for bits in bitstrings):
        raise ValueError('Bitstrings must match the declared qubit count')
    order = request.get('bit_order', 'big')
    indices = [int(bits if order == 'big' else bits[::-1], 2) for bits in bitstrings]
    simulator = (
        qsimcirq.QSimSimulator(qsim_options=qsimcirq.QSimOptions(cpu_threads=2))
        if simulator_factory is None
        else simulator_factory(qsimcirq)
    )
    amplitudes = simulator.compute_amplitudes(circuit, indices, qubit_order=qubits)
    probabilities = np.abs(np.asarray(amplitudes, dtype=np.complex128)) ** 2
    buffer = io.BytesIO()
    np.savez_compressed(buffer, bitstrings=np.asarray(bitstrings), probabilities=probabilities)
    summary = {'engine': 'qsim ' + importlib.metadata.version('qsimcirq'),
               'operation':'basis_probabilities', 'qubits':len(qubits), 'bitstrings':bitstrings,
               'bit_order':order, 'probabilities':probabilities.tolist(), 'precision':'single',
               'elapsed_seconds':round(time.monotonic()-started,6)}
    output.write_text(json.dumps({'status':'SUCCEEDED','summary':summary,
                                 'artifact':base64.b64encode(buffer.getvalue()).decode()}))


def qasm_sample_preview(memory, counts):
    """Keep complete rows/keys within separate JSON budgets; artifacts stay complete."""
    budget = 512 * 1024
    selected = {}
    used = 2
    for key, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:256]:
        cost = len(json.dumps(key).encode()) + len(str(count)) + 4
        if used + cost > budget:
            break
        selected[key] = count
        used += cost
    preview = []
    used = 2
    for row in memory[:20]:
        value = row.tolist()
        cost = len(json.dumps(value).encode()) + 2
        if used + cost > budget:
            break
        preview.append(value)
        used += cost
    return dict(counts=selected, counts_truncated=len(selected) < len(counts),
                preview=preview, preview_truncated=len(preview) < len(memory))


def simulate_qasm_sample(request, output):
    """Run the verified QASM subset and produce a complete result artifact."""
    from qsim.qasm_adapter import SUPPORTED_COMBINATIONS, final_memory, prepare
    started = time.monotonic()
    try:
        import numpy as np
        import qsimcirq
        if request.get('operation') not in SUPPORTED_COMBINATIONS.get(
                request.get('engine'), {}).get(request.get('input_format'), ()):
            raise ValueError('unsupported_feature: engine or input format')
        circuit, metadata = prepare(request)
        compiled = time.monotonic()
        seed = request.get('seed', 42)
        # Preserve native small-seed sequences and retain both words of wider API seeds.
        native_seed = seed if seed < 2**32 else np.random.RandomState([seed & 0xffffffff, seed >> 32])
        simulator = qsimcirq.QSimSimulator(seed=native_seed,
            qsim_options=qsimcirq.QSimOptions(cpu_threads=2))
        if request['operation'] == 'basis_probabilities':
            import cirq
            qubits = metadata['qubits']
            bitstrings = request['bitstrings']
            if not 1 <= len(bitstrings) <= 256 or any(len(bits) != len(qubits) or set(bits)-{'0','1'} for bits in bitstrings):
                raise ValueError('invalid_circuit: bitstrings must match declared qubits')
            order = request.get('bit_order', 'big')
            if order not in ('big', 'little'):
                raise ValueError('invalid_circuit: bit order')
            circuit += cirq.Circuit(cirq.I(q) for q in qubits)
            indices = [int(bits if order == 'big' else bits[::-1], 2) for bits in bitstrings]
            amplitudes = simulator.compute_amplitudes(circuit, indices, qubit_order=qubits)
            probabilities = np.abs(np.asarray(amplitudes, dtype=np.complex128)) ** 2
            if probabilities.shape != (len(bitstrings),) or not np.all(np.isfinite(probabilities)):
                raise ValueError('execution_failed: incomplete probability result')
            buffer = io.BytesIO()
            np.savez_compressed(buffer, bitstrings=np.asarray(bitstrings), probabilities=probabilities)
            summary = {'engine': 'qsim ' + metadata['engine_version'],
                'importer': 'cirq ' + metadata['importer_version'], 'input_format': request['input_format'],
                'operation': 'basis_probabilities', 'qubits': len(qubits), 'bitstrings': bitstrings,
                'bit_order': order, 'probabilities': probabilities.tolist(), 'precision': 'single',
                'compile_seconds': round(compiled-started, 6),
                'execution_seconds': round(time.monotonic()-compiled, 6),
                'elapsed_seconds': round(time.monotonic()-started, 6)}
        else:
            result = simulator.run(circuit, repetitions=request['shots'])
            executed = time.monotonic()
            memory = final_memory(result, metadata, request['shots'])
            if memory.dtype != np.uint8 or memory.shape != (request['shots'], metadata['classical_bits']):
                raise ValueError('execution_failed: classical memory shape')
            counts = collections.Counter(''.join(map(str, row)) for row in memory)
            buffer = io.BytesIO()
            np.savez_compressed(buffer, classical_memory=memory)
            summary = {'result_schema': 'qasm-samples/1',
                'engine': 'qsim ' + metadata['engine_version'],
                'importer': 'cirq ' + metadata['importer_version'],
                'input_format': request['input_format'], 'operation': 'sample',
                'shots': request['shots'], 'seed': request['seed'], 'qubits': len(metadata['qubits']),
                'registers': metadata['registers'],
                **qasm_sample_preview(memory, counts),
                'compile_seconds': round(compiled - started, 6),
                'execution_seconds': round(executed - compiled, 6),
                'elapsed_seconds': round(time.monotonic() - started, 6)}
        if len(json.dumps(summary).encode()) > 2 * 1024 * 1024:
            raise ValueError('resource_limit: result metadata exceeds callback limit')
        payload = {'status': 'SUCCEEDED', 'summary': summary,
                   'artifact': base64.b64encode(buffer.getvalue()).decode()}
    except Exception as error:
        category = str(error).partition(':')[0] if isinstance(error, ValueError) else 'execution_failed'
        messages = {
            'invalid_circuit': 'check the documented QASM subset',
            'unsupported_feature': 'use supported QASM operations',
            'invalid_binding': 'parameters must be resolved finite numbers',
            'resource_limit': 'reduce circuit or sample output size',
            'execution_failed': 'simulation did not produce a complete result',
        }
        if category not in messages:
            category = 'execution_failed'
        detail = {
            'unsupported_feature: custom gate declarations': 'expand custom gates with your circuit library before submission',
            'unsupported_feature: conditions or exponent expressions': 'remove classical conditions; evaluate exponent expressions in the client',
            'unsupported_feature: engine or input format': 'select engine qsim and a documented QASM format and operation',
            'invalid_circuit: sampling requires measurement': 'add a measurement into a declared classical register',
        }.get(str(error), messages[category])
        payload = {'status': 'FAILED', 'error': category + ': ' + detail}
    output.write_text(json.dumps(payload))


def simulate_aer(request, output):
    """Fixed Aer dispatch through the same complete-result contract."""
    started = time.monotonic()
    try:
        import numpy as np
        from qsim.aer_adapter import sample
        memory, metadata = sample(request, cpu_threads=1)
        if memory.dtype != np.uint8 or memory.shape != (request['shots'], metadata['classical_bits']):
            raise ValueError('execution_failed: classical memory shape')
        counts = collections.Counter(''.join(map(str, row)) for row in memory)
        buffer = io.BytesIO()
        np.savez_compressed(buffer, classical_memory=memory)
        summary = {
            'result_schema': 'qasm-samples/1', 'engine': 'aer ' + metadata['engine_version'],
            'importer': 'qiskit ' + metadata['importer_version'],
            'qasm3_importer': metadata['qasm3_importer_version'],
            'input_format': request['input_format'], 'operation': 'sample',
            'shots': request['shots'], 'seed': request['seed'], 'qubits': metadata['quantum_bits'],
            'registers': metadata['registers'], **qasm_sample_preview(memory, counts),
            **{key: metadata[key] for key in ('method', 'device', 'precision', 'cpu_threads',
                                             'compile_seconds', 'execution_seconds')},
            'elapsed_seconds': round(time.monotonic()-started, 6),
        }
        if len(json.dumps(summary).encode()) > 2 * 1024 * 1024:
            raise ValueError('resource_limit: callback summary')
        payload = {'status': 'SUCCEEDED', 'summary': summary,
                   'artifact': base64.b64encode(buffer.getvalue()).decode()}
    except Exception as error:
        category = str(error).partition(':')[0] if isinstance(error, ValueError) else 'execution_failed'
        messages = {'invalid_circuit': 'check the documented Aer QASM subset',
                    'unsupported_feature': 'select a documented Aer sampling construct',
                    'resource_limit': 'reduce circuit or sample output size',
                    'execution_failed': 'simulation did not produce a complete result'}
        if category not in messages:
            category = 'execution_failed'
        payload = {'status': 'FAILED', 'error': category + ': ' + messages[category]}
    output.write_text(json.dumps(payload))


def remote(*, simulator_module="qsim.worker", simulator_args=("simulate",), device_env=()):
    url = os.environ["QSIM_JOB_URL"]
    token = os.environ.pop("QSIM_JOB_TOKEN")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "X-WQSIM-Execution-Context": "2"}

    def call(payload=None):
        encoded = None if payload is None else json.dumps(payload).encode()
        for attempt in range(5):
            try:
                req = urllib.request.Request(url, data=encoded, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code < 500:
                    raise
            except (OSError, TimeoutError):
                pass
            time.sleep(min(2**attempt, 10))
        raise RuntimeError("Result service unreachable")

    received = call()
    context = None
    if type(received) is dict and set(received) == {'request','execution_context'}:
        request,context = received['request'],received['execution_context']
    else:
        request = received
    physics = isinstance(request, dict) and _is_physics(request)
    env_context_raw = os.environ.get('QSIM_EXECUTION_CONTEXT')
    has_any_context = env_context_raw is not None or context is not None
    gpu_circuit = False
    if physics:
        try:
            if env_context_raw is None or context is None:
                raise ValueError('execution_policy_mismatch')
            launched = json.loads(env_context_raw)
            if json.dumps(launched,sort_keys=True,allow_nan=False) != json.dumps(context,sort_keys=True,allow_nan=False):
                raise ValueError('execution_policy_mismatch')
            _prepare_physics(request,context)
        except (ValueError,TypeError,KeyError,OSError):
            call(_physics_failure(ValueError('execution_policy_mismatch')))
            return 1
    elif has_any_context:
        try:
            if env_context_raw is None or context is None:
                raise ValueError('policy_mismatch')
            launched = json.loads(env_context_raw)
            if json.dumps(launched,sort_keys=True,allow_nan=False) != json.dumps(context,sort_keys=True,allow_nan=False):
                raise ValueError('policy_mismatch')
            if not gpu_routing.is_gpu_circuit_context(context):
                raise ValueError('policy_mismatch')
            context = gpu_routing.validate_gpu_execution_context(context, request)
            if os.geteuid() != context['worker_profile']['isolation']['uid']:
                raise ValueError('policy_mismatch')
            _runtime_policy()
            gpu_circuit = True
        except (ValueError,TypeError,KeyError,OSError):
            call(_gpu_circuit_failure('policy_mismatch'))
            return 1
    call({"status": "RUNNING"})
    with tempfile.TemporaryDirectory() as directory:
        source, output = Path(directory) / "input.json", Path(directory) / "output.json"
        if physics or gpu_circuit:
            source.write_text(json.dumps({'request': request, 'execution_context': context}, allow_nan=False))
        else:
            source.write_text(json.dumps(request))
        # Do not give the native simulator job credentials or controller environment.
        env = {"PATH": os.environ["PATH"], "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        env.update({key: os.environ[key] for key in device_env if key in os.environ})
        if physics:
            env = {'PATH': '/usr/bin:/bin', 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}
        elif gpu_circuit:
            env = {'PATH': '/usr/bin:/bin', 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}
            for key in ('CUDA_VISIBLE_DEVICES', 'LD_LIBRARY_PATH'):
                if key in os.environ:
                    env[key] = os.environ[key]
        streams = ({'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
                   if (physics or gpu_circuit) else {'capture_output': True})
        try:
            process = subprocess.run([sys.executable, "-m", simulator_module, *simulator_args,
                                      str(source), str(output)],
                                     cwd=Path(__file__).resolve().parent.parent,
                                     env=env, **streams)
        except OSError:
            if not (physics or gpu_circuit):
                raise
            process = None
        if physics:
            payload = (_physics_failure(RuntimeError()) if process is None or process.returncode
                       else _read_physics_payload(output))
        elif gpu_circuit:
            if process is None:
                payload = _gpu_circuit_failure('cuda_runtime_error')
            elif process.returncode == 0:
                payload = _read_gpu_circuit_payload(output, context, allow_succeeded=True)
            elif output.is_symlink():
                payload = _gpu_circuit_failure('output_invalid')
            elif output.exists():
                payload = _read_gpu_circuit_payload(output, context, allow_succeeded=False)
            else:
                payload = _gpu_circuit_failure('cuda_runtime_error')
        elif process.returncode:
            message = "Circuit simulation failed; check the circuit and service limits"
            if request['input_format'] in ('qasm2', 'qasm3') and request.get('operation') == 'sample':
                version = '2' if request['input_format'] == 'qasm2' else '3'
                message = f"execution_failed: OpenQASM {version} sampling failed; check the supported sampling circuit syntax and service limits, including sample output size."
                if request['input_format'] == 'qasm3':
                    message += " Check declared input bindings."
            elif request['input_format'] == 'qasm2':
                message = "OpenQASM 2 simulation failed; use unitary qelib1.inc circuits without classical registers, measurement, reset or conditions, and bitstrings matching the qubit count. Check service limits."
            elif request['input_format'] == 'qasm3':
                message = "execution_failed: OpenQASM 3 probability simulation failed; check the supported unitary circuit syntax, input bindings, bitstrings matching the declared qubit count, and service limits."
            payload = {"status": "FAILED", "error": message}
        else:
            payload = json.loads(output.read_text())
        call(payload)
    return 0 if payload["status"] == "SUCCEEDED" else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "simulate":
        simulate(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        raise SystemExit(remote())
