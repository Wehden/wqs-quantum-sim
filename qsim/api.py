import re
import base64
import binascii
import collections
import io
import json
import math
import os
import secrets
import shutil
import time
import uuid
import ipaddress
import hashlib
import zipfile
import zlib
from dataclasses import asdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
import numpy as np
from pydantic import WrapValidator
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from . import gpu_routing, settings, store
from . import public_docs
from .streams import router as stream_router
from .http_boundary import HttpBoundary
from .qasm_adapter import SUPPORTED_COMBINATIONS
from .auth import digest, identity
from .physics_submission import (NormalizedPhysicsRequest, normalize_physics_submission,
    canonical_physics_request, admit_physics_request, physics_schema, physics_capabilities)
from .physics_results import validate_physics_callback, validate_execution_context, make_execution_context
from .models import Submission, StimSubmission, QasmSubmission, Qasm3Submission, Completion, KeyRequest


@asynccontextmanager
async def lifespan(app):
    public_docs.public_url()
    store.init()
    yield


app = FastAPI(title="wqsim", version="0.3.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(stream_router)


app.add_middleware(HttpBoundary)


@app.exception_handler(RequestValidationError)
async def validation_error(request, error):
    details = []
    explicit = request.url.path in ('/api/jobs/lindblad', '/api/jobs/scqubits', '/api/jobs/josim')
    for item in error.errors():
        physics = getattr(item.get('ctx', {}).get('error'), 'physics_errors', None)
        if physics is not None:
            details.extend(physics)
        else:
            detail = {key: item[key] for key in ('type', 'loc', 'msg')}
            if 'pointer' in item:
                detail['pointer'] = item['pointer']
            if explicit and 'pointer' not in detail:
                detail['pointer'] = ''
            details.append(detail)
    return JSONResponse(status_code=422, content={'detail': details})


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/readyz")
def ready():
    try:
        users = json.loads(settings.TOKEN_FILE.read_text())
        assert any(u.get("active") and len(u.get("sha256", "")) == 64 for u in users)
        with store.connect() as db:
            db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
    except Exception:
        raise HTTPException(503, "Service configuration not ready")
    return {"status": "ready"}


@app.post("/api/key-requests", status_code=202)
def request_key(body: KeyRequest, request: Request):
    peer = request.client.host if request.client else "unknown"
    try:
        trusted = any(ipaddress.ip_address(peer) in ipaddress.ip_network(cidr.strip()) for cidr in os.environ.get("QSIM_TRUSTED_PROXY_CIDRS", "").split(",") if cidr.strip())
        if trusted and request.headers.get("CF-Connecting-IP"):
            peer = str(ipaddress.ip_address(request.headers["CF-Connecting-IP"]))
    except ValueError:
        pass
    ip_hash = hashlib.sha256(peer.encode()).hexdigest()
    now = time.time()
    email = body.email.strip().lower()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM request_throttle WHERE created<?", (now-3600,))
        recent_ip = db.execute("SELECT COUNT(*) FROM request_throttle WHERE ip_hash=?", (ip_hash,)).fetchone()[0]
        recent_all = db.execute("SELECT COUNT(*) FROM request_throttle").fetchone()[0]
        count = db.execute("SELECT COUNT(*) FROM key_requests WHERE status IN ('PENDING','APPROVING')").fetchone()[0]
        total = db.execute("SELECT COUNT(*) FROM key_requests").fetchone()[0]
        if recent_ip >= 3 or recent_all >= 10 or count >= 500 or total >= 5000:
            raise HTTPException(429, "Too many key requests; please try again later")
        db.execute("INSERT INTO request_throttle (ip_hash,created) VALUES (?,?)", (ip_hash, now))
        existing = db.execute("SELECT 1 FROM key_requests WHERE email=? AND status IN ('PENDING','APPROVING')", (email,)).fetchone()
        if not existing:
            db.execute("INSERT INTO key_requests (id,name,email,purpose,created) VALUES (?,?,?,?,?)",
                       (uuid.uuid4().hex, body.name, email, body.purpose, now))
    # Identical response for a new request and an already pending email. No public lookup.
    return {"status": "pending", "message": "Your request will be reviewed. A key is issued only after approval."}


@app.get("/api/me")
def me(user=Depends(identity)):
    return {"id": user, "engine": "Clifft 0.15.0"}


@app.get("/api/jobs")
def jobs(user=Depends(identity)):
    with store.connect() as db:
        return [store.public(r) for r in db.execute("SELECT * FROM jobs WHERE owner=? ORDER BY created DESC", (user,))]


def owned(job_id, user):
    with store.connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=? AND owner=?", (job_id, user)).fetchone()
    if row is None:
        raise HTTPException(404, "Job not found")
    return row


@app.post("/api/jobs", status_code=202)
def submit(body: Annotated[Submission, WrapValidator(lambda value, handler:
        normalize_physics_submission(value) if isinstance(value, dict) and
        (value.get('engine') in ('lindblad','scqubits','josim') or
         value.get('input_format') in ('lindblad_model','scqubits_model','josim_netlist'))
        else handler(value))], user=Depends(identity), idempotency_key: str | None = Header(default=None)):
    return enqueue(body,user,idempotency_key)


def canonical_request(body):
    if isinstance(body, NormalizedPhysicsRequest):
        return canonical_physics_request(body)
    canonical_body = body.model_dump()
    # Existing reservations include normalized defaults but predate engine selection and bindings.
    if canonical_body["engine"] == "clifft":
        canonical_body.pop("engine")
    legacy = canonical_body["input_format"] in ("stim", "qasm2")
    if legacy and canonical_body.get("bindings") == {}:
        canonical_body.pop("bindings")
    return json.dumps(canonical_body, sort_keys=True, separators=(",", ":"))


_GPU_ALLOWED_ERRORS = frozenset(gpu_routing.GPU_CIRCUIT_ERRORS.values())
_GPU_PROB_SUMMARY_KEYS = frozenset({
    "engine",
    "importer",
    "input_format",
    "operation",
    "qubits",
    "bitstrings",
    "bit_order",
    "probabilities",
    "precision",
    "compile_seconds",
    "execution_seconds",
    "elapsed_seconds",
})
_GPU_SAMPLE_SUMMARY_KEYS = frozenset({
    "result_schema",
    "engine",
    "importer",
    "input_format",
    "operation",
    "shots",
    "seed",
    "qubits",
    "registers",
    "counts",
    "counts_truncated",
    "preview",
    "preview_truncated",
    "compile_seconds",
    "execution_seconds",
    "elapsed_seconds",
})
_GPU_MAX_NPZ_BYTES = 9 * 1024 * 1024
_GPU_MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024
_GPU_MAX_NPY_HEADER_BYTES = 4096
_GPU_VERSION_ENGINE_RE = re.compile(r"qsim [A-Za-z0-9._+-]{1,64}")
_GPU_VERSION_IMPORTER_RE = re.compile(r"cirq [A-Za-z0-9._+-]{1,64}")
_GPU_REGISTER_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,255}")


def _reserve_gpu_spend(db, job_id, context, now, gpu_cfg=None):
    """Reserve in-flight slot and spend cap for qsim-gpu-30q-v1 inside BEGIN IMMEDIATE."""
    if not gpu_routing.is_gpu_circuit_context(context) or context.get("tier_id") != "qsim-gpu-30q-v1":
        return None
    if gpu_cfg is None:
        gpu_cfg = settings.gpu_routing_config()
    tier_30q = gpu_cfg.get("tier_30q") if isinstance(gpu_cfg, dict) else None
    if not isinstance(tier_30q, dict) or not tier_30q.get("valid"):
        raise HTTPException(
            503,
            "30-qubit GPU tier configuration unavailable; retry later",
            headers={"Retry-After": "300"},
        )
    budget_epoch = tier_30q["budget_epoch"]
    reserve_cents = tier_30q["reserve_cents"]
    hourly_rate_cents = tier_30q["hourly_rate_cents"]
    spend_cap_cents = tier_30q["spend_cap_cents"]
    max_inflight = tier_30q["max_inflight"]
    min_billable_seconds = tier_30q["min_billable_seconds"]

    in_flight = db.execute(
        "SELECT COUNT(*) FROM gpu_spend_ledger WHERE tier_id=? AND settled_cents IS NULL",
        ("qsim-gpu-30q-v1",),
    ).fetchone()[0]
    if in_flight >= max_inflight:
        raise HTTPException(
            503,
            "30-qubit GPU concurrency limit reached; retry later",
            headers={"Retry-After": "300"},
        )
    committed = db.execute(
        "SELECT COALESCE(SUM(COALESCE(settled_cents, reserved_cents)), 0) "
        "FROM gpu_spend_ledger WHERE tier_id=? AND budget_epoch=?",
        ("qsim-gpu-30q-v1", budget_epoch),
    ).fetchone()[0]
    if committed + reserve_cents > spend_cap_cents:
        raise HTTPException(
            503,
            "30-qubit GPU spend cap reached; retry later",
            headers={"Retry-After": "300"},
        )
    db.execute(
        """INSERT INTO gpu_spend_ledger
           (job_id, tier_id, budget_epoch, reserved_cents, hourly_rate_cents,
            min_billable_seconds, settled_cents, created, settled_at)
           VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL)""",
        (
            job_id,
            "qsim-gpu-30q-v1",
            budget_epoch,
            reserve_cents,
            hourly_rate_cents,
            min_billable_seconds,
            now,
        ),
    )
    return budget_epoch


def _read_bounded_npz_members(artifact: bytes, expected_members: set[str]) -> dict[str, tuple[tuple[int, ...], np.dtype]]:
    """Verify ZIP structure, bounded streaming decompression, and NPY headers before np.load."""
    with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
        members = archive.infolist()
        if len(members) != len(expected_members) or {m.filename for m in members} != expected_members:
            raise ValueError()
        if any(
            m.flag_bits & 1
            or m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or m.file_size < 0
            for m in members
        ):
            raise ValueError()
        if sum(m.file_size for m in members) > _GPU_MAX_UNCOMPRESSED_BYTES:
            raise ValueError()
        total_decompressed = 0
        member_bytes: dict[str, bytes] = {}
        for member in members:
            remaining = _GPU_MAX_UNCOMPRESSED_BYTES - total_decompressed
            member_limit = min(remaining, member.file_size)
            member_read = 0
            chunks: list[bytes] = []
            with archive.open(member) as stream:
                while True:
                    to_read = min(65536, member_limit - member_read + 1)
                    chunk = stream.read(to_read)
                    if not chunk:
                        break
                    member_read += len(chunk)
                    if member_read > member_limit:
                        raise ValueError()
                    chunks.append(chunk)
            if member_read != member.file_size:
                raise ValueError()
            total_decompressed += member_read
            member_bytes[member.filename] = b"".join(chunks)

    headers: dict[str, tuple[tuple[int, ...], np.dtype]] = {}
    for filename, payload_bytes in member_bytes.items():
        buf = io.BytesIO(payload_bytes)
        version = np.lib.format.read_magic(buf)
        if version not in ((1, 0), (2, 0)):
            raise ValueError()
        reader = (
            np.lib.format.read_array_header_1_0
            if version == (1, 0)
            else np.lib.format.read_array_header_2_0
        )
        shape, _, dtype = reader(buf, max_header_size=_GPU_MAX_NPY_HEADER_BYTES)
        header_end = buf.tell()
        if (
            header_end > _GPU_MAX_NPY_HEADER_BYTES
            or dtype.hasobject
            or dtype.fields is not None
            or not dtype.isnative
            or any(type(dim) is not int or dim < 0 for dim in shape)
            or math.prod(shape) * dtype.itemsize != len(payload_bytes) - header_end
        ):
            raise ValueError()
        headers[filename] = (shape, dtype)
    return headers


def _validate_gpu_circuit_callback(
    body: Completion,
    artifact: bytes | None,
    request: dict,
    context: dict,
) -> dict | None:
    """Validate GPU circuit callback telemetry, allowlisted error/summary, and bounded NPZ before np.load."""
    try:
        valid_ctx = gpu_routing.validate_gpu_execution_context(context, request)
        if body.status == "RUNNING":
            if (
                body.telemetry is not None
                or body.summary is not None
                or body.artifact is not None
                or body.error is not None
            ):
                raise ValueError()
            return None

        if body.status == "FAILED":
            if body.summary is not None or body.artifact is not None or artifact is not None:
                raise ValueError()
            if not isinstance(body.error, str) or body.error not in _GPU_ALLOWED_ERRORS:
                raise ValueError()
            if body.telemetry is None:
                return None
            return gpu_routing.validate_gpu_telemetry(body.telemetry, valid_ctx, require_complete=False)

        if body.status != "SUCCEEDED":
            raise ValueError()
        if body.error is not None or body.telemetry is None:
            raise ValueError()
        validated_telemetry = gpu_routing.validate_gpu_telemetry(body.telemetry, valid_ctx, require_complete=True)

        if type(body.summary) is not dict or type(artifact) is not bytes:
            raise ValueError()
        if len(artifact) > _GPU_MAX_NPZ_BYTES:
            raise ValueError()
        summary = body.summary
        if len(json.dumps(summary, allow_nan=False).encode("utf-8")) > 2 * 1024 * 1024:
            raise ValueError()

        adm = valid_ctx["admission_summary"]
        exe = valid_ctx["worker_profile"]["execution"]
        operation = adm["operation"]
        if operation != request.get("operation") or operation not in ("basis_probabilities", "sample"):
            raise ValueError()

        width = adm["declared_qubits"]
        if operation == "basis_probabilities":
            req_bitstrings = request.get("bitstrings")
            if not isinstance(req_bitstrings, list) or not req_bitstrings:
                raise ValueError()
            n_bs = len(req_bitstrings)
            expected_order = request.get("bit_order", "big")

            if set(summary.keys()) != _GPU_PROB_SUMMARY_KEYS:
                raise ValueError()
            if (
                not isinstance(summary["engine"], str)
                or _GPU_VERSION_ENGINE_RE.fullmatch(summary["engine"]) is None
                or not isinstance(summary["importer"], str)
                or _GPU_VERSION_IMPORTER_RE.fullmatch(summary["importer"]) is None
                or summary["input_format"] != request.get("input_format")
                or summary["operation"] != "basis_probabilities"
                or type(summary["qubits"]) is not int
                or summary["qubits"] != width
                or type(summary["bitstrings"]) is not list
                or summary["bitstrings"] != req_bitstrings
                or summary["bit_order"] != expected_order
                or summary["precision"] != "single"
            ):
                raise ValueError()
            for timing_key in ("compile_seconds", "execution_seconds", "elapsed_seconds"):
                val = summary[timing_key]
                if type(val) not in (int, float) or not math.isfinite(val) or float(val) < 0.0:
                    raise ValueError()
            summary_probs_raw = summary["probabilities"]
            if (
                type(summary_probs_raw) is not list
                or len(summary_probs_raw) != n_bs
                or any(
                    type(p) not in (int, float) or not math.isfinite(p) or float(p) < 0.0 or float(p) > 1.001
                    for p in summary_probs_raw
                )
            ):
                raise ValueError()

            headers = _read_bounded_npz_members(artifact, {"bitstrings.npy", "probabilities.npy"})
            bs_shape, bs_dtype = headers["bitstrings.npy"]
            prob_shape, prob_dtype = headers["probabilities.npy"]
            if bs_shape != (n_bs,) or bs_dtype.kind != "U" or bs_dtype.itemsize != 4 * width:
                raise ValueError()
            if prob_shape != (n_bs,) or prob_dtype != np.dtype("float64"):
                raise ValueError()

            with np.load(io.BytesIO(artifact), allow_pickle=False) as arrays:
                if set(arrays.files) != {"bitstrings", "probabilities"}:
                    raise ValueError()
                arr_bitstrings = arrays["bitstrings"]
                arr_probs = arrays["probabilities"]
                if (
                    arr_bitstrings.shape != (n_bs,)
                    or arr_bitstrings.dtype.kind != "U"
                    or arr_bitstrings.tolist() != req_bitstrings
                ):
                    raise ValueError()
                if (
                    arr_probs.shape != (n_bs,)
                    or arr_probs.dtype != np.dtype("float64")
                    or not np.all(np.isfinite(arr_probs))
                    or np.any(arr_probs < 0.0)
                    or np.any(arr_probs > 1.001)
                ):
                    raise ValueError()
                summary_probs = np.asarray(summary_probs_raw, dtype=np.float64)
                if summary_probs.shape != arr_probs.shape or not np.allclose(
                    summary_probs, arr_probs, rtol=1e-12, atol=1e-15
                ):
                    raise ValueError()
        else:
            expected_shots = request.get("shots")
            expected_seed = request.get("seed", 42)
            max_shots = exe["max_shots"]
            if (
                type(expected_shots) is not int
                or max_shots is None
                or not (1 <= expected_shots <= max_shots)
                or type(expected_seed) is not int
                or not (0 <= expected_seed <= 2**63 - 1)
            ):
                raise ValueError()

            if set(summary.keys()) != _GPU_SAMPLE_SUMMARY_KEYS:
                raise ValueError()
            if (
                summary["result_schema"] != "qasm-samples/1"
                or not isinstance(summary["engine"], str)
                or _GPU_VERSION_ENGINE_RE.fullmatch(summary["engine"]) is None
                or not isinstance(summary["importer"], str)
                or _GPU_VERSION_IMPORTER_RE.fullmatch(summary["importer"]) is None
                or summary["input_format"] != request.get("input_format")
                or summary["operation"] != "sample"
                or type(summary["shots"]) is not int
                or summary["shots"] != expected_shots
                or type(summary["seed"]) is not int
                or summary["seed"] != expected_seed
                or type(summary["qubits"]) is not int
                or summary["qubits"] != width
                or type(summary["counts_truncated"]) is not bool
                or type(summary["preview_truncated"]) is not bool
            ):
                raise ValueError()
            for timing_key in ("compile_seconds", "execution_seconds", "elapsed_seconds"):
                val = summary[timing_key]
                if type(val) not in (int, float) or not math.isfinite(val) or float(val) < 0.0:
                    raise ValueError()

            registers = summary["registers"]
            if type(registers) is not list or not registers:
                raise ValueError()
            seen_regs: set[str] = set()
            classical_width = 0
            for reg in registers:
                if type(reg) is not dict or set(reg.keys()) != {"name", "size", "offset"}:
                    raise ValueError()
                reg_name, reg_size, reg_offset = reg["name"], reg["size"], reg["offset"]
                if (
                    not isinstance(reg_name, str)
                    or _GPU_REGISTER_NAME_RE.fullmatch(reg_name) is None
                    or reg_name in seen_regs
                    or type(reg_size) is not int
                    or reg_size < 1
                    or type(reg_offset) is not int
                    or reg_offset != classical_width
                ):
                    raise ValueError()
                seen_regs.add(reg_name)
                classical_width += reg_size
            if classical_width < 1 or classical_width * expected_shots > 1_000_000:
                raise ValueError()
            if isinstance(request.get("circuit"), str):
                cls = gpu_routing.classify_qasm(request["circuit"], request["input_format"])
                if cls.declared_classical != classical_width:
                    raise ValueError()

            counts = summary["counts"]
            if type(counts) is not dict or len(counts) > 256:
                raise ValueError()
            counts_total = 0
            for key, count in counts.items():
                if (
                    not isinstance(key, str)
                    or len(key) != classical_width
                    or not (set(key) <= {"0", "1"})
                    or type(count) is not int
                    or not (1 <= count <= expected_shots)
                ):
                    raise ValueError()
                counts_total += count
            if counts_total > expected_shots:
                raise ValueError()

            preview = summary["preview"]
            if type(preview) is not list or len(preview) > min(20, expected_shots):
                raise ValueError()
            for row in preview:
                if (
                    type(row) is not list
                    or len(row) != classical_width
                    or any(type(bit) is not int or bit not in (0, 1) for bit in row)
                ):
                    raise ValueError()

            headers = _read_bounded_npz_members(artifact, {"classical_memory.npy"})
            mem_shape, mem_dtype = headers["classical_memory.npy"]
            if mem_shape != (expected_shots, classical_width) or mem_dtype != np.dtype("uint8"):
                raise ValueError()

            with np.load(io.BytesIO(artifact), allow_pickle=False) as arrays:
                if set(arrays.files) != {"classical_memory"}:
                    raise ValueError()
                arr_mem = arrays["classical_memory"]
                if (
                    arr_mem.shape != (expected_shots, classical_width)
                    or arr_mem.dtype != np.dtype("uint8")
                    or not np.all((arr_mem == 0) | (arr_mem == 1))
                ):
                    raise ValueError()
                actual_counts = collections.Counter(
                    "".join(map(str, row)) for row in arr_mem.tolist()
                )
                if any(actual_counts.get(k) != v for k, v in counts.items()):
                    raise ValueError()
                if summary["counts_truncated"] != (len(counts) < len(actual_counts)):
                    raise ValueError()
                if not summary["counts_truncated"] and len(counts) != len(actual_counts):
                    raise ValueError()
                if preview != arr_mem[:len(preview)].tolist():
                    raise ValueError()
                if summary["preview_truncated"] != (len(preview) < expected_shots):
                    raise ValueError()

        return validated_telemetry
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        UnicodeError,
        RecursionError,
    ):
        raise ValueError("invalid_result: invalid GPU circuit callback") from None


def enqueue(body,user,idempotency_key):
    physics = isinstance(body, NormalizedPhysicsRequest)
    if idempotency_key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}",idempotency_key):
        message = "Idempotency-Key must be 1–128 ASCII letters, digits, dots, underscores, colons or hyphens"
        if physics:
            raise RequestValidationError([{'type':'value_error','loc':['header','idempotency-key'],
                                           'msg':message,'pointer':''}])
        raise HTTPException(422,message)
    request_hash=digest(canonical_request(body))
    key_hash=digest(idempotency_key) if idempotency_key is not None else None
    context = None
    job_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    now = time.time()
    if physics:
        # Replay before current admission; the write transaction repeats this check.
        with store.connect() as db:
            if key_hash:
                previous=db.execute("SELECT * FROM job_idempotency WHERE owner=? AND key_hash=?",(user,key_hash)).fetchone()
                if previous:
                    if previous['request_hash'] != request_hash:
                        raise HTTPException(409,"Idempotency-Key was already used with a different request")
                    existing=db.execute("SELECT * FROM jobs WHERE id=? AND owner=?",(previous['job_id'],user)).fetchone()
                    if existing is None:
                        raise HTTPException(410,"The idempotent job was deleted or expired; use a new key for new work")
                    return JSONResponse(store.public(existing),status_code=202,headers={'Location':'/api/jobs/'+existing['id'],'Idempotency-Replayed':'true'})
        if os.environ.get('QSIM_PHYSICS_ENABLED') != '1':
            raise HTTPException(503, 'Physics submissions are not enabled', headers={'Retry-After':'60'})
        try:
            validated = admit_physics_request(body, policy=settings._certified_physics_profiles['operations'])
        except ValueError as error:
            raise RequestValidationError(error.physics_errors) from None
        context = validated.dispatch_context
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM job_idempotency WHERE created<? AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.id=job_idempotency.job_id)",(now-30*86400,))
        if key_hash:
            previous=db.execute("SELECT * FROM job_idempotency WHERE owner=? AND key_hash=?",(user,key_hash)).fetchone()
            if previous:
                if previous['request_hash'] != request_hash:
                    raise HTTPException(409,"Idempotency-Key was already used with a different request")
                existing=db.execute("SELECT * FROM jobs WHERE id=? AND owner=?",(previous['job_id'],user)).fetchone()
                if existing is None:
                    raise HTTPException(410,"The idempotent job was deleted or expired; use a new key for new work")
                return JSONResponse(store.public(existing),status_code=202,headers={'Location':'/api/jobs/'+existing['id'],'Idempotency-Replayed':'true'})

        release = db.execute('SELECT release,smoke_owner FROM release_control WHERE singleton=1').fetchone()
        if release['release'] and (not release['smoke_owner'] or user != release['smoke_owner']):
            raise HTTPException(503, 'Release maintenance: retry new submissions later', headers={'Retry-After': '60'})

        directory = settings.DATA / job_id
        gpu_cfg = None
        if not physics and body.engine == "qsim" and body.input_format in ("qasm2", "qasm3"):
            gpu_cfg = settings.gpu_routing_config()
            request_dict = body.model_dump()
            classification = gpu_routing.classify_qasm(body.circuit, body.input_format)
            width = classification.declared_qubits
            enable_30q = gpu_cfg["enable_28q"] and gpu_cfg["enable_30q"]
            if width in (27, 28) and not (gpu_cfg["enabled"] and gpu_cfg["enable_28q"]):
                raise HTTPException(422, "27–28 qubit GPU tier is not enabled")
            if width in (29, 30) and not (gpu_cfg["enabled"] and enable_30q):
                raise HTTPException(422, "29–30 qubit GPU tier is not enabled")
            tier_id = gpu_routing.select_qsim_tier(
                request_dict,
                classification,
                gpu_enabled=gpu_cfg["enabled"],
                enable_28q=gpu_cfg["enable_28q"],
                enable_30q=enable_30q,
            )
            if width is not None and width > 26 and tier_id is None:
                raise HTTPException(422, "Request does not meet >26 qubit GPU tier requirements")
            if tier_id is not None:
                if tier_id == "qsim-gpu-30q-v1":
                    tier_30q = gpu_cfg["tier_30q"]
                    if not (gpu_cfg["cuda_config_valid"] and tier_30q["valid"]):
                        raise HTTPException(
                            503,
                            "30-qubit GPU tier configuration unavailable; retry later",
                            headers={"Retry-After": "300"},
                        )
                    try:
                        context = gpu_routing.make_gpu_execution_context(
                            tier_id,
                            classification,
                            request_dict,
                            image=gpu_cfg["cuda_worker_image"],
                            native_sha256=gpu_cfg["cuda_native_sha256"],
                            infra=tier_30q["infra"],
                            accelerators=tier_30q["accelerators"],
                        )
                    except ValueError:
                        raise HTTPException(
                            503,
                            "30-qubit GPU tier configuration unavailable; retry later",
                            headers={"Retry-After": "300"},
                        ) from None
                else:
                    if not gpu_cfg["cuda_config_valid"]:
                        raise HTTPException(
                            503,
                            "GPU routing configuration unavailable; retry later",
                            headers={"Retry-After": "60"},
                        )
                    try:
                        context = gpu_routing.make_gpu_execution_context(
                            tier_id,
                            classification,
                            request_dict,
                            image=gpu_cfg["cuda_worker_image"],
                            native_sha256=gpu_cfg["cuda_native_sha256"],
                            infra=gpu_cfg["infra"],
                        )
                    except ValueError:
                        raise HTTPException(
                            503,
                            "GPU routing configuration unavailable; retry later",
                            headers={"Retry-After": "60"},
                        ) from None

        _reserve_gpu_spend(db, job_id, context, now, gpu_cfg)

        directory.mkdir(mode=0o700)
        # Only the controller reads this file; user tokens are never sent to compute pods.
        token_path=directory / "callback-token"
        fd=os.open(token_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as file:
            file.write(token);file.flush();os.fsync(file.fileno())
        for path in (directory,settings.DATA):
            fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
        db.execute("INSERT INTO jobs (id,owner,name,status,created,updated,request,callback_hash) VALUES (?,?,?,'QUEUED',?,?,?,?)",
                   (job_id, user, body.request.name if physics else body.name, now, now,
                    canonical_request(body) if physics else body.model_dump_json(), digest(token)))
        if key_hash:
            db.execute("INSERT INTO job_idempotency(owner,key_hash,request_hash,job_id,created) VALUES (?,?,?,?,?)",(user,key_hash,request_hash,job_id,now))
        if context is not None:
            db.execute('INSERT INTO job_dispatch(job_id,profile_json) VALUES(?,?)',
                       (job_id,json.dumps(context,sort_keys=True,separators=(',', ':'),allow_nan=False)))
    return JSONResponse(store.public(owned(job_id,user)),status_code=202,headers={'Location':'/api/jobs/'+job_id,'Idempotency-Replayed':'false'})


@app.post('/api/jobs/lindblad', status_code=202)
@app.post('/api/jobs/scqubits', status_code=202)
@app.post('/api/jobs/josim', status_code=202)
def submit_physics(request: Request, body: Any = Body(...), user=Depends(identity),
                   idempotency_key: str = Header(min_length=1,max_length=128)):
    try:
        normalized = normalize_physics_submission(body, explicit_engine=request.url.path.rsplit('/',1)[1])
    except ValueError as error:
        raise RequestValidationError(error.physics_errors) from None
    return enqueue(normalized,user,idempotency_key)


@app.get('/api/schemas/lindblad/1.json')
@app.get('/api/schemas/scqubits/1.json')
@app.get('/api/schemas/josim/1.json')
def schema(request: Request, user=Depends(identity)):
    return physics_schema(request.url.path.split('/')[-2],1)


@app.post('/api/jobs/stim',status_code=202)
def submit_stim(body:StimSubmission,user=Depends(identity),idempotency_key:str=Header(min_length=1,max_length=128)):
    return enqueue(Submission(**body.model_dump()),user,idempotency_key)


@app.post('/api/jobs/qasm2',status_code=202)
def submit_qasm(body:QasmSubmission,user=Depends(identity),idempotency_key:str=Header(min_length=1,max_length=128)):
    return enqueue(Submission(**{**body.model_dump(exclude_unset=True),
                                 'input_format': 'qasm2', 'operation': body.operation}), user, idempotency_key)


@app.post('/api/jobs/qasm3', status_code=202)
def submit_qasm3(body: Qasm3Submission, user=Depends(identity), idempotency_key: str=Header(min_length=1, max_length=128)):
    return enqueue(Submission(**{**body.model_dump(exclude_unset=True),
                                 'input_format': 'qasm3', 'operation': body.operation}), user, idempotency_key)


@app.get('/api/capabilities')
def capabilities(user=Depends(identity)):
    sampling = 'sample' in SUPPORTED_COMBINATIONS.get('qsim', {}).get('qasm2', ())
    qasm_operations = ['basis_probabilities'] + (['sample'] if sampling else [])
    qasm3_operations = list(SUPPORTED_COMBINATIONS.get('qsim', {}).get('qasm3', ()))
    formats = {'qasm2': qasm_operations}
    if qasm3_operations:
        formats['qasm3'] = qasm3_operations
    result = {'engines':{'clifft':{'version':'0.15.0','default':True},
                       'qsim':{'version':'0.22.1','input_formats':formats,'max_qubits':settings.qsim_max_qubits(),'device':'CPU','precision':'single',
                               'importer': {'name': 'cirq', 'version': '1.7.0'},
                               'sampling': {'enabled': sampling, 'result_schema': 'qasm-samples/1' if sampling else None,
                                            'classical_registers': sampling, 'measurement': sampling,
                                            'mid_circuit_measurement': sampling, 'reset': sampling,
                                            'repeated_writes': sampling, 'conditions': False, 'custom_gates': sampling,
                                            'max_shots': 10000, 'max_classical_cells': 1000000,
                                            'max_count_entries': 256, 'max_preview_shots': 20},
                               'features_by_operation': {
                                   'qasm2': {'basis_probabilities': {'custom_gates': False, 'bindings': False},
                                             **({'sample': {'custom_gates': True, 'bindings': False}} if sampling else {})},
                                   **({'qasm3': {operation: {'custom_gates': True, 'bindings': True, 'conditions': False}
                                                for operation in qasm3_operations}} if qasm3_operations else {})},
                               'binding_types': ['float[32]', 'float[64]', 'angle[32]', 'angle[64]'] if qasm3_operations else [],
                               'custom_gate_limits': {'max_expanded_operations': 65536, 'max_nesting_depth': 32}}},
            'input_formats':{'stim':['sample','basis_probabilities'], **formats},
            'transactional':'durable jobs with owner-scoped Idempotency-Key',
            'streaming':{'protocol':'SSE','progress':True,'final_result':True,'resume':'Last-Event-ID',
                         'incremental_samples':False,'reason':'Workers return complete sample arrays; incremental sample streaming is not enabled'},
            'qasm2_subset':'Probability queries retain unitary qelib1.inc circuits. Google qsim sampling supports classical registers, measurement, reset and bounded custom gates when enabled; conditions remain unsupported.',
            'client_manages':['call sequences','batches','quantum state']}
    if SUPPORTED_COMBINATIONS.get('aer'):
        result['engines']['aer'] = {
            'version': '0.18.4', 'default': False,
            'input_formats': {fmt: list(ops) for fmt, ops in SUPPORTED_COMBINATIONS['aer'].items()},
            'max_qubits': 26, 'device': 'CPU', 'method': 'statevector', 'precision': 'double',
            'importer': {'name': 'qiskit', 'version': '2.6.3', 'qasm3_importer_version': '0.6.0'},
            'sampling': {'enabled': True, 'result_schema': 'qasm-samples/1',
                         'classical_registers': True, 'measurement': True,
                         'mid_circuit_measurement': True, 'reset': True,
                         'repeated_writes': True, 'conditions': True, 'custom_gates': False,
                         'max_shots': 10000, 'max_classical_cells': 1000000,
                         'max_count_entries': 256, 'max_preview_shots': 20},
            'features_by_operation': {
                'qasm2': {'sample': {'conditions': True, 'custom_gates': False, 'bindings': False}},
                'qasm3': {'sample': {'conditions': True, 'custom_gates': False, 'bindings': False}}},
            'condition_subset': {
                'qasm2': 'whole-register equality to an in-range integer; one standard gate statement',
                'qasm3': 'scalar bit == boolean or whole-register == in-range integer; flat if/else blocks',
                'conditional_measurement_reset': ['qasm3'],
                'nested_conditions': False, 'loops': False},
            'limits': {'max_expanded_operations': 65536, 'max_source_nesting': 32}}
    if os.environ.get('QSIM_PHYSICS_ENABLED') == '1':
        result['engines'].update(physics_capabilities(settings._certified_physics_profiles['operations']))
    return result



@app.get("/api/jobs/{job_id}")
def job(job_id: str, user=Depends(identity)):
    return store.public(owned(job_id, user))


@app.post("/api/jobs/{job_id}/cancel", status_code=202)
def cancel(job_id: str, user=Depends(identity)):
    owned(job_id, user)
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='CANCELLED', updated=? WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')", (time.time(), job_id))
    return store.public(owned(job_id, user))


@app.delete("/api/jobs/{job_id}", status_code=204)
def delete_job(job_id: str, user=Depends(identity)):
    owned(job_id, user)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE id=? AND owner=?", (job_id, user)).fetchone()
        if row is None:
            raise HTTPException(404, "Job not found")
        if row["status"] not in settings.TERMINAL or not row["cleaned"]:
            raise HTTPException(409, "Wait for the job and compute cleanup to finish")
        shutil.rmtree(settings.DATA / row["id"], ignore_errors=True)
        db.execute("DELETE FROM jobs WHERE id=?", (job_id,))


@app.get("/api/jobs/{job_id}/result")
def result(job_id: str, user=Depends(identity)):
    row = owned(job_id, user)
    if row["status"] != "SUCCEEDED":
        raise HTTPException(409, "Results are not available")
    return FileResponse(settings.DATA / row["id"] / "result.npz", filename=f"qsim-{row['id']}.npz", media_type="application/octet-stream")


def callback_job(job_id, authorization):
    with store.connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or not authorization.startswith("Bearer ") or not secrets.compare_digest(row["callback_hash"], digest(authorization[7:])):
        raise HTTPException(401, "Invalid job credential")
    return row


@app.get("/internal/jobs/{job_id}")
def input_job(job_id: str, authorization: str = Header(default=""),
              execution_protocol: str = Header(default="", alias="X-WQSIM-Execution-Context")):
    row = callback_job(job_id, authorization)
    if row["status"] in settings.TERMINAL:
        raise HTTPException(409, "Job has ended")
    request = json.loads(row['request'])
    if request.get('engine') in ('lindblad','scqubits','josim'):
        if execution_protocol not in ('', '2'):
            raise HTTPException(400, 'Unsupported physics execution protocol')
        with store.connect() as db:
            dispatch = db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?',(job_id,)).fetchone()
        if dispatch is None or dispatch['profile_json'] is None:
            raise HTTPException(503,'Physics execution context unavailable')
        context = json.loads(dispatch['profile_json'])
        # Previously accepted jobs retain their pinned worker's flat transport.
        if context.get('version') == 1 and not execution_protocol:
            return request
        return {'request':request,'execution_context':context}
    with store.connect() as db:
        dispatch = db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?', (job_id,)).fetchone()
    if dispatch is not None and dispatch['profile_json'] is not None:
        try:
            raw_context = json.loads(dispatch['profile_json'])
        except ValueError:
            raise HTTPException(503, 'GPU execution context unavailable') from None
        if gpu_routing.is_gpu_circuit_context(raw_context):
            if execution_protocol != '2':
                raise HTTPException(400, 'GPU execution context requires X-WQSIM-Execution-Context: 2')
            try:
                context = gpu_routing.validate_gpu_execution_context(raw_context, request)
            except ValueError:
                raise HTTPException(503, 'GPU execution context unavailable') from None
            return {'request': request, 'execution_context': context}
        raise HTTPException(503, 'Execution context unavailable')
    return request


@app.post("/internal/jobs/{job_id}")
def complete(job_id: str, body: Completion, authorization: str = Header(default="")):
    accepted = callback_job(job_id, authorization)
    if body.status == "RUNNING" and body.telemetry is not None:
        raise HTTPException(422, "Telemetry is not accepted on RUNNING callbacks")
    if body.summary is not None and len(json.dumps(body.summary).encode()) > 2 * 1024 * 1024:
        raise HTTPException(422, "Result summary too large")
    accepted_request = json.loads(accepted['request'])
    is_physics = accepted_request.get('engine') in ('lindblad', 'scqubits', 'josim')
    raw_profile = None
    if not is_physics:
        with store.connect() as db:
            dispatch = db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?', (job_id,)).fetchone()
            raw_profile = dispatch['profile_json'] if dispatch is not None else None
    gpu_context = None
    is_gpu = False
    if not is_physics and raw_profile is not None:
        try:
            parsed_profile = json.loads(raw_profile)
        except ValueError:
            parsed_profile = None
        if gpu_routing.is_gpu_circuit_context(parsed_profile):
            is_gpu = True
            gpu_context = parsed_profile
    if not is_gpu and body.telemetry is not None:
        raise HTTPException(422, "Telemetry is only accepted for GPU circuit jobs")
    artifact = None
    validated_telemetry = None
    if body.status == "SUCCEEDED":
        if not body.artifact or body.summary is None:
            raise HTTPException(422, "Success requires results")
        try:
            artifact = base64.b64decode(body.artifact, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "Invalid result encoding")
        if not artifact.startswith(b"PK"):
            raise HTTPException(422, "Result must be an NPZ archive")
        if accepted['status'] in settings.TERMINAL:
            if accepted['status'] == body.status:
                return {'status':accepted['status']}
            raise HTTPException(409,'Job has ended')
        if is_physics:
            try:
                with store.connect() as db:
                    context = json.loads(db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?',(job_id,)).fetchone()[0])
                if context.get('version') == 1:
                    # A legacy context can be upgraded for validation only if its exact plan still exists.
                    plan = normalize_physics_submission(accepted_request).request.admission_plan()
                    validate_execution_context(context,plan,expected_profile=settings._certified_physics_profiles['worker'])
                    context = {**context,'result_plan':asdict(plan.result),
                               'native_identity':make_execution_context(plan,context['worker_profile'])['native_identity']}
                validate_physics_callback(artifact,body.summary,accepted_request,context)
            except (ValueError,TypeError,KeyError,IndexError):
                raise HTTPException(422,'Invalid physics result contract') from None
        elif is_gpu:
            try:
                validated_telemetry = _validate_gpu_circuit_callback(body, artifact, accepted_request, gpu_context)
            except ValueError:
                raise HTTPException(422, 'Invalid GPU circuit result contract') from None
        elif raw_profile is not None:
            raise HTTPException(422, 'Invalid execution context')
    elif is_gpu:
        if accepted['status'] in settings.TERMINAL:
            if accepted['status'] == body.status:
                return {'status': accepted['status']}
            raise HTTPException(409, 'Job has ended')
        try:
            validated_telemetry = _validate_gpu_circuit_callback(body, None, accepted_request, gpu_context)
        except ValueError:
            raise HTTPException(422, 'Invalid GPU circuit callback') from None
    elif not is_physics and raw_profile is not None and accepted['status'] not in settings.TERMINAL:
        raise HTTPException(422, 'Invalid execution context')
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row["status"] in settings.TERMINAL:
            # Idempotent callbacks never resurrect cancelled or failed jobs.
            if row["status"] == body.status:
                return {"status": row["status"]}
            raise HTTPException(409, "Job has ended")
        if artifact is not None:
            dest = settings.DATA / job_id / "result.npz"
            temp = dest.with_suffix(".tmp")
            with temp.open("wb") as f:
                f.write(artifact)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(dest)
        db.execute("UPDATE jobs SET status=?, updated=?, error=?, summary=? WHERE id=?",
                   (body.status, time.time(), body.error, json.dumps(body.summary) if body.summary else None, job_id))
        if validated_telemetry is not None:
            db.execute("UPDATE job_dispatch SET gpu_telemetry_json=? WHERE job_id=?",
                       (json.dumps(validated_telemetry, sort_keys=True, separators=(",", ":"), allow_nan=False), job_id))
    return {"status": body.status}


@app.get('/agents.md',include_in_schema=False)
@app.api_route('/static/agents.md', methods=['GET', 'HEAD'], include_in_schema=False)
def agent_guide():
    return Response(public_docs.render('agents.md'), media_type='text/markdown',
                    headers={'Content-Disposition': 'attachment; filename="qsim-agent-guide.md"'})


@app.get("/")
@app.api_route('/static/index.html', methods=['GET', 'HEAD'], include_in_schema=False)
def index():
    return HTMLResponse(public_docs.render('index.html'))


app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
