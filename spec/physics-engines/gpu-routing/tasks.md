# Implementation Task Plan: Production GPU Routing for qsim

**Status:** Drafted for Gate 4 review. Gates 0–3 (`context.md`, `requirements.md`, `design.md`, `interfaces.json`, `module-boundaries.json`) approved by user on 2026-12-27 (baseline `4cda4aa`).
**Phase Boundary:** **Increment 1 (`GPUR-T01`–`GPUR-T05`) executes and ships first.** **Increment 2 (`GPUR-T06`–`GPUR-T08`) is strictly gated on Increment 1 live held-release acceptance (`GPUR-T05`)** and on the 20-pair `CUPTI_MEMORY2`-traced 28q confirmation (`GPUR-T06`) before any `>26`q code or tier activation ships.

## Task Graph Overview (short)

```mermaid
flowchart LR
  subgraph Inc1["Increment 1: 26q Internal GPU Routing & Unconditional 4-Target CI/CD"]
    T01["GPUR-T01: gpu_routing, settings, store"]
    T02["GPUR-T02: models & api admission/callback"]
    T03["GPUR-T03: controller, worker & canary cleanup"]
    T04["GPUR-T04: Dockerfile, 4-target CI & schema-4 CD"]
    T05["GPUR-T05: Inc 1 verify, merge & live acceptance"]
    T01 --> T02
    T01 --> T03
    T02 --> T04
    T03 --> T04
    T04 --> T05
  end
  subgraph Inc2["Increment 2: 28q Internal & Gated 30q Tiers"]
    T06["GPUR-T06: 20-pair traced 28q confirmation"]
    T07["GPUR-T07: >26q admission, spend ledger & cloud retire"]
    T08["GPUR-T08: Inc 2 acceptance & staged rollout"]
    T06 --> T07
    T07 --> T08
  end
  T05 --> T06
```

- **Parallel vs. serial lanes:** After `GPUR-T01` freezes `qsim/gpu_routing.py`, `GPUR-T02` (API/models) and `GPUR-T03` (controller/worker/canaries) have disjoint write leases and share only the frozen `qsim/gpu_routing.py` + [interfaces.json](interfaces.json) contract; they may run in parallel in isolated checkouts or sequentially as one coherent executor batch on a single checkout. File-editing tasks execute sequentially on a single working tree unless isolated in separate worktrees.
- **Coherent executor batches:**
  - *Batch 1A (Increment 1 runtime):* `GPUR-T01` -> `GPUR-T02` + `GPUR-T03` -> `GPUR-T04` (lands in one cohesive Increment 1 PR verified by `GPUR-T05`).
  - *Batch 1B (Increment 1 release gate):* `GPUR-T05` (offline + Docker verification, PR merge, `PIN`/`WQS_DOCKER_PARENT_SHA256` refresh, held-release live acceptance).
  - *Batch 2A (Increment 2 evidence gate):* `GPUR-T06` (20-pair `CUPTI_MEMORY2`-traced 28q confirmation + frozen reference).
  - *Batch 2B (Increment 2 runtime & rollout):* `GPUR-T07` -> `GPUR-T08` (lands in Increment 2 PR and staged 28q / optional gated 30q release).

## Tasks (the full list)

### Shared Verification Commands

Defined once and referenced by tasks below:
- **Targeted pytest (`fast`/`task`):** `uv run --frozen --extra worker --extra controller --extra backup pytest -q <tests...>`
- **Full host CI (`task`/`deep`):** `bash tools/ci/check.sh` (verifies `uv lock --check`, `deploy/api` lock, `uv pip check`, backup-extra isolation, full pytest suite, and `node --test tests/test_admin_console.cjs`).
- **4-target image CI (`deep`):** `bash tools/ci/check-release.sh` (builds and verifies `api`, `controller`, `worker`, and `worker-qsim-cuda` on `linux/amd64`).

---

### Increment 1: 26q Internal GPU Routing, Packaging & Live Acceptance (`GPUR-T01`–`GPUR-T05`)

#### GPUR-T01: Implement pure-Python QASM classifier, tier policy, settings, and additive store migrations

- **Goal:** Build the sole new production module (`qsim/gpu_routing.py`), add server-side CUDA/tier configuration and live `qsim_max_qubits()` gating in `qsim/settings.py`, and add idempotent additive SQLite migrations (`job_dispatch.gpu_telemetry_json` and `gpu_spend_ledger`) in `qsim/store.py`.
- **Dependencies:** None (Gate 4 approval).
- **Requirements:** `GPUR-001`, `GPUR-002`, `GPUR-003`, `GPUR-004`, `GPUR-006`, `GPUR-008`, `GPUR-009`, `GPUR-010`.
- **Recommended Mode:** `executor`.
- **Risk:** High — Pure-Python lexer/parser edge cases (comments, strings, iterative nesting, multi-qubit operand resolution) govern routing safety, and `qsim/gpu_routing.py` must remain strictly stdlib-only across `api`, `controller`, and `worker` images.
- **Files/areas expected to change:** `qsim/gpu_routing.py` (new), `qsim/settings.py`, `qsim/store.py`, `tests/test_gpu_routing.py` (new).
- **Steps:**
  1. Create stdlib-only `qsim/gpu_routing.py` obeying [module-boundaries.json](module-boundaries.json) (allowed imports: `collections.abc`, `dataclasses`, `hashlib`, `json`, `math`, `re`, `typing`; zero simulator, `numpy`, `sky`, `sqlite3`, or `os` imports):
     - Implement single-pass non-backtracking `_tokenize_qasm(source)` with zero `re.sub` comment pre-stripping (`source.find('\n')` for `//`, `source.find('*/')` for `/*`, same-line `"` string scanning, iterative `{}`/`()` depth counters capped at `<= 32`; unterminated comments/strings or depth errors set `uncertain=True`; `^` sets `has_disallowed_control_or_nonunitary=True`).
     - Implement `classify_qasm(source, input_format) -> QasmClassification` validating `OPENQASM` header (`"2.0"`/`"3.0"`), strict `include` allowlist (`{"qelib1.inc", "stdgates.inc"}`), `input` types (`float[32|64]`, `angle[32|64]`), register declarations matching `qsim/qasm_adapter.py:_preflight` (`1..1024`, no duplicates), custom `gate`/`opaque` detection (iteratively balanced body skip), disallowed constructs (`measure`, `reset`, `if`, `else`, `for`, `while`, `switch`, `def`, `cal`, `defcal`, `extern`, `delay`, `box`, `let`, `@`), and distinct-qubit multi-qubit gate statement counting strictly against `STD_MULTI_QUBIT_GATES` (unknown multi-qubit gate, broadcast register, self-operand `cx q[0],q[0]`, or bad index -> `uncertain=True` / not counted).
     - Export certified constants (`INTERNAL_26Q_ACCELERATORS = ('RTX3060', 'RTX5060TI', 'RTX5080')`, `INTERNAL_28Q_ACCELERATORS = ('RTX5060TI', 'RTX5080')`, `DEFAULT_30Q_ACCELERATORS = ('A100-80GB',)`, `GPU_ROUTING_POLICY_REVISION = 'qsim-gpu-routing-v1'`, `STD_MULTI_QUBIT_GATES`, fixed sanitized `GPU_CIRCUIT_ERRORS`), `GpuTierSpec` definitions (`qsim-gpu-26q-v1`, `qsim-gpu-28q-v1`, `qsim-gpu-30q-v1`, excluding `V100` everywhere), `select_qsim_tier()`, `make_gpu_execution_context()`, `validate_gpu_execution_context()` (exact key sets, `type(v) is int` rejecting booleans, `@sha256:` image, 64-hex `native_sha256`, tier-valid `infra`, non-V100 allowlisted accelerators, `address_space_bytes is None`), `validate_gpu_telemetry()` (`<= 4,096` bytes JSON, non-bool scalars, sanitized `accelerator_model` rejecting `V100`/`GPU-` UUIDs/PCI bus addresses, `compute_capability >= 8.0` when `require_complete=True`), and `is_gpu_circuit_context()`.
  2. Extend `qsim/settings.py` with `CUDA_WORKER_IMAGE`, `CUDA_NATIVE_SHA256`, `gpu_routing_config()`, and `qsim_max_qubits()` (both reading `os.environ` dynamically) gating `28` on valid `QSIM_GPU_28Q_ENABLED` + valid CUDA image/SHA and `30` only when 28q is valid AND `QSIM_GPU_30Q_ENABLED=1` + valid `QSIM_GPU_30Q_INFRA` (`^(?:k8s|runpod)(?:/[A-Za-z0-9_.-]+)?$`), non-V100 accelerators, positive rate/reserve/cap/in-flight, and non-negative min-billable seconds (defaults to `26`).
  3. Extend `qsim/store.py:init()` with idempotent additive migrations: nullable `job_dispatch.gpu_telemetry_json TEXT` (excluded from `store.public()` and `job_events`) and `gpu_spend_ledger` table (`job_id`, `tier_id`, `budget_epoch`, `reserved_cents > 0`, `hourly_rate_cents > 0`, `min_billable_seconds >= 0`, `settled_cents`, `created`, `settled_at`, plus `gpu_spend_epoch` index).
  4. Write `tests/test_gpu_routing.py` covering the full classifier boundary matrix (24q, 26q depth-20 250 2q -> CPU, 26q 1q-only -> CPU, 26q depth-60 750 2q -> GPU, `cx q[0],q[0]` -> CPU, custom gate / unknown multi-qubit gate / `^` / bad include / binding mismatch / unterminated `/*` or `"` / nesting `> 32` -> CPU, linear runtime on adversarial 131 KB inputs, `qasm2`, `sample`, non-`qsim`), strict context/telemetry validation, `settings.qsim_max_qubits()`, stdlib-only import assertion, and idempotent `store.init()` migrations.
- **Verification:** `fast`/`task` tier:
  - `uv run --frozen --extra worker --extra controller --extra backup pytest -q tests/test_gpu_routing.py tests/test_transactions.py`
- **Rollback / Backout:** Remove `qsim/gpu_routing.py` and `tests/test_gpu_routing.py`; revert `qsim/settings.py` and `qsim/store.py`. Additive SQLite column/table stay dormant on any pre-initialized DB.
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 4`, 1 new production module per Simplicity Budget, 0 new HTTP routes/dependencies).
- **Write lease (`write_lease`):**

```text
^qsim/gpu_routing\.py$
^qsim/settings\.py$
^qsim/store\.py$
^tests/test_gpu_routing\.py$
```

---

#### GPUR-T02: Integrate Increment 1 admission, internal context handoff, and hardened GPU callback validation in `qsim/models.py` and `qsim/api.py`

- **Goal:** Wire Increment 1 pure-Python GPU admission into `api.enqueue()`'s `BEGIN IMMEDIATE` transaction, expose `execution_context` on `/internal/jobs/{id}` for GPU circuit jobs, and harden `api.complete()` with pre-load ZIP/NPY header verification, allowlisted errors/summaries, and private `gpu_telemetry_json` storage.
- **Dependencies:** `GPUR-T01`.
- **Requirements:** `GPUR-001`, `GPUR-002`, `GPUR-003`, `GPUR-006`, `GPUR-007`, `GPUR-010`.
- **Recommended Mode:** `executor`.
- **Risk:** High — Admission ordering preserves idempotent replay invariance and fail-closed HTTP 503 behavior; callback validation defends the untrusted worker boundary against ZIP bombs, dtype spoofing, unallowlisted errors, and telemetry leaks.
- **Files/areas expected to change:** `qsim/models.py`, `qsim/api.py`, `tests/test_gpu_api.py` (new), `tests/test_service.py`, `tests/test_transactions.py`.
- **Steps:**
  1. In `qsim/models.py`, preserve `ConfigDict(extra="forbid", strict=True)` and `max_length=65536` for all Increment 1 submission models; add optional `telemetry: dict | None = None` to `Completion`.
  2. In `qsim/api.py:enqueue()`, enforce the exact 6-step `BEGIN IMMEDIATE` sequence: (1) `job_idempotency` replay check (invariant across policy/image changes), (2) `release_control` maintenance hold (`503 Retry-After: 60`), (3) pure-Python `classify_qasm` + `select_qsim_tier` and live CUDA config check (when a GPU tier is selected and `QSIM_CUDA_WORKER_IMAGE`/`QSIM_CUDA_NATIVE_SHA256` is missing/invalid, fail closed with HTTP `503 Retry-After: 60` — zero silent CPU fallback and never HTTP 500), (4) Increment 2 spend-reservation hook point, (5) `0o700` job directory + `0o600` `callback-token` with `fsync`, (6) atomic `INSERT` into `jobs`, `job_idempotency`, and `job_dispatch(job_id, profile_json)` (`profile_json IS NULL` for CPU circuit jobs).
  3. In `qsim/api.py:capabilities()`, advertise `engines.qsim.max_qubits` via `settings.qsim_max_qubits()` (`26` in Increment 1) without internal accelerator, image digest, or client-override fields.
  4. In `qsim/api.py:input_job()`, keep flat `request` for CPU circuit jobs (`profile_json IS NULL`) and require `X-WQSIM-Execution-Context: 2` to return `{"request": request, "execution_context": context}` for `kind == "qsim-gpu"` jobs.
  5. In `qsim/api.py:complete()`, implement `_validate_gpu_circuit_callback()`:
     - Reject `body.telemetry is not None` with HTTP 422 on `status == "RUNNING"` or any non-GPU job (CPU circuit or physics).
     - For `kind == "qsim-gpu"`, validate `telemetry` via `validate_gpu_telemetry(..., require_complete=(status == "SUCCEEDED"))` and persist privately to `job_dispatch.gpu_telemetry_json` inside `BEGIN IMMEDIATE` *after* the terminal-status guard.
     - For `FAILED`, require `summary is None`, `artifact is None`, and `error` strictly in `GPU_CIRCUIT_ERRORS.values()`.
     - For `SUCCEEDED`, require `error is None`, exact allowlisted public `summary` keys agreeing with the NPZ artifact, and pre-load ZIP/NPY header bounds (`len(raw) <= 9 MiB`, exact member names, `flag_bits & 1 == 0`, `sum(file_size) <= 2 MiB`, bounded streaming decompression read, `max_header_size=4096`, native non-object dtypes, exact shapes) before `np.load(..., allow_pickle=False)`.
  6. Add `tests/test_gpu_api.py` covering CPU/GPU routing split, `Idempotency-Key` replay invariance across routing/image flips, HTTP 422 on extra/client-override fields across `/api/jobs*`, fail-closed HTTP 503 on missing/bad CUDA config, `/internal/jobs/{id}` protocol header checks, callback negative tests (telemetry on `RUNNING`/CPU/physics, invalid telemetry, unallowlisted error, ZIP bomb `> 2 MiB` uncompressed, encrypted ZIP, bad dtype/shape, summary mismatch), and public `GET /api/jobs/{id}` + SSE redaction.
- **Verification:** `fast`/`task` tier:
  - `uv run --frozen --extra worker --extra controller --extra backup pytest -q tests/test_gpu_api.py tests/test_gpu_routing.py tests/test_service.py tests/test_transactions.py tests/test_physics_api.py`
- **Rollback / Backout:** Revert `qsim/models.py`, `qsim/api.py`, and test changes; at runtime, `QSIM_GPU_ROUTING_ENABLED=0` also keeps admission CPU-only.
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 5`, 0 new HTTP routes).
- **Write lease (`write_lease`):**

```text
^qsim/models\.py$
^qsim/api\.py$
^tests/test_gpu_api\.py$
^tests/test_service\.py$
^tests/test_transactions\.py$
```

---

#### GPUR-T03: Implement GPU Managed Jobs dispatch, isolated CUDA worker execution, and non-V100 canary cleanup

- **Goal:** Enable immutable `kind="qsim-gpu"` SkyPilot Managed Jobs dispatch in `qsim/controller.py`, implement containment-hardened native `qsim_cuda` execution in `qsim/worker.py`, remove `V100` from `qsim/held_cuda.py`, and remove CUDA `RLIMIT_AS` from `qsim/qsim_cuda_canary.py`.
- **Dependencies:** `GPUR-T01` (disjoint write lease from `GPUR-T02`; may run in parallel with `GPUR-T02` in isolated checkouts).
- **Requirements:** `GPUR-002`, `GPUR-003`, `GPUR-004`, `GPUR-005`, `GPUR-006`, `GPUR-007`, `GPUR-010`.
- **Recommended Mode:** `executor`.
- **Risk:** High — Security-critical worker/child boundary (`QSIM_JOB_TOKEN` scrubbing, `RLIMIT_AS` omission strictly gated on validated CUDA context, `libcuda.so.1` preflight, zero silent CPU fallback) and cluster placement policy (`any_of` non-V100, zero pins).
- **Files/areas expected to change:** `qsim/controller.py`, `qsim/worker.py`, `qsim/held_cuda.py`, `qsim/qsim_cuda_canary.py`, `tests/test_gpu_controller_worker.py` (new), `tests/test_held_cuda.py`, `tests/test_qsim_cuda_canary.py`, `tests/test_worker_lifecycle.py`.
- **Steps:**
  1. In `qsim/controller.py`:
     - Extend `_execution_profile(row)` to validate persisted `kind == "qsim-gpu"` `profile_json` via `validate_gpu_execution_context()` without substituting controller env image/SHA values.
     - Extend `task_config(row)` for `kind == "qsim-gpu"` to emit unordered non-V100 `any_of` specs, K8s `pod_config` (`set_pod_resource_limits: True`, `automountServiceAccountToken: False`, 2 vCPU, 16 GB RAM, `ephemeral-storage: 30G`, `imagePullPolicy: IfNotPresent`), `/usr/bin/sudo -n -H -u qsim --preserve-env=QSIM_JOB_URL,QSIM_JOB_TOKEN,QSIM_EXECUTION_CONTEXT,OPENBLAS_NUM_THREADS,OMP_NUM_THREADS,CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH /opt/qsim-venv/bin/python -m qsim.worker`, `QSIM_EXECUTION_CONTEXT` env, and `--secret QSIM_JOB_TOKEN` (stripped from YAML). Emit zero hostname/IP/pod/node-affinity/GPU-UUID pins.
     - Route unclaimed `QUEUED` GPU jobs solely through `ManagedDispatcher` in `tick()`. In legacy `advance()`, explicitly refuse `profile['backend'] == 'cuda'` with the sanitized CUDA error (`'GPU execution profile requires Managed Jobs; contact the service operator'`), unlink `callback-token`, mark `cleaned=1`, and settle any unlaunched `gpu_spend_ledger` row to `0`. Preserve zero active-job deadline.
  2. In `qsim/worker.py`:
     - In `remote()`, read `QSIM_JOB_TOKEN` into a local variable and immediately call `os.environ.pop("QSIM_JOB_TOKEN", None)`. Enforce bidirectional `QSIM_EXECUTION_CONTEXT` check (if either env or API `execution_context` is present, both must be present, canonically equal, and valid), verify `_runtime_policy()` source SHA-256 and UID 1000, spawn the GPU child with scrubbed env (`PATH=/usr/bin:/bin`, `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, `CUDA_VISIBLE_DEVICES`, `LD_LIBRARY_PATH` — NO token), `stdin=stdout=stderr=subprocess.DEVNULL`, no wall-clock timeout, and bounded `_read_gpu_circuit_payload(output)` (`<= 12 MiB`, non-symlink regular file).
     - In `simulate(source, output)`: (1) set `RLIMIT_FSIZE = 12 MiB` and `RLIMIT_CORE = 0` unconditionally, (2) verify `source` is a non-symlink regular file `<= 16 MiB`, (3) parse JSON, (4) omit `RLIMIT_AS` *only* after `validate_gpu_execution_context(context, request)` succeeds with `backend == "cuda"` and `address_space_bytes is None`, (5) enforce `RLIMIT_AS = 3 GiB` on all CPU and physics children.
     - Implement `simulate_qsim_gpu(request, output, execution_context, *, cuda_driver_factory=None, simulator_factory=None)`: verify `Path(native.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())` and exact `native_sha256`; run `_cuda_preflight()` against `libcuda.so.1` verifying `cuInit(0) == 0`, `cuDeviceGetCount() == 1`, `compute_capability >= (8, 0)`, non-V100 device name, and `cuMemGetInfo_v2` free VRAM `>= min_free_vram_mib`; run `qasm_adapter.prepare()` asserting `len(qubits) == admission_summary['declared_qubits']` and `not custom_gates` on 26q; run `qsimcirq.QSimSimulator(cpu_threads=1, use_gpu=True, gpu_mode=0, max_fused_gate_size=...)` + `_cuda_postflight_sync()` (`cuCtxSynchronize() == 0`) + post-run `cuMemGetInfo_v2`; emit allowlisted summary, `allow_pickle=False` NPZ, and validated `telemetry`, or allowlisted sanitized `FAILED` via `_gpu_circuit_failure()` with zero CPU fallback.
  3. In `qsim/held_cuda.py`, replace `PROFILE["accelerators"]` with `list(INTERNAL_26Q_ACCELERATORS)` (removing `V100`) and update `tests/test_held_cuda.py`.
  4. In `qsim/qsim_cuda_canary.py`, omit `RLIMIT_AS` on the CUDA arm (`arm == "cuda"`) while preserving `RLIMIT_AS = 3 GiB` on CPU and `RLIMIT_FSIZE`/`RLIMIT_CORE` on both; update `tests/test_qsim_cuda_canary.py`.
  5. Add `tests/test_gpu_controller_worker.py` covering task YAML serialization (`any_of`, K8s `pod_config`, `sudo --preserve-env`, `--secret` absent from YAML, zero pins), legacy `advance()` refusal, `QSIM_JOB_TOKEN` pop, bidirectional context rejection, `DEVNULL` streams, bounded output read, exact `getrlimit` assertions, mocked `libcuda.so.1` fault injection (missing lib, `cuInit != 0`, `cuDeviceGetCount != 1`, V100/SM `< 8.0`, free VRAM `< floor`, non-`sys.prefix` or wrong `qsim_cuda` SHA, width spoofing, `cuCtxSynchronize != 0`) proving allowlisted `FAILED` with zero CPU fallback, and bit-order/binding/NPZ parity.
- **Verification:** `fast`/`task` tier:
  - `uv run --frozen --extra worker --extra controller --extra backup pytest -q tests/test_gpu_controller_worker.py tests/test_held_cuda.py tests/test_qsim_cuda_canary.py tests/test_worker_lifecycle.py tests/test_physics_worker.py`
- **Rollback / Backout:** Revert `qsim/{controller,worker,held_cuda,qsim_cuda_canary}.py` and their tests; CPU and physics dispatch remain unchanged.
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 8`, 0 new dependencies).
- **Write lease (`write_lease`):**

```text
^qsim/controller\.py$
^qsim/worker\.py$
^qsim/held_cuda\.py$
^qsim/qsim_cuda_canary\.py$
^tests/test_gpu_controller_worker\.py$
^tests/test_held_cuda\.py$
^tests/test_qsim_cuda_canary\.py$
^tests/test_worker_lifecycle\.py$
```

---

#### GPUR-T04: Implement SM 80/86/120 Dockerfile, unconditional 4-target CI packaging, and `schema: 4` CD/probe acceptance

- **Goal:** Package `qsim/gpu_routing.py` and SM 80/86/120 (`!sm_70`) `worker-qsim-cuda` with refreshed `/opt/josim/share/physics-policy.json`, switch CI to unconditional 4-target builds (removing `WQS_HELD_GPU_CANARY` gating in the same PR), and upgrade `qsim/release_probe.py` and `tools/cd/{release,acceptance,image_smoke}.py` to `schema: 4` live public-API CPU + 26q GPU acceptance with public redaction checks and complete backout env capture.
- **Dependencies:** `GPUR-T01`, `GPUR-T02`, `GPUR-T03`.
- **Requirements:** `GPUR-003`, `GPUR-004`, `GPUR-007`, `GPUR-009`, `GPUR-010`, `GPUR-011`, `GPUR-012`.
- **Recommended Mode:** `executor`.
- **Risk:** High — Editing `.github/workflows/ci.yml` changes its SHA-256 relative to `WQS_DOCKER_PARENT_SHA256` (triggering deterministic hosted fallback on PR until post-merge `PIN` + `WQS_DOCKER_PARENT_SHA256` refresh in `GPUR-T05`); CD promotion and `schema: 4` acceptance gate production releases.
- **Files/areas expected to change:** `deploy/Dockerfile`, `tools/ci/check-release.sh`, `tools/ci/image_artifacts.py`, `.github/workflows/ci.yml`, `tools/cd/image_smoke.py`, `tools/cd/release.py`, `tools/cd/acceptance.py`, `qsim/release_probe.py`, `tests/test_cd_release.py`, `tests/test_cd_acceptance.py`, `tests/test_cd_acceptance_flow.py`, `tests/test_ci_image.py`.
- **Steps:**
  1. **`deploy/Dockerfile`:** Copy `qsim/gpu_routing.py` into `/opt/qsim/qsim/` in `worker-base` before `source_sha256` manifest generation. In `qsim-cuda-build`, change `CUDAARCHS="70-real;86-real;120-real"` to `CUDAARCHS="80-real;86-real;120-real"`, verify `sm_80`, `sm_86`, and `sm_120` via `cuobjdump --list-elf`, and add `! printf '%s\n' "$targets" | grep -q 'sm_70\b'`. In `worker-qsim-cuda`, refresh `/opt/josim/share/physics-policy.json` `source_sha256` after copying `qsim/qsim_cuda_canary.py` (keeping policy and `/opt/qsim/qsim/*.py` root-owned, non-writable by UID 1000).
  2. **`tools/cd/image_smoke.py`:** Add `'cirq'` to the forbidden API import check (`not {'cirq', 'clifft', 'qsimcirq', 'qiskit_aer'} & sys.modules.keys()`).
  3. **CI 4-target transition (`tools/ci/check-release.sh`, `tools/ci/image_artifacts.py`, `.github/workflows/ci.yml`):**
     - In `tools/ci/check-release.sh`, remove the `WQS_HELD_GPU_CANARY`/`gpu-plan` gate and unconditionally build `worker-qsim-cuda` (`--platform linux/amd64 --provenance=false`), run `qualify.py --check-package`, run UID-1000 (`--network none --user 1000:1000`) `qsim.worker._runtime_policy()` + non-writability checks on `/opt/josim/share/physics-policy.json` and `/opt/qsim/qsim/*.py`, run `uv pip check`, capture `native_sha256`, and bundle `worker-qsim-cuda`.
     - In `tools/ci/image_artifacts.py`, make `worker-qsim-cuda` unconditional across `capture()`, `fetch()`, and `verify_parent()` with explicit `producer` compatibility so `fetch()`'s exact `INVENTORY == receipt` check passes once local Docker CI resumes, while leaving `tools/ci/image_dispatch.py`'s optional `cuda` dispatch input backward-compatible.
     - In `.github/workflows/ci.yml`, remove `WQS_HELD_GPU_CANARY` env gating from `image-attempt`, `image-transfer`, and `worker-image` in the **same PR** (`main` branch protection requires only `"CI result and path"`, not `qsim-cuda-package.yml`, which remains an advisory path-filtered PR precheck). Because `.github/workflows/ci.yml` changes relative to `WQS_DOCKER_PARENT_SHA256`, PR CI and the initial `main` push deterministically run GitHub-hosted `worker-image` to produce the verified 4-target `wqs-release-<sha>` bundle for Increment 1 live CD.
  4. **Probe & CD (`qsim/release_probe.py`, `tools/cd/release.py`, `tools/cd/acceptance.py`):**
     - In `qsim/release_probe.py`, extend `release_cases(exported=None, *, include_gpu=True, include_28q=False, include_30q=False)` with `_qasm3_gpu_26q_case` (`qsim_qasm3_26q_gpu_probability`, QASM3 26q depth-60, 750 `cx` gates, 64 bitstrings matching `qsim/cuda_release_reference.json`), and extend `probe(..., cuda_worker_image=None, cuda_native_sha=None)` to verify GPU `profile_json`, `gpu_telemetry_json`, `worker-qsim-cuda` digest, `gpus == 1` allocation (`cpus=2, memory=16, storage=30`), and confirmed pod retirement in `schema: 4`.
     - In `tools/cd/release.py`, define `ALL_TARGETS = ('api', 'controller', 'worker', 'worker-qsim-cuda')`; keep `SMOKE_CASES` as the existing 21 CPU/physics cases (preserving historical `schema in (2, 3)` readback) alongside a distinct `GPU_CASES` set for `schema == 4`; require all 4 targets + 64-hex `native_sha256` in `validate_bundle(..., cuda_canary=True)` and make `Deployer.deploy()` unconditionally validate all 4 targets (`validate_bundle(root, sha, cuda_canary=True)`) independent of `WQS_HELD_GPU_CANARY`/`cuda_preflight` (decoupling 4-target promotion from legacy `held_cuda` preflight gating); update `Deployer.capture()` to record all `QSIM_CUDA_*` and `QSIM_GPU_*` env vars on `api` and `controller` for complete backout; update `Deployer.publish()`, `Deployer.apply(..., cuda_native_sha=None)`, and `rehearse_dispatch_backout(..., cuda_native_sha=None)` to publish all 4 digests and propagate `QSIM_CUDA_WORKER_IMAGE`, `QSIM_CUDA_NATIVE_SHA256`, and `QSIM_GPU_ROUTING_ENABLED=1` (on `api`) consistently onto `api` and `controller`; update `verify_acceptance(..., require_gpu=True)` and `Deployer.deploy()` (including same-SHA replay) to require `schema == 4`, `gpu_cells`, `gpus == 0` on CPU/physics cases, `gpus == 1` + exact digest/native-SHA/telemetry/retirement on GPU cases, and `cleaned == True`; update `publish_version()` to call `verify_acceptance(..., require_physics=False, require_gpu=False)` for historical schema 1–3 compatibility and explicitly handle `schema == 4` in published release notes.
     - In `tools/cd/acceptance.py`, verify deployment CUDA env vars, submit CPU/physics + live public-API `qsim_qasm3_26q_gpu_probability` case, verify numerical parity against `qsim/cuda_release_reference.json` (`atol=1e-3, rtol=3e-3` on `2^26 * p` and `2e-6 + 2e-4 * |ref|` raw), assert public `GET /api/jobs/{id}` redaction (`_verify_public_redaction`), and invoke `qsim.release_probe --native --worker-image ... --cuda-worker-image ... --cuda-native-sha ...`.
  5. Update `tests/test_cd_release.py`, `tests/test_cd_acceptance.py`, `tests/test_cd_acceptance_flow.py`, and `tests/test_ci_image.py` for unconditional 4-target bundles, `capture()`/`apply()`/`rehearse_dispatch_backout()`/`publish_version()` env & schema 1–4 handling, `schema: 4` CPU+GPU acceptance + same-SHA replay checks, public redaction assertions, and negative checks (wrong digest, `gpus != 1`, missing telemetry, leaked field, unretired pod, missing backup). In `tests/test_cd_acceptance.py:test_packaged_release_physics_cases`, filter by `name in release.PHYSICS_CASES` (instead of `name not in release.CIRCUIT_CASES`) so `tests/check_worker_image.sh` only executes the 13 physics cases inside the CPU `worker` container; update `tests/test_cd_acceptance_flow.py` schema-2 fixtures/assertions for `schema: 4` and GPU acceptance flow.
- **Verification:** `task` tier:
  - `uv run --frozen --extra worker --extra controller --extra backup pytest -q tests/test_cd_release.py tests/test_cd_acceptance.py tests/test_cd_acceptance_flow.py tests/test_ci_image.py tests/test_release_control.py`
  - `bash tools/ci/check.sh`
- **Rollback / Backout:** Revert PR edits before merge; on a live release, use the non-mutating backout procedure (`QSIM_GPU_ROUTING_ENABLED=0`, reconcile owned jobs without mutating persisted `profile_json`, restore `receipt['previous']`).
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 12`, 0 new dependencies).
- **Write lease (`write_lease`):**

```text
^deploy/Dockerfile$
^tools/ci/check\-release\.sh$
^tools/ci/image_artifacts\.py$
^\.github/workflows/ci\.yml$
^tools/cd/image_smoke\.py$
^tools/cd/release\.py$
^tools/cd/acceptance\.py$
^qsim/release_probe\.py$
^tests/test_cd_release\.py$
^tests/test_cd_acceptance\.py$
^tests/test_cd_acceptance_flow\.py$
^tests/test_ci_image\.py$
```

---

#### GPUR-T05: Increment 1 offline/Docker verification, PR merge, CI hash refresh, and live held-release acceptance (Increment 1 Ship Gate)

- **Goal:** Verify the complete Increment 1 implementation via `bash tools/ci/check.sh` and exact `api`/`worker-qsim-cuda` Docker checks, merge the PR under `"CI result and path"`, refresh `PIN` and `WQS_DOCKER_PARENT_SHA256`, and complete live held-release CD acceptance (`schema: 4`) before reopening public admission.
- **Dependencies:** `GPUR-T04`.
- **Requirements:** `GPUR-001`, `GPUR-002`, `GPUR-003`, `GPUR-004`, `GPUR-005`, `GPUR-006`, `GPUR-007`, `GPUR-010`, `GPUR-011`, `GPUR-012`.
- **Recommended Mode:** `test-engineer` (verification) + `executor` (release/operator handoff).
- **Risk:** High — Production release gate; verifies exact compiled cubins (`sm_80`/`sm_86`/`sm_120`, `!sm_70`), UID-1000 runtime policy, post-merge CI variable synchronization, fresh encrypted backup, and live public-API 26q GPU execution + retirement on an internal non-V100 GPU.
- **Files/areas expected to change:** `.github/workflows/ci.yml` and `tests/test_ci_image.py` (scoped post-merge follow-up PR bumping hardcoded `PIN` for local Docker CI reactivation), plus GitHub repository variables (`WQS_DOCKER_DISPATCH_SHA`, `WQS_DOCKER_PARENT_SHA256`) and private CD `state_dir` receipts.
- **Steps:**
  1. Run full host verification: `bash tools/ci/check.sh`.
  2. Verify container builds locally (or inspect the hosted `worker-image` CI run on the PR):
     - Build `api` target and run `tools/cd/image_smoke.py api` (confirm zero `cirq`/`qsimcirq`/`clifft`/`qiskit_aer` imports).
     - Build `worker-qsim-cuda` (`docker build --target worker-qsim-cuda --platform linux/amd64 --provenance=false -f deploy/Dockerfile .`), verifying `sm_80`/`sm_86`/`sm_120` present and `sm_70` absent.
     - Run as `--network none --user 1000:1000`: `/opt/qsim-venv/bin/python /opt/qsim/qualify.py --check-package`, `qsim.worker._runtime_policy()` + non-writability check on `/opt/josim/share/physics-policy.json` and `/opt/qsim/qsim/*.py`, and `uv pip check --python /opt/qsim-venv/bin/python`.
  3. Confirm PR required check `"CI result and path"` passes (deterministic hosted `worker-image` fallback while `.github/workflows/ci.yml` hash differs from `WQS_DOCKER_PARENT_SHA256`; `.github/workflows/qsim-cuda-package.yml` is advisory only), merge to `main`, and verify the initial `main` hosted `wqs-release-<sha>` bundle contains all 4 targets + `native_sha256`.
  4. **Post-merge local Docker CI reactivation (bounded follow-up):** Sync `codex/wqs-image-dispatch-v1` with the merged `image_artifacts.py`, merge a scoped follow-up PR bumping hardcoded `PIN` in `.github/workflows/ci.yml` and `tests/test_ci_image.py`, and atomically refresh both `WQS_DOCKER_DISPATCH_SHA` and `WQS_DOCKER_PARENT_SHA256` so local Docker CI resumes 4-target verification on `main`.
  5. Run held-release CD promotion under `state_dir/lock`: drain (`pending == 0`), create and verify fresh encrypted backup (`verify_creation`), propagate all 4 digests + `QSIM_CUDA_*`/`QSIM_GPU_ROUTING_ENABLED=1`, complete live `schema: 4` acceptance covering all 21 CPU/physics cases (`gpus == 0`) PLUS `qsim_qasm3_26q_gpu_probability` (`gpus == 1`, exact `worker-qsim-cuda` digest, native `qsim_cuda` proof, numerical parity against `qsim/cuda_release_reference.json`, public `GET /api/jobs/{id}` redaction, confirmed pod retirement), and reopen public admission only after `verify_acceptance` passes. Keep raw receipts strictly in private `state_dir`.
- **Verification:** `deep` tier (Increment 1 milestone):
  - `bash tools/ci/check.sh`
  - `bash tools/ci/check-release.sh` (or passing hosted `worker-image` + local `worker-qsim-cuda` UID-1000 checks)
  - Private `state_dir/acceptance-<sha>.json` (`schema == 4`, `cleaned == True`, fresh encrypted backup verified, zero remaining owned GPU pods).
- **Rollback / Backout:** If live acceptance fails, keep admission held, cancel only owned smoke jobs via `/api/jobs/{id}/cancel`, confirm `pending == 0`, restore `receipt['previous']` CPU digests and env vars (`QSIM_GPU_ROUTING_ENABLED=0`), and preserve receipts in private `state_dir` per `docs/cd-recovery.md`.
- **Interface policy & change budget:** `interface_policy: none` (advisory: `max_files: 2` for the scoped post-merge `PIN` follow-up PR).
- **Write lease (`write_lease`):**

```text
^\.github/workflows/ci\.yml$
^tests/test_ci_image\.py$
```

---

### Increment 2: Gated >26-Qubit Tiers — 28q Internal & Disabled-by-Default 30q (`GPUR-T06`–`GPUR-T08`)

> **Phase Gate:** Do not execute `GPUR-T06`–`GPUR-T08` until `GPUR-T05` (Increment 1 live held-release acceptance) has passed.

#### GPUR-T06: Execute 20-pair `CUPTI_MEMORY2`-traced 28q confirmation and freeze 28q acceptance references (Increment 2 Gate 1)

- **Goal:** Complete the 20-pair `CUPTI_MEMORY2` (`wqs_vram.so`) traced confirmation on internal `>= 16 GiB` non-V100 GPUs for 28q probabilities and 28q 4,096-shot sampling using the Increment 1 verified `worker-qsim-cuda` image, freeze `qsim/cuda_28q_release_reference.json`, and record the sanitized confirmation summary.
- **Dependencies:** `GPUR-T05` (Increment 1 live acceptance complete).
- **Requirements:** `GPUR-007`, `GPUR-008`, `GPUR-010`.
- **Recommended Mode:** `test-engineer` (study + `qsim/cuda_28q_release_reference.json`) and `docs-release` (sanitized Markdown report `spec/physics-engines/gpu-routing/28q-confirmation.md`).
- **Risk:** High — Must confirm exact process-VRAM peak (`wqs_vram.so`) and numerical/statistical parity across 20 paired trials on shared internal `>= 16 GiB` GPUs (`RTX5060TI`, `RTX5080`) with zero lingering pods before admitting public `27–28`q requests.
- **Files/areas expected to change:** `qsim/cuda_28q_release_reference.json` (new), `spec/physics-engines/gpu-routing/28q-confirmation.md` (new, sanitized; zero private infra metadata).
- **Steps:**
  1. Run Laminar cluster preflight: read live Grafana catalog (`model-gpu-inventory`), `sky gpus list --infra k8s`, `sky jobs queue --all-users`, and `sky status --all-users`.
  2. Submit one non-pinning SkyPilot Managed Job (`sky jobs launch`) on internal Kubernetes requesting unordered `any_of` `["RTX5060TI", "RTX5080"]` (excluding `V100`, no node/IP/pod/UUID pins) using the Increment 1 published `worker-qsim-cuda` digest containing `/opt/qsim/vram/wqs_vram.so`.
  3. Execute 20 paired fresh-child CPU vs CUDA trials (note: because Increment 1's `worker-qsim-cuda` image still enforces `quantum <= 26` in `qsim/qasm_adapter.py` until `GPUR-T07`, the confirmation driver invokes Cirq `QasmParser` + `qsimcirq.QSimSimulator` + `wqs_vram.so` directly, matching the discovery harness) for:
     - 28q depth-60 `qasm3` `basis_probabilities` (verifying `atol=1e-3, rtol=3e-3` on `2^28 * p` and `2e-6 + 2e-4 * |ref|` raw, plus `wqs_vram.so` `CUPTI_MEMORY2` peak VRAM and `cuMemGetInfo_v2` headroom against the `4,096 MiB` floor).
     - 28q depth-60 `qasm2`/`qasm3` `sample` at `4,096` shots (verifying terminal sampling distribution within the 5-percentage-point 99% simultaneous confidence bound + traced peak VRAM).
  4. Store raw receipts solely in private ignored `var/gpu-routing/28q-confirmation/` (never in Git) and confirm zero remaining owned allocations via `sky jobs queue --all-users` and `sky status --all-users`.
  5. Freeze the sanitized numerical reference in `qsim/cuda_28q_release_reference.json` and write the sanitized 20-pair confirmation summary in `spec/physics-engines/gpu-routing/28q-confirmation.md` (zero hostnames, private IPs, registry URLs, node names, GPU UUIDs, usernames, credentials, or raw receipts).
- **Verification:** `task` tier + live cluster receipts:
  - Audited private receipts proving 20/20 pairs passed numerical/statistical criteria, `CUPTI_MEMORY2` peak VRAM within `>= 16 GiB` envelope, zero lingering pods, and `$0` cloud spend.
  - `python3 -m json.tool qsim/cuda_28q_release_reference.json >/dev/null`
  - Privacy hygiene check confirming zero restricted identifiers in tracked outputs.
- **Rollback / Backout:** Cancel owned Managed Job via `sky jobs cancel`, verify teardown, keep `QSIM_GPU_28Q_ENABLED=0`, and block `GPUR-T07`/`GPUR-T08` until confirmation passes.
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 2`, 0 new production modules).
- **Write lease (`write_lease`):**

```text
^qsim/cuda_28q_release_reference\.json$
^spec/physics\-engines/gpu\-routing/28q\-confirmation\.md$
```

---

#### GPUR-T07: Implement Increment 2 >26q admission (`131,072` char cap), 28q/30q tiers, atomic `gpu_spend_ledger` settlement, and non-K8s cloud retirement

- **Goal:** Enable server-gated `27–28`q (`qsim-gpu-28q-v1`) and disabled-by-default `29–30`q (`qsim-gpu-30q-v1`) admission with strict `65,536` vs `131,072` char caps, `qasm_adapter.prepare()` tier ceilings, atomic SQLite spend/in-flight reservation and immutable-rate settlement, live `/api/capabilities` `max_qubits` gating, and non-K8s SkyPilot cluster retirement checks.
- **Dependencies:** `GPUR-T06` (20-pair 28q confirmation passed).
- **Requirements:** `GPUR-002`, `GPUR-003`, `GPUR-004`, `GPUR-006`, `GPUR-007`, `GPUR-008`, `GPUR-009`, `GPUR-010`.
- **Recommended Mode:** `executor`.
- **Risk:** High — Relaxes outer `circuit` char cap to `131,072` (must strictly block `> 65,536` on all `<= 26`q and non-`qsim` inputs), enforces paid-cloud spend/in-flight safety (`gpu_spend_ledger` fail-closed HTTP 503), and adds non-K8s SkyPilot retirement reconciliation.
- **Files/areas expected to change:** `qsim/models.py`, `qsim/qasm_adapter.py`, `qsim/api.py`, `qsim/controller.py`, `qsim/worker.py`, `qsim/observability.py`, `tests/test_gpu_increment2.py` (new), `tests/test_qasm_adapter.py`, `tests/test_observability.py`.
- **Steps:**
  1. **`qsim/models.py`:** Keep `StimSubmission.circuit` at `max_length=65536`. Raise outer `Submission.circuit` and `QasmSubmission.circuit` to `max_length=131072` and enforce `_validate_circuit_length_and_tier()` inside `valid_operation()`:
     - Reject any `len(circuit) > 65536` with HTTP 422 unless `engine == "qsim"`, `input_format in ("qasm2", "qasm3")`, and `classify_qasm()` confirms `declared_qubits in (27, 28, 29, 30)` with valid matching header, zero unterminated comments/strings, allowlisted includes, and no `^`.
     - Synchronously reject structural `> 26`q violations with HTTP 422 (`declared_qubits > 30`, non-`qsim` `> 26`q, `qasm2` `basis_probabilities` `> 26`q, `27–28`q `shots > 4096`, `29–30`q `sample`, bitstring width mismatch, `declared_classical * shots > 1_000_000`). Permit custom `gate` definitions on `27–30`q per `GPUR-008`.
  2. **`qsim/qasm_adapter.py`:** Extend `prepare(request, *, max_qubits=26, max_circuit_chars=65536)` preserving `(26, 65536)` defaults for all CPU/legacy paths while letting `worker.simulate_qsim_gpu()` pass verified tier ceilings (`28`/`30`, `131072`) from validated `execution_context`.
  3. **`qsim/api.py`:**
     - Inside `enqueue()`'s `BEGIN IMMEDIATE` transaction (steps 3–4, *after* idempotency replay and maintenance hold): reject `27–28`q with HTTP 422 while `QSIM_GPU_28Q_ENABLED != "1"` and `29–30`q with HTTP 422 while `QSIM_GPU_30Q_ENABLED != "1"`; when enabled, validate CUDA image/SHA and all 30q config fields (fail closed HTTP `503 Retry-After: 300` if incomplete/invalid).
     - Implement `_reserve_gpu_spend()` for `qsim-gpu-30q-v1`: check `COUNT(*) WHERE tier_id='qsim-gpu-30q-v1' AND settled_cents IS NULL < QSIM_GPU_30Q_MAX_INFLIGHT` AND `SUM(COALESCE(settled_cents, reserved_cents)) + reserve_cents <= spend_cap_cents` (fail closed HTTP `503 Retry-After: 300`), then insert the `gpu_spend_ledger` row storing immutable admission-time `reserved_cents`, `hourly_rate_cents`, and `min_billable_seconds` atomically with `jobs` and `job_dispatch`.
     - Verify `/api/capabilities` live `engines.qsim.max_qubits` (`26` -> `28` -> `30`) reflects active validated tiers only.
     - Extend `_validate_gpu_circuit_callback()` to validate `sample` NPZ (`classical_memory`) and allowlisted sample summaries for `qsim-gpu-28q-v1` with the same pre-load ZIP/NPY bounds and dtype/shape checks.
  4. **`qsim/controller.py`:**
     - Support `qsim-gpu-28q-v1` (`["RTX5060TI", "RTX5080"]`, `^k8s(?:/...)?$`, `4,096 MiB` VRAM floor) and `qsim-gpu-30q-v1` (`^(?:k8s|runpod)(?:/...)?$`, allowlisted SM 8.0+ accelerators, `12,288 MiB` VRAM floor).
     - Implement `_settle_gpu_spend()` atomically inside `_record_managed_observation()`'s `BEGIN IMMEDIATE` transaction on `MANAGED_TERMINAL`: compute `billable_s = max(job_duration, end_at - submitted_at, min_billable_seconds)` using the row's persisted `hourly_rate_cents` and `min_billable_seconds` (`settled_cents = max(1, math.ceil((billable_s / 3600.0) * hourly_rate_cents))`), falling back to `reserved_cents` (never `0`) if timing fields are missing.
     - Handle pre-launch `CANCELLED` (`started IS NULL` and `_unclaimed_dispatch(row)`) unconditionally *before* checking `route_managed` in `controller.tick()` (settling `gpu_spend_ledger` where `managed_id IS NULL and intent IS NULL` to `0` cents, unlinking `callback-token`, and setting `cleaned=1`), settle unlaunched `gpu_spend_ledger` rows (`managed_id IS NULL and launch_id IS NULL`) to `0` cents inside `cleanup_job()` so legacy-mode cancellations cannot leak an in-flight slot, and keep legacy `advance()` CUDA refusal settling unlaunched (`managed_id IS NULL`) rows to `0` cents.
     - Retain settled `gpu_spend_ledger` rows for at least 90 days in `tick()` retention cleanup so `DELETE /api/jobs/{id}` never refunds spend budget.
  5. **`qsim/worker.py`:** Support `sample` (`max_fused_gate_size: 2`, `qasm_adapter.final_memory()`) and pass validated tier `max_qubits`/`max_circuit_chars` to `qasm_adapter.prepare()` for `qsim-gpu-28q-v1` and `qsim-gpu-30q-v1` (allowing custom gates on `27–30`q while preserving `not custom_gates` on `26`q).
  6. **`qsim/observability.py`:** Implement `_reconcile_non_k8s_retirement()` in `collect_managed()` so non-K8s 30q cloud jobs (`infra` matching `^runpod(?:/...)?$`) confirm BOTH `managed_status in MANAGED_TERMINAL` AND zero active SkyPilot clusters for `cluster_name(managed_name, managed_id)` via `sky.get(sky.status(all_users=True))` (matching `observability.py:188`) after `terminal_at`, persisting the non-K8s cloud allocation record (`allocation_kind="cloud_managed"`, `provider`, `cluster`, `worker_image`, `gpus: 1`, `observed_at`, `retired_at`) before unlinking `callback-token` and setting `cleaned=1`.
  7. Add `tests/test_gpu_increment2.py` (and update `tests/test_qasm_adapter.py`, `tests/test_observability.py`) covering: `65,536` vs `131,072` char caps across engines/widths, 28q probs + 28q `sample` (`shots=4096` vs `4097` -> 422, custom gates allowed, `qasm2` probs -> 422), 30q disabled default (`max_qubits <= 28`, 29–30q -> 422), 30q missing/bad config -> 503, `QSIM_GPU_30Q_MAX_INFLIGHT` saturation -> 503, spend-cap exhaustion -> 503, idempotent replay invariance when budget exhausted, `DELETE` non-refund (90-day retention), immutable per-job rate settlement across controller env changes, missing-timing fallback to `reserved_cents`, pre-launch cancel `0`-cent settlement, `> 30`q -> 422, `29–30`q `sample` -> 422, non-K8s cloud retirement confirmation, and worker 28q/30q execution + VRAM floors (`4,096`/`12,288 MiB`).
- **Verification:** `task` tier:
  - `uv run --frozen --extra worker --extra controller --extra backup pytest -q tests/test_gpu_increment2.py tests/test_gpu_routing.py tests/test_gpu_api.py tests/test_gpu_controller_worker.py tests/test_qasm_adapter.py tests/test_observability.py`
  - `bash tools/ci/check.sh`
- **Rollback / Backout:** Set `QSIM_GPU_28Q_ENABLED=0` and `QSIM_GPU_30Q_ENABLED=0` at runtime to isolate >26q while keeping Increment 1 26q active, or revert Increment 2 code before release.
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 9`, 0 new production modules, 0 new HTTP routes/dependencies).
- **Write lease (`write_lease`):**

```text
^qsim/models\.py$
^qsim/qasm_adapter\.py$
^qsim/api\.py$
^qsim/controller\.py$
^qsim/worker\.py$
^qsim/observability\.py$
^tests/test_gpu_increment2\.py$
^tests/test_qasm_adapter\.py$
^tests/test_observability\.py$
```

---

#### GPUR-T08: Extend CD acceptance/probe for Increment 2 and execute staged 28q (and optional gated 30q) rollout

- **Goal:** Add Increment 2 28q probability/sampling (and optional gated 30q) acceptance cases to `qsim/release_probe.py` and `tools/cd/{acceptance,release}.py`, ship the 28q internal tier under held-release acceptance with `QSIM_GPU_30Q_ENABLED=0` verified, and document/verify the optional operator-gated 30q activation procedure.
- **Dependencies:** `GPUR-T07`.
- **Requirements:** `GPUR-007`, `GPUR-008`, `GPUR-009`, `GPUR-010`, `GPUR-011`, `GPUR-012`.
- **Recommended Mode:** `executor` + `test-engineer`.
- **Risk:** High — Production promotion activating `QSIM_GPU_28Q_ENABLED=1` (while verifying 30q disabled default) on live internal `>= 16 GiB` GPUs, plus optional paid-cloud 30q activation requiring SM 8.0 verification, spend-cap fail-closed checks, and non-K8s teardown proof.
- **Files/areas expected to change:** `qsim/release_probe.py`, `tools/cd/acceptance.py`, `tools/cd/release.py`, `tests/test_cd_release.py`, `tests/test_cd_acceptance.py`, `tests/test_cd_acceptance_flow.py`.
- **Steps:**
  1. Extend `qsim/release_probe.py:release_cases()`, `qsim/release_probe.py:probe()`, and `tools/cd/acceptance.py` with `include_28q` cases (`qsim_qasm3_28q_gpu_probability` verified against `qsim/cuda_28q_release_reference.json` within `atol=1e-3, rtol=3e-3` on `2^28 * p` / `2e-6 + 2e-4 * |ref|` raw, and `qsim_qasm3_28q_gpu_sample` at `4,096` shots verified within the 5-percentage-point 99% simultaneous confidence bound) plus optional `include_30q` when `QSIM_GPU_30Q_ENABLED=1`, adding the `allow_cloud` verification branch in `probe()` strictly for non-K8s `qsim-gpu-30q-v1` jobs (`allocation_kind == "cloud_managed"`) while keeping mandatory K8s `pod_uid`/`hostname`/`runtime_digest` verification for all `k8s` tiers.
  2. Update `tools/cd/release.py` (`apply()`, `verify_managed_receipt(..., allow_cloud=False)`, `verify_acceptance()`) to propagate `QSIM_GPU_28Q_ENABLED=1` for Increment 2 releases while keeping `QSIM_GPU_30Q_ENABLED=0` by default, add the matching `allow_cloud` verification branch in `verify_managed_receipt()` strictly for non-K8s `qsim-gpu-30q-v1` jobs while preserving mandatory K8s `pod_uid`/`hostname`/`runtime_digest` checks for all `k8s` tiers, and assert `/api/capabilities` advertises `max_qubits == 28` and rejects `29–30`q with HTTP 422 when 30q is disabled.
  3. Extend `tests/test_cd_release.py`, `tests/test_cd_acceptance.py`, and `tests/test_cd_acceptance_flow.py` for 28q probability + sampling acceptance, disabled-by-default 30q verification, and optional gated 30q acceptance/backout (including non-K8s `allow_cloud` vs mandatory K8s receipt checks).
  4. Run `bash tools/ci/check.sh`, merge Increment 2 PR under `"CI result and path"`, verify the 4-target `main` bundle, and execute held-release CD promotion for the 28q internal tier (`QSIM_GPU_28Q_ENABLED=1`, `QSIM_GPU_30Q_ENABLED=0`, fresh encrypted backup, CPU + 26q + 28q cases verified on internal `>= 16 GiB` GPUs, public redaction verified, zero lingering pods).
  5. **Optional Gated 30q Activation (strictly upon explicit operator opt-in):** Confirm `cuobjdump` `sm_80` on the deployed `worker-qsim-cuda` digest, configure all mandatory `QSIM_GPU_30Q_*` env vars + positive spend cap + `QSIM_GPU_30Q_MAX_INFLIGHT`, verify fail-closed HTTP 503 and non-K8s SkyPilot retirement, and complete live exact-image 30q acceptance before advertising `max_qubits == 30`.
- **Verification:** `deep` tier (Increment 2 milestone):
  - `uv run --frozen --extra worker --extra controller --extra backup pytest -q tests/test_cd_release.py tests/test_cd_acceptance.py tests/test_cd_acceptance_flow.py`
  - `bash tools/ci/check.sh`
  - Private `state_dir/acceptance-<sha>.json` (`schema == 4`, CPU + 26q + 28q passing, 30q disabled-by-default refusal confirmed — or gated 30q acceptance if explicitly enabled — fresh encrypted backup verified, zero lingering allocations).
- **Rollback / Backout:** Tier-scoped backout sets `QSIM_GPU_30Q_ENABLED=0` and/or `QSIM_GPU_28Q_ENABLED=0` on `api` (leaving Increment 1 26q or CPU intact), reconciles/cancels only owned jobs without mutating persisted `profile_json` or `gpu_spend_ledger` rates, and restores `receipt['previous']` config if full rollback is needed.
- **Interface policy & change budget:** `interface_policy: extend-only` (advisory: `max_files: 6`, 0 new production modules).
- **Write lease (`write_lease`):**

```text
^qsim/release_probe\.py$
^tools/cd/acceptance\.py$
^tools/cd/release\.py$
^tests/test_cd_release\.py$
^tests/test_cd_acceptance\.py$
^tests/test_cd_acceptance_flow\.py$
```

---

## Definition of Done Checklist

- [ ] **Increment 1 implementation (`GPUR-T01`–`GPUR-T04`):** `qsim/gpu_routing.py` (sole new production module, stdlib-only) plus `settings`, `store`, `models`, `api`, `controller`, `worker`, `held_cuda`, `qsim_cuda_canary`, `Dockerfile`, `check-release.sh`, `image_artifacts.py`, `ci.yml`, `image_smoke.py`, `release.py`, `acceptance.py`, and `release_probe.py` pass all unit, negative security, and `bash tools/ci/check.sh` checks.
- [ ] **Increment 1 packaging & CI (`GPUR-T04`, `GPUR-T05`):** `api` image passes `image_smoke.py` with zero `cirq`/`qsimcirq`/`clifft`/`qiskit_aer` imports; `worker-qsim-cuda` compiles `sm_80`, `sm_86`, and `sm_120` with `sm_70` absent, passes `qualify.py --check-package`, passes UID-1000 `worker._runtime_policy()` + read-only policy check, passes `uv pip check`, and bundles unconditionally across all 4 targets; `codex/wqs-image-dispatch-v1` is synced, the scoped `PIN` follow-up PR is merged, and `WQS_DOCKER_DISPATCH_SHA` + `WQS_DOCKER_PARENT_SHA256` are refreshed post-merge.
- [ ] **Increment 1 live release acceptance (`GPUR-T05` — Gate for Increment 2):** Fresh encrypted backup verified, all 21 CPU/physics cases (`gpus == 0`) + live public-API `qsim_qasm3_26q_gpu_probability` (`gpus == 1`, exact `worker-qsim-cuda` digest, native `qsim_cuda` proof, numerical parity against `qsim/cuda_release_reference.json`, public response redaction, confirmed pod retirement) pass in private `schema: 4` acceptance receipt before reopening admission.
- [ ] **Increment 2 Gate 1 (`GPUR-T06`):** 20-pair `CUPTI_MEMORY2` (`wqs_vram.so`) traced confirmation passes on internal `>= 16 GiB` non-V100 GPUs for 28q probabilities and 28q 4,096-shot sampling; `qsim/cuda_28q_release_reference.json` and sanitized confirmation report are frozen; zero lingering pods and `$0` cloud spend confirmed.
- [ ] **Increment 2 runtime & rollout (`GPUR-T07`, `GPUR-T08`):** `131,072` char cap strictly limited to verified `27–30`q `qsim` (`65,536` preserved elsewhere), atomic `gpu_spend_ledger` reservation/immutable-rate settlement/pre-launch `0`-cent cancel/90-day non-refund retention and non-K8s cloud retirement pass all offline tests; live held-release acceptance passes CPU + 26q + 28q with `QSIM_GPU_30Q_ENABLED=0` default verified (and optional 30q activation gated on explicit operator opt-in, SM 8.0 check, spend-cap verification, and live acceptance).
- [ ] **Privacy & hygiene:** Zero hostnames, private IPs, registry URLs, node names, GPU UUIDs, usernames, credentials, or raw receipts committed to Git or leaked in public HTTP/SSE/CI responses.

## Execution Notes (tooling, environment, checkpoints)

- **Simplicity & change budget (grounded in [design.md](design.md#simplicity-budget)):** Exactly **1** new production module (`qsim/gpu_routing.py`), **0** new public HTTP routes, **0** new Python or OS dependencies (`pyproject.toml`, `uv.lock`, and `deploy/api/pyproject.toml` remain untouched).
- **Role coverage preflight:** All application source, container, CI/CD, and test files are assigned to `executor` / `test-engineer`. The only task-approved Markdown outside the fixed spec artifacts (`spec/physics-engines/gpu-routing/28q-confirmation.md` in `GPUR-T06`) is explicitly assigned to `docs-release`. No role-authorization gaps exist.
- **Branch protection & CI coordination (verified fact):** `main` branch protection requires **only** `"CI result and path"` (not `qsim-cuda-package.yml`); `.github/workflows/qsim-cuda-package.yml` remains an advisory path-filtered PR precheck. Updating `.github/workflows/ci.yml` in the same Increment 1 PR (`GPUR-T04`) causes deterministic fallback from local Docker CI to GitHub-hosted `worker-image` on PR CI and the initial `main` push (producing the 4-target `wqs-release-<sha>` bundle) until `GPUR-T05` syncs `codex/wqs-image-dispatch-v1`, merges the scoped `PIN` follow-up PR, and atomically refreshes `WQS_DOCKER_DISPATCH_SHA` + `WQS_DOCKER_PARENT_SHA256`.
- **Tooling & environment:** Host verification runs via `bash tools/ci/check.sh` (using pinned `uv` lockfiles and `pytest -n 2 --dist=loadfile --max-worker-restart=0` plus `node --test tests/test_admin_console.cjs`). No `.system2/quality.json` is present; native repository CI scripts (`tools/ci/check.sh`, `tools/ci/check-release.sh`) are authoritative.
- **Checkpoints & stop conditions:**
  1. **Checkpoint 1 (Increment 1 code review):** After `GPUR-T04` passes `bash tools/ci/check.sh`, run independent code review and container verification (`GPUR-T05` steps 1–2) before merging.
  2. **Checkpoint 2 (Increment 1 live acceptance gate):** Complete `GPUR-T05` live held-release acceptance (`schema: 4`) before starting any Increment 2 work (`GPUR-T06`–`GPUR-T08`).
  3. **Checkpoint 3 (Increment 2 28q evidence gate):** Complete `GPUR-T06` 20-pair traced confirmation before enabling or implementing `GPUR-T07`/`GPUR-T08`.
  4. **Checkpoint 4 (Increment 2 28q live acceptance & optional 30q gate):** Ship 28q internal tier with `QSIM_GPU_30Q_ENABLED=0` first; keep 30q disabled unless explicitly opted in by the operator with verified SM 8.0, spend cap, and live acceptance.

## Traceability (REQ IDs -> TASK IDs)

| Requirement | Increment | Design Section(s) | Task IDs |
| --- | --- | --- | --- |
| GPUR-001 | Increment 1 | Architecture (Pure-Python QASM Admission Classifier); Concurrency, Ordering, and Consistency; Verification Strategy | GPUR-T01, GPUR-T02, GPUR-T05 |
| GPUR-002 | Both | Architecture; Data Model & Storage; Concurrency, Ordering, and Consistency; Security Model | GPUR-T01, GPUR-T02, GPUR-T03, GPUR-T05, GPUR-T07 |
| GPUR-003 | Both | Architecture; Security Model; Rollout Plan (CI Packaging) | GPUR-T01, GPUR-T02, GPUR-T03, GPUR-T04, GPUR-T05, GPUR-T07 |
| GPUR-004 | Both | Architecture (Managed Jobs dispatcher); Data Model & Storage; Security Model | GPUR-T01, GPUR-T03, GPUR-T04, GPUR-T05, GPUR-T07 |
| GPUR-005 | Both | Architecture (Managed Jobs dispatcher; GPU worker & fresh child); Security Model | GPUR-T03, GPUR-T05 |
| GPUR-006 | Both | Architecture (GPU worker & fresh child); Concurrency, Ordering, and Consistency; Failure Modes & Recovery | GPUR-T01, GPUR-T02, GPUR-T03, GPUR-T05, GPUR-T07 |
| GPUR-007 | Both | Public Interfaces; Failure Modes & Recovery; Rollout Plan (CD Promotion & Live Public-API Acceptance); Verification Strategy | GPUR-T02, GPUR-T03, GPUR-T04, GPUR-T05, GPUR-T06, GPUR-T07, GPUR-T08 |
| GPUR-008 | Increment 2 | Architecture (Pure-Python QASM Admission Classifier; Payload Cap Enforcement); Data Model & Storage; Rollout Plan (Increment 2 Staged Rollout) | GPUR-T01, GPUR-T06, GPUR-T07, GPUR-T08 |
| GPUR-009 | Increment 2 | Architecture (Increment 2 Packaging & Gated 30q Spend Cap); Public Interfaces; Data Model & Storage; Concurrency, Ordering, and Consistency; Rollout Plan (Increment 2 Staged Rollout) | GPUR-T01, GPUR-T04, GPUR-T07, GPUR-T08 |
| GPUR-010 | Both | Public Interfaces; Data Model & Storage; Security Model; Observability | GPUR-T01, GPUR-T02, GPUR-T03, GPUR-T04, GPUR-T05, GPUR-T06, GPUR-T07, GPUR-T08 |
| GPUR-011 | Both | Architecture (Packaging & CI); Rollout Plan (CI Packaging; CD Promotion & Live Public-API Acceptance) | GPUR-T04, GPUR-T05, GPUR-T08 |
| GPUR-012 | Both | Rollout Plan (CD Promotion & Live Public-API Acceptance; Increment 2 Staged Rollout; Backout Procedure) | GPUR-T04, GPUR-T05, GPUR-T08 |
