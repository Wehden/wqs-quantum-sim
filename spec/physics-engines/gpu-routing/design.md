# Design: Production GPU routing for qsim

**Status:** Gate 3 approved (incorporating `security-sentinel` revisions and Gate 4 `spec-audit` codebase-alignment updates). Gate 1 ([context](context.md)) and Gate 2 ([requirements](requirements.md)) approved by user on 2026-12-27 (baseline `4cda4aa`). Preserves `GPUR-001`–`GPUR-012` verbatim.

## Overview

Production GPU routing enables transparent server-selected CUDA execution for qualifying Google `qsim` requests across two increments while leaving all CPU workloads (`clifft`, `aer`, `scqubits`, `lindblad`, `josim`, `qsim` `qasm2` probabilities, `<= 26`q `qsim` sampling, and shallow/small `<= 26`q `qsim` probabilities) unchanged:

- **Increment 1 (`GPUR-001`–`GPUR-007`, `GPUR-010`–`GPUR-012`):** Routes public `qsim` `qasm3` `basis_probabilities` requests with pure-Python-verified `declared_qubits == 26`, `len(bitstrings[0]) == 26`, zero custom `gate` declarations, zero non-unitary/control-flow statements, allowlisted `stdgates.inc` multi-qubit gates, and `>= 600` multi-qubit gate statements to `worker-qsim-cuda` on eligible internal non-V100 GPUs (`RTX3060`, `RTX5060TI`, `RTX5080`) via SkyPilot Managed Jobs and persisted immutable `job_dispatch.profile_json`. Unconditionally packages, verifies, publishes, and live-accepts `worker-qsim-cuda` through the public API in CI/CD.
- **Increment 2 (`GPUR-008`, `GPUR-009`, gated on Increment 1 acceptance):**
  - **28q internal tier:** After 20-pair `CUPTI_MEMORY2`/process-VRAM-traced confirmation on internal `>= 16 GiB` GPUs, admits `27–28`q `qsim` `qasm3` `basis_probabilities` and `qasm2`/`qasm3` `sample` (`shots <= 4,096`) with `circuit <= 131,072` chars exclusively to `["RTX5060TI", "RTX5080"]`.
  - **30q gated tier (disabled by default):** Requires explicit operator opt-in, SM 8.0 (`80-real`) verification, and an atomic SQLite spend-cap + concurrency ledger (`gpu_spend_ledger`); admits only `29–30`q `qsim` `qasm3` `basis_probabilities` (`circuit <= 131,072` chars) and fails closed with HTTP 503 when budget/in-flight slots are exhausted or unconfigured.

**Resolution of Gate 3 open items:**
- **OPEN-001 resolved:** Compile SM 8.0 into the single `worker-qsim-cuda` image by replacing unused `70-real` (excluded V100) with `80-real` (`CUDAARCHS="80-real;86-real;120-real"`, plus negative `! grep -q 'sm_70\b'`), avoiding a 5th bundle target with ~0 net build-time and image-size delta; enforce 30q spend caps and in-flight limits atomically inside `api.enqueue()`'s `BEGIN IMMEDIATE` transaction via `gpu_spend_ledger` (storing immutable per-job `hourly_rate_cents` and `min_billable_seconds`) with terminal settlement in `controller.py`.
- **OPEN-002 resolved:** Unconditional 4-target CI builds (`api`, `controller`, `worker`, `worker-qsim-cuda`) share the cached `worker-base` stage, adding ~10–14 min incrementally (~22–32 min total) and fitting within the existing 45-minute hosted and local Docker CI budgets; update `.github/workflows/ci.yml` in the same PR as `tools/ci/check-release.sh` so local CI deterministically falls back to hosted `worker-image` until post-merge `PIN` + `WQS_DOCKER_PARENT_SHA256` refresh.

## Architecture

The design absorbs routing, dispatch, containment, and CD changes into existing modules plus **one** focused pure-Python module (`qsim/gpu_routing.py`) shared safely across `api`, `controller`, `worker`, and `worker-qsim-cuda` images.

| Component | Module(s) | Responsibilities & Boundaries |
| --- | --- | --- |
| Pure-Python classifier & tier policy | `qsim/gpu_routing.py` **(new)** | Stdlib-only (`re`, `json`, `hashlib`, `dataclasses`, `math`). Single-pass non-backtracking QASM2/QASM3 lexer/classifier with zero `cirq`/`qsimcirq`/`clifft`/`qiskit_aer`/`numpy` imports; defines certified tier specs (`qsim-gpu-26q-v1`, `qsim-gpu-28q-v1`, `qsim-gpu-30q-v1`), builds/validates `kind="qsim-gpu"` `profile_json` contexts, defines fixed sanitized GPU error catalog (`GPU_CIRCUIT_ERRORS`), and validates worker GPU telemetry payloads. |
| Admission & schema boundary | `qsim/models.py`, `qsim/settings.py`, `qsim/api.py`, `qsim/store.py` | Preserves `ConfigDict(extra="forbid", strict=True)`. `models.py` enforces `65,536` chars for all `<= 26`q and non-`qsim` requests and up to `131,072` chars exclusively for pure-Python-verified `27–30`q `qsim` requests (Increment 2), plus strict optional `Completion.telemetry`. `settings.py` reads operator CUDA image/native-SHA and tier toggles, gating `qsim_max_qubits()` on both enablement and complete valid config. `api.py` enforces exact `BEGIN IMMEDIATE` admission ordering, persists immutable `profile_json` (and 30q `gpu_spend_ledger` row), serves `execution_context` on `/internal/jobs/{id}`, validates GPU callback telemetry/summary/errors and ZIP/NPY headers before `np.load`, and stores private telemetry only in `job_dispatch.gpu_telemetry_json`. |
| Managed Jobs dispatcher | `qsim/controller.py` | Extends `_execution_profile()` to validate `kind="qsim-gpu"` alongside physics v1/v2 while preserving CPU circuit jobs (`profile_json IS NULL`). Renders Managed Jobs `task_config()` with unordered non-V100 `any_of`, K8s `pod_config` (`set_pod_resource_limits: True`, `automountServiceAccountToken: False`, `ephemeral-storage: 30G`, `imagePullPolicy: IfNotPresent`), `sudo --preserve-env=...,CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH`, `--secret QSIM_JOB_TOKEN`, and `QSIM_EXECUTION_CONTEXT`. Blocks CUDA jobs from legacy `worker_pool`, settles `gpu_spend_ledger` atomically on terminal observation or pre-launch cancellation/rejection. |
| GPU worker & fresh child | `qsim/worker.py`, `qsim/qasm_adapter.py`, `qsim/held_cuda.py`, `qsim/qsim_cuda_canary.py` | `worker.remote()` pops `QSIM_JOB_TOKEN` from `os.environ` immediately after reading, enforces bidirectional `QSIM_EXECUTION_CONTEXT` equality, `_runtime_policy()` source SHA-256, and UID 1000, strips secrets from child env, runs child with `stdin/stdout/stderr=DEVNULL`, and reads bounded `_read_gpu_circuit_payload(output)`. `worker.simulate()` sets `RLIMIT_FSIZE=12 MiB` and `RLIMIT_CORE=0` first, validates `source` (`<= 16 MiB`, non-symlink), omits `RLIMIT_AS` *only* after `validate_gpu_execution_context()` succeeds with `backend=="cuda"` and `address_space_bytes is None`, and sets `RLIMIT_AS=3 GiB` otherwise. `simulate_qsim_gpu()` verifies `qsim_cuda` path inside `sys.prefix` + SHA-256, checks `cuDeviceGetCount() == 1` + `cuMemGetInfo_v2` VRAM floors + non-V100/SM `>= 8.0`, runs `qasm_adapter.prepare()` asserting `len(qubits) == admission_summary['declared_qubits']` and `not custom_gates` on 26q, executes `qsim_cuda` (`cpu_threads=1`, `gpu_mode=0`, `max_fused_gate_size=4|2`) + `cuCtxSynchronize()`, and emits allowlisted `FAILED` with zero CPU fallback. Removes `V100` from `held_cuda.py` and `RLIMIT_AS` from CUDA runs in `qsim_cuda_canary.py`. |
| Observer & acceptance | `qsim/managed_evidence.py`, `qsim/observability.py`, `qsim/release_probe.py`, `tools/cd/{release,acceptance}.py` | Reuses existing `observability.collect_managed()` and `managed_evidence.verified_allocation(..., gpus=1, cpus=2, memory=16, storage=30)` for K8s tiers; adds SkyPilot-verified retirement for non-K8s 30q cloud jobs. `release_probe.py`, `acceptance.py`, and `release.py` validate CPU (`gpus == 0`) + live public-API GPU (`gpus == 1`) cells in `schema: 4` and verify public API redaction. |
| Packaging & CI | `deploy/Dockerfile`, `tools/ci/{check-release.sh,image_artifacts.py}`, `tools/cd/image_smoke.py`, `.github/workflows/ci.yml` | `worker-base` includes `qsim/gpu_routing.py`; `worker-qsim-cuda` compiles `CUDAARCHS="80-real;86-real;120-real"`, asserts `sm_80`/`sm_86`/`sm_120` present and `sm_70` absent, and refreshes `/opt/josim/share/physics-policy.json` `source_sha256` (read-only to UID 1000). `check-release.sh` runs `qualify.py --check-package`, `worker._runtime_policy()`, non-writability check as UID 1000, and `uv pip check` unconditionally across all 4 targets. `image_smoke.py` asserts zero `cirq`/`qsimcirq`/`clifft`/`qiskit_aer` imports in `api`. |

### Pure-Python QASM Admission Classifier (`qsim/gpu_routing.py`)

`classify_qasm(source: str, input_format: str) -> QasmClassification` executes in strictly linear $O(|source|)$ time with zero backtracking and zero recursion:

1. **Single-pass non-backtracking lexer (`_tokenize_qasm`):**
   - Scans `source` character-by-character / with anchored flat token patterns (NEVER `re.sub` comment pre-stripping, which corrupts string literals containing `//` or `/*`).
   - On `//`, advances via `source.find('\n', pos)`. On `/*`, advances via `source.find('*/', pos + 2)`; if absent, aborts immediately with `uncertain=True`.
   - On `"`, scans to closing `"` on the same line; unterminated strings abort immediately with `uncertain=True`.
   - Tracks `{`/`}` and `(`/`)` nesting strictly iteratively with explicit integer counters (no recursion); any negative depth, depth `> 32`, or non-zero final depth sets `uncertain=True`.
   - Rejects `^` (exponent operator) by setting `has_disallowed_control_or_nonunitary=True`.
2. **Header, `include`, `input`, and register declarations:**
   - Parses leading `OPENQASM <ver>;` (`"2.0"` or `"3.0"`).
   - Validates `include "<name>";` strictly against `{"qelib1.inc", "stdgates.inc"}` (any other include sets `has_unsupported_include=True` and `uncertain=True`).
   - Parses top-level `input <type> <name>;` declarations, recording `declared_inputs` and requiring `<type>` in `{"float[32]", "float[64]", "angle[32]", "angle[64]"}` (any other input type sets `uncertain=True`).
   - Parses top-level register declarations matching `qsim/qasm_adapter.py:_preflight`:
     - `qreg <id>[<N>];` -> `qregs[id] = N`
     - `qubit <id>;` -> `qregs[id] = 1`; `qubit[<N>] <id>;` -> `qregs[id] = N`
     - `creg <id>[<N>];`, `bit <id>;`, `bit[<N>] <id>;` -> `declared_classical += N`
     - Duplicate register names, sizes `< 1` or `> 1024`, or malformed syntax set `uncertain=True` and `declared_qubits=None`.
3. **Disallowed constructs & custom gates:**
   - Any `gate` or `opaque` keyword sets `has_custom_gate=True` and skips its iteratively balanced `{ ... }` body (unbalanced braces set `uncertain=True`).
   - Any `measure`, `reset`, `if`, `else`, `for`, `while`, `switch`, `def`, `cal`, `defcal`, `extern`, `delay`, `box`, `let`, or `@` modifier sets `has_disallowed_control_or_nonunitary=True`.
   - `const` and `barrier` statements are skipped cleanly.
4. **Multi-qubit gate statement counting (Increment 1):**
   - For each remaining top-level statement `<gate_name> [ ( <balanced_params> ) ] <op_1> , <op_2> ... ;`:
     - Resolves each operand as `(reg, idx)` for `<reg>[<int>]` (`0 <= idx < qregs[reg]`) or `(reg, 0)` for scalar `qregs[reg] == 1`. Broadcast registers (`qregs[reg] > 1` without index), unknown registers, out-of-range indices, or non-integer index expressions set `uncertain=True`.
     - If `len(resolved_operands) >= 2`: requires `<gate_name>` to be in `STD_MULTI_QUBIT_GATES` (the fixed standard `stdgates.inc`/`qelib1.inc` multi-qubit gate allowlist: `cx`, `cy`, `cz`, `ch`, `cp`, `crx`, `cry`, `crz`, `cu`, `cu1`, `cu3`, `csx`, `swap`, `cswap`, `ccx`, `rxx`, `ryy`, `rzz`, `dcx`, `ecr`, `iswap`, `xx_plus_yy`, `xx_minus_yy`, `c3x`, `c4x`, `mcx`); unknown multi-qubit gate names set `uncertain=True` (routing safely to CPU).
     - Increments `multi_qubit_gate_statements` **iff** all operands resolve cleanly, `<gate_name>` is allowlisted, and `len(set(resolved_operands)) >= 2` (distinct qubit operands).
5. **Routing predicate (`select_qsim_tier`):**
   - **Increment 1 (`qsim-gpu-26q-v1`):** Selected **iff** `gpu_enabled` AND `engine == "qsim"`, `input_format == "qasm3"`, `operation == "basis_probabilities"`, `not uncertain`, `not has_unsupported_include`, `header_version == "3.0"`, `declared_qubits == 26`, `declared_classical == 0`, `bitstrings` non-empty with `len(bitstrings[0]) == 26`, `set(declared_inputs) == set(bindings)`, `not has_custom_gate`, `not has_disallowed_control_or_nonunitary`, and `multi_qubit_gate_statements >= 600`. Any other `<= 26`q request (including `uncertain=True`) returns `None` (CPU unchanged, `GPUR-001`).
   - **Increment 2 (`qsim-gpu-28q-v1`, `27 <= declared_qubits <= 28`):** Requires `engine == "qsim"`, matching `header_version` (`"2.0"`/`"3.0"`), zero unterminated comments/strings, `not has_unsupported_include`, no `^`, and valid register declarations (custom `gate` definitions remain permitted per `GPUR-008`). For `basis_probabilities`: requires `input_format == "qasm3"`, `len(bitstrings[0]) == declared_qubits`, `declared_classical == 0`, and `not has_disallowed_control_or_nonunitary`. For `sample`: requires `input_format in ("qasm2", "qasm3")`, `1 <= shots <= 4096`, `declared_classical >= 1`, and `declared_classical * shots <= 1_000_000`. Any violation raises HTTP 422 before queueing.
   - **Increment 2 (`qsim-gpu-30q-v1`, `29 <= declared_qubits <= 30`):** Requires `engine == "qsim"`, `input_format == "qasm3"`, `operation == "basis_probabilities"`, `header_version == "3.0"`, zero unterminated comments/strings, `not has_unsupported_include`, no `^`, `len(bitstrings[0]) == declared_qubits`, `declared_classical == 0`, and `not has_disallowed_control_or_nonunitary`. Admitted only when `enable_30q` is active (otherwise HTTP 422); `declared_qubits > 30` always fails with HTTP 422 (`GPUR-009`).

### Payload Cap Enforcement (`qsim/models.py`)

- **Increment 1:** `Submission.circuit`, `StimSubmission.circuit`, and `QasmSubmission.circuit` retain `max_length=65536` unchanged.
- **Increment 2:** `StimSubmission.circuit` stays `max_length=65536`. `Submission.circuit` and `QasmSubmission.circuit` raise the outer Pydantic bound to `max_length=131072` (hard upper bound before tokenization). Inside `Submission.valid_operation()` (also invoked by `QasmSubmission` and `Qasm3Submission`):
  - If `len(self.circuit) > 65536`: immediately raise `ValueError` (HTTP 422) unless `self.engine == "qsim"`, `self.input_format in ("qasm2", "qasm3")`, and `classify_qasm(self.circuit, self.input_format)` verifies `declared_qubits in (27, 28, 29, 30)` with valid matching header, zero unterminated comments/strings, allowlisted includes, and no `^`.
  - Structural >26q checks (`declared_qubits > 30`, `qasm2` `basis_probabilities`, `29–30`q `sample`, `shots > 4096`, bitstring width mismatch, `declared_classical * shots > 1_000_000`) fail synchronously in `models.py` with HTTP 422. Live tier toggles (`QSIM_GPU_28Q_ENABLED`, `QSIM_GPU_30Q_ENABLED`), CUDA image config checks, and 30q spend-cap/in-flight reservations execute inside `api.enqueue()`'s `BEGIN IMMEDIATE` transaction *after* `Idempotency-Key` replay so replayed keys remain invariant (`GPUR-002`, `GPUR-008`, `GPUR-009`).

### Increment 2 Packaging & Gated 30q Spend Cap (OPEN-001 Resolution)

1. **Single `worker-qsim-cuda` image with SM 8.0 (`80-real`):**
   - `deploy/Dockerfile` changes `CUDAARCHS="70-real;86-real;120-real"` to `CUDAARCHS="80-real;86-real;120-real"`, checks `for sm in 80 86 120; do printf '%s\n' "$targets" | grep -q "sm_${sm}\b" || exit 1; done`, and adds the negative guard `! printf '%s\n' "$targets" | grep -q 'sm_70\b'`.
   - **Tradeoff:** `70-real` served only V100 (permanently excluded by `GPUR-004`). Replacing `70-real` with `80-real` keeps 3 SM architectures (~0 s net build delta, ~0 MiB image-size delta), enforces V100 exclusion at compile time, and avoids a ~2.3 GB 5th bundle tarball and duplicate CD plumbing.
2. **Operator opt-in, infra allowlist, in-flight cap & atomic SQLite spend ledger (`GPUR-009`):**
   - All 30q env vars default unset/disabled: `QSIM_GPU_30Q_ENABLED=1`, `QSIM_GPU_30Q_INFRA` (validated strictly against `^(?:k8s|runpod)(?:/[A-Za-z0-9_.-]+)?$`), `QSIM_GPU_30Q_ACCELERATORS` (default `A100-80GB`, validated against compiled SM-8.0+ non-V100 allowlist), `QSIM_GPU_30Q_HOURLY_RATE_CENTS` (positive int), `QSIM_GPU_30Q_RESERVE_CENTS` (positive int), `QSIM_GPU_30Q_SPEND_CAP_CENTS` (positive int), `QSIM_GPU_30Q_MAX_INFLIGHT` (positive int, default `1`), `QSIM_GPU_30Q_MIN_BILLABLE_SECONDS` (non-negative int, default `60`), and optional `QSIM_GPU_30Q_BUDGET_EPOCH` (default current UTC `YYYY-MM`).
   - While `QSIM_GPU_30Q_ENABLED != "1"`: `/api/capabilities` advertises `max_qubits <= 28` and `29–30`q requests fail with HTTP 422.
   - `settings.qsim_max_qubits()` advertises `28` only when Increment 1 + 28q enablement AND valid `QSIM_CUDA_WORKER_IMAGE`/`QSIM_CUDA_NATIVE_SHA256` are present, and `30` only when 28q is valid AND `QSIM_GPU_30Q_ENABLED == "1"` AND every required 30q infra/rate/reserve/cap/in-flight field validates cleanly.
   - While `QSIM_GPU_30Q_ENABLED == "1"`: any missing/invalid 30q config, `in_flight >= max_inflight`, or `committed + reserve_cents > spend_cap_cents` inside `enqueue()`'s `BEGIN IMMEDIATE` transaction fails closed with HTTP 503 (`Retry-After: 300`) before creating any job row.

## Data Flow

```mermaid
sequenceDiagram
    autonumber
    participant Client
    participant API as qsim.api (+ gpu_routing)
    participant DB as SQLite (WAL)
    participant Ctrl as qsim.controller (ManagedDispatcher)
    participant Sky as SkyPilot Managed Jobs (k8s/cloud)
    participant Worker as worker-qsim-cuda (UID 1000)
    participant Child as Fresh CUDA Child (no RLIMIT_AS)
    participant Obs as qsim.observability

    Client->>API: POST /api/jobs (qsim qasm3/qasm2)
    API->>API: Strict Pydantic + linear pure-Python classify_qasm()
    API->>DB: BEGIN IMMEDIATE: (1) idempotency (2) hold (3) live tier/CUDA config (4) 30q inflight+spend
    API->>DB: (5) mkdir+token (6) INSERT jobs, job_dispatch(profile_json), [gpu_spend_ledger]
    API-->>Client: 202 Accepted (Location, Idempotency-Replayed)

    Ctrl->>DB: Poll QUEUED jobs + validate _execution_profile()
    Ctrl->>DB: Mark LAUNCHING + managed_name/scope/image/task_digest
    Ctrl->>Sky: sky jobs launch --detach-run --secret QSIM_JOB_TOKEN task.yaml (unordered non-V100 any_of)
    Sky-->>Ctrl: managed_id
    Ctrl->>DB: Persist managed_id

    Worker->>Worker: Read & pop QSIM_JOB_TOKEN from os.environ
    Worker->>API: GET /internal/jobs/{id} (Bearer token, X-WQSIM-Execution-Context: 2)
    API-->>Worker: {request, execution_context}
    Worker->>Worker: Bidirectional QSIM_EXECUTION_CONTEXT check, _runtime_policy(), UID 1000
    Worker->>API: POST /internal/jobs/{id} {status: RUNNING}
    Worker->>Child: Spawn scrubbed env + stdin/stdout/stderr=DEVNULL (NO token)
    Child->>Child: Set RLIMIT_FSIZE=12MiB, RLIMIT_CORE=0 -> validate source -> omit RLIMIT_AS iff validated CUDA
    Child->>Child: Verify qsim_cuda in sys.prefix + SHA-256, qasm_adapter.prepare(), cuDeviceGetCount==1, cuMemGetInfo_v2 >= floor
    Child->>Child: QSimSimulator(cpu_threads=1, use_gpu=True, gpu_mode=0, max_fused_gate_size=4|2) + cuCtxSynchronize()
    Child-->>Worker: Bounded output.json (<= 12 MiB, non-symlink)
    Worker->>API: POST /internal/jobs/{id} {status: SUCCEEDED|FAILED, summary, artifact, telemetry}
    API->>API: Validate telemetry, allowlisted error/summary, pre-load ZIP/NPY bounds
    API->>DB: BEGIN IMMEDIATE: terminal guard -> write result.npz -> UPDATE jobs & gpu_telemetry_json

    Ctrl->>Sky: sky jobs queue --all --output json
    Ctrl->>DB: Record managed_status/timing + settle gpu_spend_ledger (immutable row rate)
    Obs->>DB: Verify allocation (gpus==1, image digest) & retirement (K8s pod absent / cloud cluster absent) -> cleaned=1
    Client->>API: GET /api/jobs/{id} & /api/jobs/{id}/result
    API-->>Client: Redacted public summary + allow_pickle=False NPZ
```

## Public Interfaces

### External HTTP APIs & Capabilities
- **Routes & schemas (`POST /api/jobs`, `/api/jobs/qasm2`, `/api/jobs/qasm3`, `/api/jobs/{id}`, `/api/jobs/{id}/result`, SSE):** Unchanged routes, `ConfigDict(extra="forbid", strict=True)`, SSE frames, and `allow_pickle=False` NPZ schemas (`bitstrings`/`probabilities`, `classical_memory`). Increment 2 relaxes `circuit` from `65,536` to `131,072` chars strictly for admitted `27–30`q `qsim` requests (`GPUR-008`, `GPUR-009`).
- **`GET /api/capabilities`:** Advertises live verified `engines.qsim.max_qubits` via `settings.qsim_max_qubits()` (`26` in Increment 1; `28` when Increment 2 28q + valid CUDA config are active; `30` only while gated 30q + valid 30q config are active). Never advertises unproven tiers, internal accelerator models, image digests, or client-selectable GPU/backend fields (`PHY-020`, `GPUR-009`, `GPUR-010`).

### Internal Worker Protocol (`/internal/jobs/{id}`)
- **`GET /internal/jobs/{id}`:** For CPU circuit jobs (`profile_json IS NULL`), returns flat `request` unchanged. For GPU circuit jobs (`kind == "qsim-gpu"`), requires `X-WQSIM-Execution-Context: 2` and returns `{"request": request, "execution_context": context}`.
- **`POST /internal/jobs/{id}` (`Completion`):** Adds optional `telemetry: dict | None = None` (`<= 4,096` bytes JSON).
  - Rejected with HTTP 422 if `telemetry is not None` on `status == "RUNNING"` OR on any non-GPU job (CPU circuit or physics).
  - For `kind == "qsim-gpu"`: validated via `validate_gpu_telemetry(telemetry, context, require_complete=(status == "SUCCEEDED"))` on both `SUCCEEDED` (required, complete, `compute_capability >= 8.0`) and `FAILED` (optional partial diagnostics), persisted to `job_dispatch.gpu_telemetry_json` inside `BEGIN IMMEDIATE` after the terminal-status guard.
  - For `kind == "qsim-gpu"` `FAILED`: requires `summary is None`, `artifact is None`, and `error` matching `GPU_CIRCUIT_ERRORS` (fixed sanitized catalog).
  - For `kind == "qsim-gpu"` `SUCCEEDED`: requires `error is None`, exact allowlisted public `summary` keys agreeing with the NPZ artifact, and bounded ZIP/NPY header verification (`len(raw) <= 9 MiB`, exact member names, no encryption, `sum(file_size) <= 2 MiB`, bounded streaming decompression read, `max_header_size=4096`, native non-object dtypes, exact shapes) before `np.load(..., allow_pickle=False)`.

### Configuration & Environment Variables

| Variable | Deployment(s) | Default | Purpose |
| --- | --- | --- | --- |
| `QSIM_CUDA_WORKER_IMAGE` | `api`, `controller` | unset | Immutable `worker-qsim-cuda@sha256:<64-hex>` digest set by CD (`GPUR-011`). |
| `QSIM_CUDA_NATIVE_SHA256` | `api`, `controller` | unset | 64-hex SHA-256 of `qsimcirq/qsim_cuda*.so` from CI bundle (`GPUR-003`, `GPUR-011`). |
| `QSIM_GPU_ROUTING_ENABLED` | `api` | `0` (set `1` by Inc 1 CD) | Master switch for Increment 1 26q GPU admission; flipping to `0` halts new GPU routing during backout (`GPUR-012`). |
| `QSIM_GPU_28Q_ENABLED` | `api` | `0` | Increment 2 opt-in for `27–28`q internal `>= 16 GiB` tier (`GPUR-008`). |
| `QSIM_GPU_30Q_ENABLED` | `api` | `0` | Increment 2 opt-in for `29–30`q gated tier (`GPUR-009`). |
| `QSIM_GPU_30Q_INFRA` | `api` | unset | Strict allowlist `^(?:k8s\|runpod)(?:/[A-Za-z0-9_.-]+)?$` for 30q placement (`GPUR-009`). |
| `QSIM_GPU_30Q_ACCELERATORS`, `QSIM_GPU_30Q_HOURLY_RATE_CENTS`, `QSIM_GPU_30Q_RESERVE_CENTS`, `QSIM_GPU_30Q_SPEND_CAP_CENTS`, `QSIM_GPU_30Q_MAX_INFLIGHT` (default `1`), `QSIM_GPU_30Q_MIN_BILLABLE_SECONDS` (default `60`), `QSIM_GPU_30Q_BUDGET_EPOCH` | `api` | unset (`1`, `60` defaults for inflight/min-billable) | Mandatory positive spend-cap, in-flight cap, and immutable per-job rate parameters for 30q admission; missing/invalid values fail closed with HTTP 503 when `QSIM_GPU_30Q_ENABLED=1` (`GPUR-009`). |

Machine-readable symbol contracts are defined in [interfaces.json](interfaces.json) and import boundaries in [module-boundaries.json](module-boundaries.json).

## Data Model & Storage

### Persisted `job_dispatch.profile_json` (`kind = "qsim-gpu"`)
Coexists cleanly with `profile_json IS NULL` (CPU circuit jobs) and physics `version in (1, 2)` contexts (which omit `kind` and have `admission_policy_revision`/`allocation_plan_digest`):

```json
{
  "kind": "qsim-gpu",
  "version": 1,
  "tier_id": "qsim-gpu-26q-v1",
  "policy_revision": "qsim-gpu-routing-v1",
  "worker_profile": {
    "version": 1,
    "id": "qsim-gpu-26q-v1",
    "backend": "cuda",
    "image": "registry.example.invalid/wqs/worker-qsim-cuda@sha256:<64-hex>",
    "native_module": "qsimcirq.qsim_cuda",
    "native_sha256": "<64-hex>",
    "resources": {
      "infra": "k8s",
      "cpus": 2,
      "memory": 16,
      "ephemeral_storage_gb": 30,
      "use_spot": false,
      "gpus": 1,
      "accelerators": ["RTX3060", "RTX5060TI", "RTX5080"]
    },
    "isolation": {
      "address_space_bytes": null,
      "file_bytes": 12582912,
      "core_bytes": 0,
      "native_threads": 1,
      "uid": 1000
    },
    "execution": {
      "min_qubits": 26,
      "max_qubits": 26,
      "max_circuit_chars": 65536,
      "allowed_formats": ["qasm3"],
      "allowed_operations": ["basis_probabilities"],
      "max_shots": null,
      "min_free_vram_mib": 2048,
      "gpu_mode": 0,
      "max_fused_gate_size": {"basis_probabilities": 4}
    }
  },
  "admission_summary": {
    "declared_qubits": 26,
    "multi_qubit_gate_statements": 750,
    "input_format": "qasm3",
    "operation": "basis_probabilities"
  }
}
```

| Tier ID | Increment | Qubits | Allowed Formats / Ops | Max Chars | Infra Allowlist | Accelerators (`any_of`, non-V100) | Pod Limits (`k8s`) | Free VRAM Floor | `max_fused_gate_size` |
| --- | --- | --- | --- | ---: | --- | --- | --- | ---: | --- |
| `qsim-gpu-26q-v1` | Inc 1 | `26` | `qasm3` `basis_probabilities` | `65,536` | `^k8s(?:/[A-Za-z0-9_.-]+)?$` | `RTX3060`, `RTX5060TI`, `RTX5080` | 2 vCPU, 16 GB, 30 GB disk | `2,048 MiB` | `probs: 4` |
| `qsim-gpu-28q-v1` | Inc 2 | `27–28` | `qasm3` `basis_probabilities`; `qasm2`/`qasm3` `sample` (`<= 4,096` shots) | `131,072` | `^k8s(?:/[A-Za-z0-9_.-]+)?$` | `RTX5060TI`, `RTX5080` (`>= 16 GiB`) | 2 vCPU, 16 GB, 30 GB disk | `4,096 MiB` | `probs: 4`, `sample: 2` |
| `qsim-gpu-30q-v1` | Inc 2 (gated) | `29–30` | `qasm3` `basis_probabilities` | `131,072` | `^(?:k8s\|runpod)(?:/[A-Za-z0-9_.-]+)?$` | Allowlisted SM 8.0+ (default `A100-80GB`) | `>= 2` vCPU, `>= 16` GB, `30` GB disk | `12,288 MiB` | `probs: 4` |

### Additive SQLite Migrations (`qsim/store.py:init()`)
Both migrations are idempotent, additive, and backward-compatible (zero irreversible schema changes):
1. Add nullable column `gpu_telemetry_json TEXT` to `job_dispatch` via existing `PRAGMA table_info(job_dispatch)` loop. Stores validated worker GPU telemetry privately (never exposed by `store.public(row)` or `job_events` triggers).
2. Add table `gpu_spend_ledger` (used by Increment 2 30q tier), persisting immutable admission-time billing parameters so settlement never depends on mutable controller env vars across rollouts or backouts:
   ```sql
   CREATE TABLE IF NOT EXISTS gpu_spend_ledger (
       job_id TEXT PRIMARY KEY,
       tier_id TEXT NOT NULL,
       budget_epoch TEXT NOT NULL,
       reserved_cents INTEGER NOT NULL CHECK(reserved_cents > 0),
       hourly_rate_cents INTEGER NOT NULL CHECK(hourly_rate_cents > 0),
       min_billable_seconds INTEGER NOT NULL CHECK(min_billable_seconds >= 0),
       settled_cents INTEGER CHECK(settled_cents IS NULL OR settled_cents >= 0),
       created REAL NOT NULL,
       settled_at REAL
   );
   CREATE INDEX IF NOT EXISTS gpu_spend_epoch ON gpu_spend_ledger(tier_id, budget_epoch);
   ```
   Retention cleanup in `controller.tick()` retains settled `gpu_spend_ledger` rows for at least 90 days after settlement so `DELETE /api/jobs/{id}` can never refund spend budget.

## Concurrency, Ordering, and Consistency

- **Exact `api.enqueue()` ordering inside `BEGIN IMMEDIATE` (`GPUR-002`, `GPUR-008`, `GPUR-009`):**
  1. `job_idempotency` replay check (returns 202 replay with `Idempotency-Replayed: true`, 409 on hash mismatch, or 410 on deleted job — invariant across policy/image/budget changes).
  2. `release_control` maintenance hold check (HTTP 503 `Retry-After: 60` unless `user == smoke_owner`).
  3. Live tier enablement & CUDA config validation: `> 26`q on a disabled tier fails with HTTP 422; any selected GPU tier with missing/invalid `QSIM_CUDA_WORKER_IMAGE`, `QSIM_CUDA_NATIVE_SHA256`, or 30q config fails closed with HTTP 503 (`Retry-After: 60` or `300`) — never silent CPU fallback and never HTTP 500.
  4. `_reserve_gpu_spend()` (for `qsim-gpu-30q-v1`): checks `COUNT(*) WHERE tier_id='qsim-gpu-30q-v1' AND settled_cents IS NULL < max_inflight` AND `SUM(COALESCE(settled_cents, reserved_cents)) + reserve_cents <= spend_cap_cents` (HTTP 503 `Retry-After: 300` on exhaustion/saturation).
  5. Create job directory (`0o700`) and `callback-token` (`0o600`, `fsync` file + directories).
  6. `INSERT` into `jobs`, `job_idempotency`, `job_dispatch(job_id, profile_json)`, and (for 30q) `gpu_spend_ledger`.
- **Immutable rollout preservation:** `controller._execution_profile(row)` validates persisted `kind="qsim-gpu"` JSON strictly (exact key set, `type(v) is int` rejecting booleans, valid `@sha256:` image, 64-hex `native_sha256`, tier-valid `infra`, non-V100 allowlisted accelerators) without replacing persisted `image` or `native_sha256` with current controller env values.
- **Strict Managed Jobs separation & spend settlement:**
  - `controller.tick()` handles pre-launch cancellation (`status == 'CANCELLED'` and `started IS NULL` and `_unclaimed_dispatch(row)`) unconditionally *before* checking `route_managed`, settling any `gpu_spend_ledger` row (`managed_id IS NULL and intent IS NULL`) to `0` cents, unlinking `callback-token`, and setting `cleaned=1` so an unsettled in-flight slot can never leak during `QSIM_DISPATCH_MODE=legacy` backout. Unclaimed `QUEUED` GPU jobs route exclusively to `ManagedDispatcher` (never legacy `worker_pool`).
  - `controller.advance()` (legacy path) explicitly rejects `profile['backend'] == 'cuda'` with a dedicated sanitized CUDA error (`'GPU execution profile requires Managed Jobs; contact the service operator'`), settles any unlaunched `gpu_spend_ledger` row (`managed_id IS NULL`) to `0` cents, unlinks `callback-token`, and sets `cleaned=1`. `controller.cleanup_job()` similarly settles any unlaunched `gpu_spend_ledger` row (`managed_id IS NULL and launch_id IS NULL`) to `0` cents.
  - `controller._record_managed_observation()` settles `gpu_spend_ledger` atomically inside its `BEGIN IMMEDIATE` transaction when a Managed Job reaches `MANAGED_TERMINAL`: whenever `managed_id IS NOT NULL`, computes `billable_s = max(job_duration, end_at - submitted_at, min_billable_seconds)` using the row's persisted `hourly_rate_cents` and `min_billable_seconds` (`settled_cents = max(1, math.ceil((billable_s / 3600.0) * hourly_rate_cents))`), falling back to `reserved_cents` (never `0`) if timing fields are missing.
- **Non-K8s Managed Jobs retirement (`qsim-gpu-30q-v1` on cloud infra):**
  - Internal K8s GPU tiers (`infra` matching `^k8s(?:/...)?$`) use `observability.collect_managed()` to confirm Kubernetes pod allocation (`gpus == 1`, image digest, `pod_uid`, `hostname`, `runtime_digest`) and absence after `terminal_at` before setting `retired_at` and `cleaned=1`.
  - Non-K8s 30q cloud jobs (`infra` matching `^runpod(?:/...)?$`) have no local K8s pod in `QSIM_WORKER_NAMESPACE`; `observability._reconcile_non_k8s_retirement()` confirms BOTH the terminal Managed Jobs row (`managed_status in MANAGED_TERMINAL`) AND zero matching active SkyPilot clusters/allocations for `cluster_name(managed_name, managed_id)` via `sky.get(sky.status(all_users=True))` after `terminal_at`, persisting a cloud allocation record (`allocation_kind="cloud_managed"`, `provider` e.g. `"runpod"`, `cluster`, `worker_image`, `gpus: 1`, `observed_at`, `retired_at`) before unlinking `callback-token` and setting `cleaned=1`. `qsim/release_probe.py` and `tools/cd/release.py:verify_managed_receipt()` apply this non-K8s cloud verification branch strictly to non-K8s `qsim-gpu-30q-v1` jobs while retaining mandatory K8s `pod_uid`/`hostname`/`runtime_digest` checks for all `k8s` tiers.
- **No active-job deadline (`GPUR-006`):** Neither `worker.remote()` nor `controller.reconcile_managed()` imposes a wall-clock or CPU-time timeout on active GPU simulations.

## Failure Modes & Recovery

| Failure Mode | Detection Point | System Behavior & Recovery |
| --- | --- | --- |
| Uncertain/malformed `<= 26`q QASM, unknown multi-qubit gate, unterminated comment/string | `api.py` (`classify_qasm`) | Safely defaults to CPU (`GPUR-001`); no spurious GPU dispatch. |
| Client attempts to override backend, image, or GPU | `models.py` (`extra="forbid"`) | Synchronous HTTP 422 before queueing (`GPUR-002`). |
| `circuit > 65,536` on `<= 26`q or non-`qsim`; `> 131,072`; unsupported `> 26`q op/shots/width/header; disabled tier | `models.py` / `api.enqueue()` | Synchronous HTTP 422 before queueing; no DB row or token created (`GPUR-008`, `GPUR-009`). |
| Missing/invalid CUDA image/SHA config while GPU routing enabled; 30q cap/in-flight saturated or misconfigured | `api.enqueue()` (`BEGIN IMMEDIATE`) | Fail closed with HTTP 503 (`Retry-After: 60` or `300`); never silently fall back to CPU or raise 500 (`GPUR-006`, `GPUR-009`). |
| Unilateral/mismatched `QSIM_EXECUTION_CONTEXT`, tampered `/opt/qsim/qsim/*.py`, or wrong `qsim_cuda` path/SHA-256 | `worker.remote()` / `simulate_qsim_gpu()` | Emits allowlisted `FAILED` (`execution_policy_mismatch: ...`); exits 1; zero CPU fallback (`GPUR-003`, `GPUR-006`). |
| `libcuda.so.1` missing, `cuInit != 0`, `cuDeviceGetCount != 1`, V100/SM `< 8.0`, or free VRAM `< tier floor` (`2/4/12 GiB`) | `simulate_qsim_gpu()` preflight | Emits allowlisted `FAILED` (`resource_limit` / `execution_failed`) with optional validated partial VRAM telemetry; zero CPU fallback (`GPUR-006`). |
| `qsim_cuda` runtime / `cuCtxSynchronize()` error, OOM, or malformed child output (`> 12 MiB` / symlink) | `simulate_qsim_gpu()` / `worker.remote()` | Outer worker posts allowlisted sanitized `FAILED`; zero CPU fallback (`GPUR-006`). |
| Worker submits `telemetry` on `RUNNING`/non-GPU job, missing/invalid GPU telemetry, unallowlisted `FAILED` error, or ZIP-bomb/shape-mismatched NPZ | `api.complete()` | Rejects callback with HTTP 422; committed terminal states remain immutable; controller reconciles terminal failure (`GPUR-003`, `GPUR-010`). |
| SkyPilot capacity unavailable (`FAILED_NO_RESOURCE`) or transient launch failure | `controller.reconcile_managed()` | Preserves immutable `profile_json` (never downgrades to CPU); records terminal status, settles 30q ledger (`>= min_billable_seconds` or `reserved_cents` if launched), waits for retirement (`GPUR-002`, `GPUR-004`). |
| User cancels in-flight or pre-launch GPU job | `api.cancel()` -> `controller` | Pre-launch cancel (`managed_id IS NULL, intent IS NULL`) settles 30q ledger to `0` and marks `cleaned=1`; in-flight cancel cancels only owned `managed_id`, settles actual/min duration on terminal state, and waits for confirmed retirement (`GPUR-012`). |

## Security Model

- **Zero caller code & strict schema:** QASM inputs remain pure data; `ConfigDict(extra="forbid", strict=True)` rejects all unknown fields. Clients have zero control over image digests, accelerators, SkyPilot infra, or resource bounds (`GPUR-002`).
- **API solver isolation (`GPUR-003`):** `qsim/gpu_routing.py` uses stdlib only. `tools/cd/image_smoke.py` enforces `not {'cirq', 'qsimcirq', 'clifft', 'qiskit_aer'} & sys.modules.keys()` in the built `api` image on every CI run.
- **Worker & child containment (`GPUR-005`):**
  - Kubernetes `pod_config` (all K8s GPU tiers): `set_pod_resource_limits: True`, `automountServiceAccountToken: False`, 2 vCPUs, 16 GB RAM, 30 GB `ephemeral-storage`, `imagePullPolicy: IfNotPresent`.
  - Non-root execution & `sudo` env allowlist: `/usr/bin/sudo -n -H -u qsim --preserve-env=QSIM_JOB_URL,QSIM_JOB_TOKEN,QSIM_EXECUTION_CONTEXT,OPENBLAS_NUM_THREADS,OMP_NUM_THREADS,CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH /opt/qsim-venv/bin/python -m qsim.worker`.
  - Secret isolation: `QSIM_JOB_TOKEN` is removed from `task['envs']` before YAML serialization and delivered solely via `sky jobs launch --secret QSIM_JOB_TOKEN`. `worker.remote()` reads `QSIM_JOB_TOKEN` into a local variable and immediately calls `os.environ.pop("QSIM_JOB_TOKEN", None)`; child env forwards only `PATH=/usr/bin:/bin`, `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, `CUDA_VISIBLE_DEVICES`, and `LD_LIBRARY_PATH`; child runs with `stdin/stdout/stderr=subprocess.DEVNULL`.
  - Bidirectional context check: in `worker.remote()`, if either `QSIM_EXECUTION_CONTEXT` env or API `execution_context` is present, both must be present, canonically equal, and valid (`physics` or `qsim-gpu`), failing closed otherwise.
  - Exact `worker.simulate()` rlimit ordering: (1) unconditionally set `RLIMIT_FSIZE = 12 MiB` and `RLIMIT_CORE = 0` -> (2) verify `source` is a non-symlink regular file `<= 16 MiB` -> (3) parse JSON -> (4) omit `RLIMIT_AS` *only* when `validate_gpu_execution_context(context, request)` succeeds with `backend == "cuda"` and `address_space_bytes is None` -> (5) enforce `RLIMIT_AS = 3 GiB` on all CPU and physics children.
  - Native module & device checks: verify `Path(native.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())`, exact `native_sha256`, `cuDeviceGetCount() == 1`, `compute_capability >= (8, 0)`, and non-V100 device name.
- **Placement & cluster policy (`GPUR-004`):** Uses unordered `any_of` specs containing only tier-eligible non-V100 GPUs; zero hostnames, IPs, pods, node affinities, or GPU UUIDs in task specs. `qsim/held_cuda.py` removes `V100`; `deploy/Dockerfile` drops `70-real` and verifies `! grep -q 'sm_70\b'`.
- **Privacy & redaction (`GPUR-010`):** Private operator metadata stays in SQLite (`job_dispatch`, `managed_allocations`) and private CD `state_dir`. Public API (`jobs.summary`, `jobs.error`, `/api/capabilities`), Git, and uploaded `release-receipt.json` exclude hostnames, private IPs, registry URLs, node names, GPU UUIDs, PCI bus addresses, credentials, and raw receipts.

## Observability

Existing `observability.py` (`collect_managed()`) and `managed_evidence.py` already record Kubernetes pod allocation (`pod_uid`, `hostname`, `cluster`, `worker_image`, `runtime_digest`, `cpus`, `memory_bytes`, `storage_bytes`, `gpus`, `observed_at`) and retirement (`retired_at`) with zero RBAC changes. For non-K8s 30q cloud jobs, `observability._reconcile_non_k8s_retirement()` writes a cloud allocation record (`allocation_kind="cloud_managed"`, `provider`, `cluster`, `worker_image`, `gpus: 1`, `observed_at`, `retired_at`) after confirming terminal Managed Jobs status plus zero active clusters via `sky.get(sky.status(all_users=True))` before setting `cleaned=1`.

Additional signals captured strictly in private operator storage (`GPUR-010`):
- **`job_dispatch.profile_json`:** Persisted tier ID, immutable worker image digest, expected `native_sha256`, unordered accelerator allowlist, and resource bounds (hashed as `context_sha256` in receipts).
- **`job_dispatch.gpu_telemetry_json`:** Validated worker-reported JSON (`<= 4,096` bytes, strict non-bool scalar types): `tier_id`, `native_module`, `native_sha256`, sanitized `accelerator_model` (`^[A-Za-z0-9 _./+-]{1,128}$`, excluding `V100`, `GPU-` UUIDs, and PCI bus addresses), `compute_capability` (`>= 8.0` on `SUCCEEDED`), `vram_total_mib`, `vram_free_before_mib`, `vram_free_after_mib`, `rss_peak_kib`, `compile_seconds`, `execution_seconds`, `elapsed_seconds`. (Production execution uses `libcuda.so.1` `cuMemGetInfo_v2` rather than `CUPTI_MEMORY2`, avoiding the RTX 5060 Ti `CUPTI_ERROR_INVALID_DEVICE` failure documented in discovery while keeping `wqs_vram.so` packaged for Increment 2's 20-pair confirmation study.)
- **`job_dispatch.managed_timing_json` & `managed_allocations`:** SkyPilot `managed_id`, `submitted_at`, `start_at`, `end_at`, `job_duration`, `managed_status`, `allocation_json` (`gpus == 1`), and `retired_at`.
- **Acceptance receipts (`schema: 4`):** Unify CPU (`gpus == 0`) and GPU (`gpus == 1`) cells with `api_timings`, `native_times`, `gpu_telemetry`, `context_sha256`, `result_sha256`, `mathematics_verified`, and `retired_at` in private `state_dir/acceptance-<sha>.json`, while emitting only sanitized counts/status to `release-receipt.json`.

## Rollout Plan

### CI Packaging & `WQS_DOCKER_PARENT_SHA256` Coordination (OPEN-002 Resolution)
1. **Unconditional 4-target CI (`tools/ci/check-release.sh`, `tools/ci/image_artifacts.py`, `.github/workflows/ci.yml`):**
   - Remove the `WQS_HELD_GPU_CANARY` conditional in `check-release.sh`; unconditionally build `worker-qsim-cuda` (`--platform linux/amd64 --provenance=false`), run `qualify.py --check-package`, run `qsim.worker._runtime_policy()` + verify `/opt/josim/share/physics-policy.json` and `/opt/qsim/qsim/*.py` are non-writable by UID 1000 (`--network none --user 1000:1000`), run `uv pip check`, and capture `native_sha256` into `worker-qsim-cuda.json`.
   - `worker-qsim-cuda` reuses the already-built `worker-base` layer cache from `worker` (~10–14 min incremental compile/save -> ~22–32 min total across all 4 targets; ~6.0 GB bundle vs 24 GiB `MAX_BYTES`), fitting inside the existing 45-minute hosted and 45-minute local Docker CI timeouts while keeping `CMAKE_BUILD_PARALLEL_LEVEL=2`.
   - **Two-step local Docker CI transition matching `4cda4aa`:**
     - **(a) Increment 1 PR:** Ships `check-release.sh`, `image_artifacts.py` (unconditional 4-target across `capture()`, `fetch()`, and `verify_parent()` with explicit `producer` field compatibility so `fetch()`'s exact `INVENTORY == receipt` check passes), and `.github/workflows/ci.yml` (removing `WQS_HELD_GPU_CANARY` while keeping the optional `cuda` dispatch input backward-compatible). Because `ci.yml` changes relative to `WQS_DOCKER_PARENT_SHA256`, PR CI and the initial `main` push deterministically run GitHub-hosted `worker-image` to produce the verified 4-target `wqs-release-<sha>` bundle for Increment 1 live CD.
     - **(b) Post-merge local Docker CI reactivation (bounded follow-up):** Sync `codex/wqs-image-dispatch-v1` with the updated `image_artifacts.py`, merge a scoped follow-up PR bumping hardcoded `PIN` in `.github/workflows/ci.yml` and `tests/test_ci_image.py`, and atomically refresh both `WQS_DOCKER_DISPATCH_SHA` and `WQS_DOCKER_PARENT_SHA256`.
   - Branch protection on `main` requires only `"CI result and path"`, so `.github/workflows/qsim-cuda-package.yml` remains an advisory path-filtered PR precheck.

### CD Promotion & Live Public-API Acceptance (`GPUR-011`, `GPUR-012`)
1. `tools/cd/release.py:SMOKE_CASES` remains the existing 21 CPU/physics cases (preserving historical `schema in (2, 3)` acceptance readback) alongside a distinct `GPU_CASES` set for `schema == 4`. `tests/test_cd_acceptance.py:test_packaged_release_physics_cases` filters by `name in release.PHYSICS_CASES` (not `name not in release.CIRCUIT_CASES`) so `tests/check_worker_image.sh` executes only the 13 physics cases inside the CPU `worker` image.
2. `Deployer.deploy()` unconditionally validates all 4 targets (`validate_bundle(root, sha, cuda_canary=True)`) independent of `WQS_HELD_GPU_CANARY`/`cuda_preflight` (decoupling 4-target promotion from legacy `held_cuda` preflight gating), requiring 64-hex `native_sha256` on `worker-qsim-cuda.json`.
3. `Deployer.capture()` records all `QSIM_CUDA_*` and `QSIM_GPU_*` env vars on `api` and `controller` alongside existing role images and `QSIM_WORKER_IMAGE` / `QSIM_PHYSICS_ENABLED` / `QSIM_DISPATCH_MODE`.
4. `Deployer.publish()` loads, verifies content/config digests, and pushes all 4 targets by immutable `@sha256:` digest.
5. Under the existing `state_dir/lock`, release hold, drain (`pending == 0`), and fresh encrypted backup (`verify_creation`), `Deployer.apply(self, role, images, sha, *, cuda_native_sha=None)` (and `rehearse_dispatch_backout()`, forwarding `cuda_native_sha`) propagates `QSIM_WORKER_IMAGE`, `QSIM_CUDA_WORKER_IMAGE`, `QSIM_CUDA_NATIVE_SHA256`, and `QSIM_GPU_ROUTING_ENABLED=1` (on `api`) across deployments (`controller`, `observer`, `admin`, `api`).
6. `tools/cd/acceptance.py` verifies all 4 deployments/env vars, submits the 21 existing CPU/physics cases PLUS the live public-API GPU case `qsim_qasm3_26q_gpu_probability` (QASM3 26q depth-60, 750 `cx` gates, 64 bitstrings verified against `qsim/cuda_release_reference.json` within `atol=1e-3, rtol=3e-3` on `2^26 * p` and `2e-6 + 2e-4 * |ref|` raw), asserts public `GET /api/jobs/{id}` response redaction (zero private telemetry/infra fields), and invokes `qsim.release_probe --native --worker-image ... --cuda-worker-image ... --cuda-native-sha ...`.
7. `Deployer.deploy()` (including same-SHA idempotency replay) and `release.verify_acceptance(..., require_gpu=True)` enforce `schema == 4`, matching `cuda_worker_image` and `cuda_native_sha`, `gpu_cells == ["qsim_qasm3_26q_gpu_probability"]` (or Increment 2 active cells), `gpus == 0` on every CPU/physics case, `gpus == 1` + `worker-qsim-cuda` digest + `native_sha256` + `qsimcirq.qsim_cuda` + verified retirement (`memory >= 16 GB`, `storage >= 30 GB`, `pod_uid`/`hostname`/`runtime_digest` on `k8s` tiers; `allocation_kind == "cloud_managed"` on non-K8s 30q cloud jobs) on every GPU case, and `cleaned == True` before reopening public admission (`control('open', sha)`). `publish_version()` calls `verify_acceptance(..., require_physics=False, require_gpu=False)` to preserve historical schema 1–3 readback and explicitly handles `schema == 4` in published release notes (never emitting the historical circuit-only fallback message for `schema == 4`).

### Increment 2 Staged Rollout
1. **Gate 1 (Increment 1 live acceptance):** Complete Increment 1 release acceptance and verified `schema: 4` receipt first.
2. **Gate 2 (28q internal tier):** Run the 20-pair `CUPTI_MEMORY2` (`wqs_vram.so`) traced confirmation on internal `>= 16 GiB` GPUs for 28q probabilities and 28q 4,096-shot sampling; freeze 28q acceptance references; enable `QSIM_GPU_28Q_ENABLED=1` under a fresh held-release acceptance including the 28q cells (`GPUR-008`).
3. **Gate 3 (30q gated tier):** Remains `QSIM_GPU_30Q_ENABLED=0` by default. Activate only when an operator explicitly sets all 30q env vars + positive spend cap + `QSIM_GPU_30Q_MAX_INFLIGHT` and completes SM 8.0 `cuobjdump` verification, spend-cap/in-flight fail-closed tests, non-K8s retirement test, and live exact-image acceptance (`GPUR-009`).

### Backout Procedure (`GPUR-012`)
1. Acquire `state_dir/lock` and preserve failed/active deployment and acceptance receipts per `docs/cd-recovery.md`.
2. Halt new GPU admission immediately by setting `QSIM_GPU_ROUTING_ENABLED=0` on `api` (or `QSIM_GPU_30Q_ENABLED=0` / `QSIM_GPU_28Q_ENABLED=0` for tier-scoped backout). Never mutate `profile_json` on already-admitted jobs or downgrade them to CPU.
3. Reconcile in-flight owned jobs: wait for completion or cancel only owned smoke/release jobs via `POST /api/jobs/{id}/cancel`; let `controller` cancel only their owned `managed_id`s, settle `gpu_spend_ledger` rows from their immutable persisted rates, and verify retirement until `pending == 0`.
4. Restore prior verified CPU routing, env vars (captured in `receipt['previous']`), and image digests, verify all 4 deployments and zero pending jobs, and reopen admission only after confirmation.

## Alternatives Considered

| Choice | Rejected Alternative | Tradeoff / Why Rejected |
| --- | --- | --- |
| Single `worker-qsim-cuda` image (`CUDAARCHS="80-real;86-real;120-real"`, dropping `70-real`) | Separate `worker-qsim-cuda-a100` target for Increment 2 30q | Separate target adds a ~2.3 GB 5th bundle tarball, 3–5 min extra `docker save`/load/push overhead, and duplicate CD/env plumbing for a ~1–2 MiB cubin difference. Replacing excluded `70-real` with `80-real` keeps 3 SM targets (~0 build/size overhead) and reinforces V100 exclusion at compile time. |
| Single-pass pure-Python QASM lexer/classifier in `qsim/gpu_routing.py` + worker native re-verification | Install `cirq`/`qsimcirq` in `api` OR pre-strip comments via `re.sub` | Installing `cirq` violates `GPUR-003` and `image_smoke.py`; `re.sub` comment stripping corrupts strings containing `//` or `/*` and risks parser differentials. A single-pass non-backtracking scanner defaults uncertain `<= 26`q inputs safely to CPU while the worker child independently verifies full Cirq expansion and exact qubit count equality. |
| Unified public-API GPU acceptance in `tools/cd/acceptance.py` (`schema: 4`) | Keep `qsim/held_cuda.py` as the sole production GPU acceptance path | `held_cuda.py` bypasses `api.py`, `models.py`, `gpu_routing.py`, `store.py`, and `controller.py` dispatch, leaving the actual public routing path unverified on live releases (`GPUR-012`). |
| Dedicated private `Completion.telemetry` -> `job_dispatch.gpu_telemetry_json` | Embed VRAM/device/native-SHA telemetry inside public `jobs.summary` | Leaks internal accelerator models and infrastructure details into public HTTP responses and SSE events (`GPUR-010`, `PHY-020`). |

## Open Design Questions

None blocking Increment 1 or Increment 2 implementation (`OPEN-001`, `OPEN-002`, and branch protection verification are resolved). Post-merge local Docker CI reactivation is tracked explicitly in the Rollout Plan (sync `codex/wqs-image-dispatch-v1`, bump `PIN`, refresh `WQS_DOCKER_DISPATCH_SHA` and `WQS_DOCKER_PARENT_SHA256`).

## Simplicity Budget

- **Maximum new production modules:** `1` (`qsim/gpu_routing.py`). All other changes are absorbed into existing modules (`qsim/{models,settings,api,store,controller,worker,qasm_adapter,held_cuda,qsim_cuda_canary,observability,release_probe}.py`, `deploy/Dockerfile`, `tools/ci/{check-release.sh,image_artifacts.py}`, `tools/cd/{release,acceptance,image_smoke}.py`, `.github/workflows/ci.yml`).
- **Maximum new public HTTP endpoints / external dependencies:** `0` new HTTP routes; `0` new Python or OS dependencies (uses stdlib `ctypes` against runtime-injected `libcuda.so.1` and existing `qsimcirq`/`cirq`/`numpy`/`pydantic`).
- **Smaller-change alternative evaluated:** Keeping GPU execution restricted to the private `held_cuda.py` canary (0 public routing changes) was evaluated and rejected because Gate 1/2 approved public transparent speedup for qualifying 26q workloads and >26q capacity.

## Rejected Abstractions

- **Generic multi-engine GPU router / plugin registry:** Rejected; discovery closed `scqubits`, `lindblad`, `josim`, `aer`, and `clifft` as CPU-only.
- **Persistent GPU worker pool (`worker_pool` GPU reuse):** Rejected; Managed Jobs provides clean per-job isolation, accounting, and guaranteed teardown without idle GPU lockup.
- **Client-selectable backend/device/tier request parameters:** Rejected; violates `GPUR-002` and `PHY-020`.
- **External billing/quota microservice for 30q spend cap:** Rejected; an atomic SQLite `gpu_spend_ledger` table with persisted per-job rates inside the existing `BEGIN IMMEDIATE` transaction is crash-safe and requires zero new infrastructure.

## Verification Strategy

| Requirement | Verification Method | Evidence / Target Tests |
| --- | --- | --- |
| `GPUR-001` | Offline unit & API boundary tests + live Inc 1 acceptance | `tests/test_gpu_routing.py`: 24q, 26q depth-20 (250 2q -> CPU), 26q 1q-only (0 2q -> CPU), 26q depth-60 (750 2q -> GPU), self-operand `cx q[0],q[0]` (-> CPU), unknown multi-qubit gate / `^` / non-allowlisted `include` / binding mismatch / unterminated `/*` or `"` / deeply nested braces (-> CPU, linear latency on adversarial 131 KB inputs), `qasm2`, `<= 26`q `sample`, `clifft`/`aer`/`physics` (-> CPU). Live Inc 1 CPU+GPU split. |
| `GPUR-002` | Offline SQLite/API transactional tests | Exact `BEGIN IMMEDIATE` order; atomic `profile_json` write; `Idempotency-Key` replay invariance after toggling `QSIM_GPU_ROUTING_ENABLED`, changing `QSIM_CUDA_WORKER_IMAGE`, or exhausting 30q budget; retry profile preservation in `controller._execution_profile()`; HTTP 422 on unknown/override fields across `/api/jobs*`. |
| `GPUR-003` | CI container smoke + worker negative tests | `tools/cd/image_smoke.py` asserting zero `cirq`/`qsimcirq`/`clifft`/`qiskit_aer` imports in `api`; worker tests rejecting unilateral/mismatched `QSIM_EXECUTION_CONTEXT`, altered `/opt/qsim/qsim/*.py`, non-`sys.prefix` or mismatched `native_sha256`, width spoofing (`len(qubits) != declared_qubits`), `custom_gates` on 26q, or over-budget expansion before CUDA execution. |
| `GPUR-004` | Controller unit tests + live allocation receipts | Task YAML serialization tests asserting unordered `any_of` without `V100` across all tiers and `held_cuda.py`, `^k8s(?:/...)?$` enforcement on 26q/28q, zero `nodeName`/`nodeSelector`/`affinity`/UUID pins, and legacy `advance()` CUDA refusal + 0-cent ledger cleanup. |
| `GPUR-005` | Task YAML, child `getrlimit`, and live pod checks | Rendered `pod_config` tests (`set_pod_resource_limits: True`, 2 vCPU, 16 GB, 30 GB disk, `automountServiceAccountToken: False`, `sudo --preserve-env=...,CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH`, `--secret QSIM_JOB_TOKEN` absent from YAML); `worker.remote()` `QSIM_JOB_TOKEN` pop + `DEVNULL` streams + bounded `_read_gpu_circuit_payload`; `worker.simulate()` exact rlimit ordering (omitted `RLIMIT_AS` only on validated CUDA, `3 GiB` on CPU/invalid, `12 MiB` `RLIMIT_FSIZE`, `0` `RLIMIT_CORE`, UID 1000, scrubbed child env). |
| `GPUR-006` | Fault-injection unit tests + code inspection | Mocked `libcuda.so.1` tests for missing library, `cuInit != 0`, `cuDeviceGetCount != 1`, V100/SM `< 8.0`, free VRAM `< 2/4/12 GiB`, wrong `qsim_cuda` module, and `cuCtxSynchronize != 0` proving allowlisted `FAILED` with zero CPU fallback; API HTTP 503 on misconfigured CUDA image/SHA; inspection confirming no active-job timeout. |
| `GPUR-007` | Offline parity tests + live acceptance math checks | Big/little bit order, QASM3 bindings, `allow_pickle=False` NPZ schema parity; callback pre-load ZIP-bomb (`> 2 MiB` uncompressed), encrypted ZIP, dtype/shape, and summary-agreement negative tests; live acceptance verifying `qsim_qasm3_26q_gpu_probability` against `qsim/cuda_release_reference.json` (`atol=1e-3, rtol=3e-3` on `2^26 * p`, `2e-6 + 2e-4 * |ref|` raw) and Inc 2 28q/30q references (5-pp 99% simultaneous CI on sampling). |
| `GPUR-008` | Pre-release 20-pair traced study + API/worker tests + live Inc 2 acceptance | 20-pair `wqs_vram.so` (`CUPTI_MEMORY2`) confirmation on internal `>= 16 GiB` GPU; API tests for `65,536` vs `131,072` char caps, header/include/`^`/classical-bit checks, `shots=4096` pass vs `4097` -> 422, `qasm2` `basis_probabilities` 28q -> 422, non-`qsim` >26q -> 422; live exact-image 28q acceptance. |
| `GPUR-009` | API/SQLite quota tests + `cuobjdump` + gated live acceptance | Default disabled (`max_qubits <= 28`, 29–30q -> 422); enabled with missing/invalid config, saturated `QSIM_GPU_30Q_MAX_INFLIGHT`, or exhausted `gpu_spend_ledger` -> HTTP 503 (`Retry-After: 300`); immutable per-job rate settlement (`min_billable_seconds`, missing timing -> `reserved_cents`, pre-launch cancel -> `0`); non-K8s cloud retirement verification; `29–30`q `sample` -> 422; `> 30`q -> 422; `cuobjdump` `sm_80` present and `sm_70` absent. |
| `GPUR-010` | Callback, probe, and receipt redaction tests | Reject `telemetry` on `RUNNING`/non-GPU jobs (422); reject bools/UUIDs/PCI addresses/SM `< 8.0` in telemetry; verify `job_dispatch.gpu_telemetry_json` persistence after terminal guard; verify `GET /api/jobs/{id}` (including live acceptance redaction check), SSE, `/api/capabilities`, public errors, and `release-receipt.json` exclude private telemetry and infra fields. |
| `GPUR-011` | CI run & `tools/cd/release.py` unit tests | Unconditional 4-target `check-release.sh` (`--check-package`, UID-1000 `_runtime_policy()` + non-writable policy check, `cuobjdump` `sm_80`/`sm_86`/`sm_120` & `!sm_70`, `uv pip check`, `native_sha256`); same-PR `ci.yml` + `image_artifacts.py` transition; `release.py` tests for 4-target validation, `capture()` of all `QSIM_CUDA_*`/`QSIM_GPU_*` env vars, digest publication, and env propagation. |
| `GPUR-012` | CD acceptance/probe tests + live release acceptance | `tests/test_cd_release.py` and `tests/test_cd_acceptance.py` covering `schema: 4` CPU (`gpus == 0`) + GPU (`gpus == 1`) matrix, `deploy()` same-SHA `schema: 4` replay checks, negative rejections (wrong digest, `gpus != 1`, missing telemetry, leaked public field, unretired pod, missing backup), and rehearsed non-mutating backout; live Inc 1 release acceptance receipt. |
