import os
from pathlib import Path
import re
import time

DATA = Path(os.environ.get("QSIM_DATA", "var"))
TOKEN_FILE = Path(os.environ.get("QSIM_TOKEN_FILE", str(DATA / "users.json")))
CALLBACK_URL = os.environ.get("QSIM_CALLBACK_URL", "http://127.0.0.1:8080")
SKY_CONFIG = os.environ.get("QSIM_SKY_CONFIG", "deploy/sky-config.yaml")
WORKER_IMAGE = os.environ.get("QSIM_WORKER_IMAGE", "worker:local")
CUDA_WORKER_IMAGE = os.environ.get("QSIM_CUDA_WORKER_IMAGE", "")
CUDA_NATIVE_SHA256 = os.environ.get("QSIM_CUDA_NATIVE_SHA256", "")
MAX_BODY = 16 * 1024 * 1024
TERMINAL = ("SUCCEEDED", "FAILED", "CANCELLED")


# Placement certification is separate from public numerical admission.
_certified_physics_profiles = {
    'operations': {'scqubits': {
        'spectrum': 'scqubits-cpu-evr-v1',
        'matrix_elements': 'scqubits-cpu-evr-v1',
        'export_for_lindblad': 'scqubits-cpu-evr-v1',
    }, 'josim': {'transient': 'josim-cpu-bookworm-nodev-v1'},
        'lindblad': {operation:'lindblad-cpu-vern7-evd-svd-v1'
                     for operation in ('evolve','propagator','spectrum','steadystate')}},
    'worker': {
        'version': 1, 'id': 'physics-cpu-v1', 'backend': 'cpu',
        'policy_revision': 'physics-placement-v1',
        'algorithm_set_revision': 'physics-cpu-algorithms-v1',
        'resources': {'cpus': 2, 'memory': 4},
        'isolation': {'address_space_bytes': 3*1024**3, 'file_bytes': 12*1024**2,
                      'native_threads': 1, 'uid': 1000},
        'precision': ['float64', 'complex128'],
    },
}


def physics_execution_profile(engine: str, operation: str, *, admission_policy_revision: str):
    """Resolve a fresh server-owned profile without native imports or scheduling."""
    import copy
    import re
    if (_certified_physics_profiles['operations'].get(engine, {}).get(operation)
            != admission_policy_revision or not admission_policy_revision):
        raise ValueError('execution_policy_mismatch: uncertified physics operation')
    if not re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', WORKER_IMAGE) or WORKER_IMAGE.startswith('docker:'):
        raise ValueError('execution_policy_mismatch: immutable worker image required')
    infra = os.environ.get('QSIM_SKY_INFRA', 'k8s')
    if not re.fullmatch(r'[a-zA-Z0-9_./:-]{1,128}', infra):
        raise ValueError('execution_policy_mismatch: invalid scheduling infrastructure')
    profile = copy.deepcopy(_certified_physics_profiles['worker'])
    profile['image'] = WORKER_IMAGE
    profile['resources']['infra'] = infra
    return profile


_IMAGE_DIGEST_RE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_K8S_INFRA_RE = re.compile(r"k8s(?:/[A-Za-z0-9_.-]+)?")
_TIER_30Q_INFRA_RE = re.compile(r"(?:k8s|runpod)(?:/[A-Za-z0-9_.-]+)?")
_BUDGET_EPOCH_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _parse_positive_int_env(name: str, *, default: int | None = None) -> int | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    raw = raw.strip()
    if not re.fullmatch(r"[0-9]{1,18}", raw):
        return None
    val = int(raw)
    return val if val > 0 else None


def _parse_nonnegative_int_env(name: str, *, default: int | None = None) -> int | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    raw = raw.strip()
    if not re.fullmatch(r"[0-9]{1,18}", raw):
        return None
    return int(raw)


def _parse_accelerator_list(
    raw: str | None,
    *,
    default: tuple[str, ...] | None = None,
    allowed: frozenset[str] | None = None,
) -> tuple[str, ...] | None:
    if default is None or allowed is None:
        from . import gpu_routing
        if default is None:
            default = gpu_routing.DEFAULT_30Q_ACCELERATORS
        if allowed is None:
            allowed = gpu_routing._TIER_30Q_ALLOWED_ACCELERATORS
    if raw is None or raw.strip() == "":
        return default
    items = [part.strip() for part in raw.split(",")]
    if not items or any(not item for item in items) or len(items) != len(set(items)):
        return None
    if any("v100" in item.lower() or item not in allowed for item in items):
        return None
    return tuple(items)


def gpu_routing_config() -> dict:
    """Read server-side GPU routing and tier configuration dynamically from os.environ."""
    enabled = os.environ.get("QSIM_GPU_ROUTING_ENABLED", "0") == "1"
    enable_28q = os.environ.get("QSIM_GPU_28Q_ENABLED", "0") == "1"
    enable_30q = os.environ.get("QSIM_GPU_30Q_ENABLED", "0") == "1"
    cuda_worker_image = os.environ.get("QSIM_CUDA_WORKER_IMAGE", "")
    cuda_native_sha256 = os.environ.get("QSIM_CUDA_NATIVE_SHA256", "")
    infra = os.environ.get("QSIM_SKY_INFRA", "k8s")

    image_valid = (
        bool(cuda_worker_image)
        and not cuda_worker_image.startswith("docker:")
        and _IMAGE_DIGEST_RE.fullmatch(cuda_worker_image) is not None
    )
    sha_valid = _SHA256_RE.fullmatch(cuda_native_sha256) is not None
    k8s_infra_valid = _K8S_INFRA_RE.fullmatch(infra) is not None
    cuda_config_valid = image_valid and sha_valid and k8s_infra_valid

    infra_30q = os.environ.get("QSIM_GPU_30Q_INFRA", "").strip()
    infra_30q_valid = _TIER_30Q_INFRA_RE.fullmatch(infra_30q) is not None
    accels_30q = _parse_accelerator_list(os.environ.get("QSIM_GPU_30Q_ACCELERATORS"))
    hourly_rate_cents = _parse_positive_int_env("QSIM_GPU_30Q_HOURLY_RATE_CENTS")
    reserve_cents = _parse_positive_int_env("QSIM_GPU_30Q_RESERVE_CENTS")
    spend_cap_cents = _parse_positive_int_env("QSIM_GPU_30Q_SPEND_CAP_CENTS")
    max_inflight = _parse_positive_int_env("QSIM_GPU_30Q_MAX_INFLIGHT", default=1)
    min_billable_seconds = _parse_nonnegative_int_env("QSIM_GPU_30Q_MIN_BILLABLE_SECONDS", default=60)
    raw_epoch = os.environ.get("QSIM_GPU_30Q_BUDGET_EPOCH")
    if raw_epoch is None or raw_epoch.strip() == "":
        budget_epoch: str | None = time.strftime("%Y-%m", time.gmtime())
    else:
        raw_epoch = raw_epoch.strip()
        budget_epoch = raw_epoch if _BUDGET_EPOCH_RE.fullmatch(raw_epoch) else None

    tier_30q_valid = (
        infra_30q_valid
        and accels_30q is not None
        and hourly_rate_cents is not None
        and reserve_cents is not None
        and spend_cap_cents is not None
        and max_inflight is not None
        and min_billable_seconds is not None
        and budget_epoch is not None
    )

    return {
        "enabled": enabled,
        "enable_28q": enable_28q,
        "enable_30q": enable_30q,
        "cuda_worker_image": cuda_worker_image,
        "cuda_native_sha256": cuda_native_sha256,
        "infra": infra,
        "cuda_config_valid": cuda_config_valid,
        "tier_30q": {
            "infra": infra_30q,
            "accelerators": accels_30q,
            "hourly_rate_cents": hourly_rate_cents,
            "reserve_cents": reserve_cents,
            "spend_cap_cents": spend_cap_cents,
            "max_inflight": max_inflight,
            "min_billable_seconds": min_billable_seconds,
            "budget_epoch": budget_epoch,
            "valid": tier_30q_valid,
        },
    }


def qsim_max_qubits() -> int:
    """Return the live advertised qsim max_qubits gated on complete valid config."""
    cfg = gpu_routing_config()
    if not (cfg["enabled"] and cfg["enable_28q"] and cfg["cuda_config_valid"]):
        return 26
    if cfg["enable_30q"] and cfg["tier_30q"]["valid"]:
        return 30
    return 28
