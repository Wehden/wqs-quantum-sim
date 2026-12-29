# Production GPU routing for qsim

**Status:** Gate 0 approved by user on 2026-12-27 (baseline `4cda4aa`): two-increment server-selected rollout reusing `worker-qsim-cuda`, SkyPilot Managed Jobs, and persisted immutable `profile_json`; Increment 2 pairs a 28-qubit internal tier with a disabled-by-default/gated 30-qubit cloud tier; existing QASM dialect contract preserved.

## Problem Statement

Closed discovery ([results](../gpu-discovery/results.md#final-discovery-disposition)) confirmed `qsim_cuda` speedups on 26q depth-60 selected probabilities (5.47–5.55× fresh-child on RTX 3060; 3.00× ready / 1.84× cold API; held-release verified on RTX 5060 Ti) and screened 28q (10.31× probabilities, 2.71× sampling) and 30q (24.26× probabilities) candidates. Public circuit dispatch remains CPU-only: `qsim/controller.py` and `qsim/release_probe.py` reject circuit `profile_json`, `qsim/api.py` and `qsim/worker.py` propagate `execution_context` only for physics jobs, and `worker-qsim-cuda` builds only under `WQS_HELD_GPU_CANARY`.

## Goals (bullet list, measurable when possible)

- **Increment 1:** Route qualifying public ≤26q `qsim` `qasm3` `basis_probabilities` jobs to `worker-qsim-cuda` on eligible internal non-V100 GPUs via immutable `profile_json`; keep `scqubits`, `lindblad`, `josim`, `aer`, ≤26q `qsim` sampling, and small/shallow circuits on CPU.
- **Increment 2 (gated on Increment 1 acceptance):** Admit >26q `qsim` circuits in memory-tiered profiles—28q internal (≥16 GiB VRAM; `basis_probabilities` and `sample`) first, then a disabled-by-default/gated 30q large-GPU tier with explicit opt-in and spend cap.
- Preserve QASM dialects (`qasm3` probabilities, `qasm2`/`qasm3` sampling), numerical/artifact parity, and CPU acceptance.

## Non-Goals / Out of Scope

Client-selected backends/images/resources; GPU routing for non-`qsim` engines or ≤26q `qsim` sampling; multi-GPU jobs; `cuStateVec`; persistent state; silent CPU fallback; automatic paid cloud spend; QASM dialect changes.

## Users & Use-Cases

WQS users transparently gain faster execution (Increment 1) or >26q capacity (Increment 2) via existing `qsim` requests. Operators promote, verify, gate, and roll back GPU tiers through existing CD and SkyPilot controls.

## Constraints & Invariants (include constitution items and platform constraints)

- **Pure-Python API admission:** The API image omits `cirq`, `qsimcirq`, `clifft`, and `qiskit_aer` (`deploy/Dockerfile`, `tools/cd/image_smoke.py`); `qsim/api.py` classifies circuits in pure Python while the worker child independently re-verifies invariants.
- **Strict schema & immutability:** Keep `ConfigDict(extra="forbid", strict=True)` (`qsim/models.py`) and immutable persisted `profile_json` across replays, retries, and rollouts.
- **Placement:** Request eligible non-V100 GPUs via unordered SkyPilot `any_of` specs (excluding reserved serving V100s still in `qsim/held_cuda.py`); never pin hostnames, IPs, pods, or GPU UUIDs.
- **Child containment:** Omit `RLIMIT_AS` on CUDA children because 3–12 GiB caps fail `cuInit(0)` with `CUDA_ERROR_OUT_OF_MEMORY` on RTX 5060 Ti ([diagnosis](../gpu-discovery/results.md#december-9-cuda-initialization-diagnosis)); enforce Kubernetes container limits (`set_pod_resource_limits: True`), `RLIMIT_FSIZE` (12 MiB), `RLIMIT_CORE` (0), UID 1000, `automountServiceAccountToken: False`, and `--secret QSIM_JOB_TOKEN` (never in task YAML or child env). Retain `RLIMIT_AS` = 3 GiB on CPU children (`qsim/worker.py`).
- **Execution & release:** No silent CPU fallback; no active-job wall/CPU-time deadline; fresh encrypted backup, drain, and smoke acceptance before reopening admission.

## Success Metrics & Acceptance Criteria

- **Increment 1:** Qualifying ≤26q `qsim` `qasm3` `basis_probabilities` jobs persist GPU `profile_json`, execute native `qsim_cuda` matching CPU NPZ parity, and retire cleanly; non-qualifying jobs stay on CPU; CI/CD builds and verifies `worker-qsim-cuda` unconditionally; release acceptance passes CPU cases, GPU cases, and backup checks.
- **Increment 2:** 28q tier passes 20-pair process-VRAM-traced confirmation and exact-image acceptance on ≥16 GiB internal GPUs; 30q tier defaults disabled, blocks unenabled/over-cap dispatch, and verifies SM 8.0 (`80-real`) when enabled.

## Risks & Edge Cases

- **Static classification drift:** Pure-Python width/depth parsing (comments, loops, bindings) may misclassify borderline circuits; defaulting uncertain Increment 1 inputs to CPU plus worker-side re-verification mitigates false GPU dispatch.
- **VRAM contention:** Time-sliced GPUs share physical VRAM; pre-execution free-memory/workspace guards must fail boundedly without CPU fallback.
- **Limits & toolchain coupling:** `qsim/models.py` and `qsim/qasm_adapter.py` enforce `circuit <= 65536` chars and `quantum <= 26` (28q/30q depth-60 QASM runs ~52–56 KB). `deploy/Dockerfile` compiles `CUDAARCHS="70-real;86-real;120-real"` (no `80-real` for A100). `.github/workflows/ci.yml` edits interact with `WQS_DOCKER_PARENT_SHA256`.

## Observability / Telemetry expectations

Retain persisted `profile_json`, worker image digest, native `qsim_cuda` SHA-256, SkyPilot job ID, assigned accelerator model, usable/sampled VRAM, phase timings, terminal status, and verified pod teardown; keep raw receipts and infrastructure identifiers out of Git.

## Rollout & Backward Compatibility (if applicable)

Ship Increment 1 under the existing release lock, drain, encrypted backup, and held-release acceptance ([deployment plan](../gpu-discovery/deployment-plan.md#release-and-backout)), updating `tools/cd/{release,acceptance}.py` from `gpu_cells == []` / `gpus == 0` and `QSIM_WORKER_IMAGE`-only management. Gate Increment 2 on Increment 1 acceptance (28q internal before any 30q cloud activation). Existing CPU contracts remain unchanged; backout restores prior verified CPU routing and digests.

## Open Questions (with owner and how to resolve)

- **Increment 1 routing predicate (Spec/Design, Gate 2–3):** Exact qubit/depth/gate threshold (26q deep-only vs. screened 24q depth ≥60 / 26q depth ≥20) accounting for ~38–40 s cold launch; resolve in `requirements.md`/`design.md`.
- **Increment 2 `circuit` cap (Owner/Spec, Gate 2):** Keep 65,536 chars or raise for >26q circuits (~52–56 KB at depth 60).
- **30q build & spend cap (Owner/Design, Gate 3):** Add `80-real` to `worker-qsim-cuda` vs. a separate target, and define operator opt-in/spend-cap enforcement.
- **Assumption:** Increment 1 replaces `WQS_HELD_GPU_CANARY` with unconditional `worker-qsim-cuda` CI/CD packaging because live releases require it; confirm CI build-time budget in Gate 3.

## Minimal Change Intent (existing modules expected to absorb the change, abstractions explicitly out of scope unless later approved, API surface that must remain unchanged unless explicitly required)

Absorb changes in `qsim/{api,models,qasm_adapter,controller,worker,release_probe}.py`, `tools/ci/{check-release.sh,image_artifacts.py}`, `tools/cd/{release,acceptance}.py`, and `deploy/Dockerfile`. Exclude new schedulers, persistent GPU pools, or client backend overrides. Existing HTTP routes, strict request schemas, SSE events, and NPZ formats stay unchanged (aside from Increment 2's >26q admission).

## Glossary (define overloaded terms)

**`profile_json`** is the immutable server-selected dispatch spec (image digest, accelerator tier, resource limits) persisted at admission. **Eligible internal GPU** is a non-V100 internal Kubernetes accelerator matching compiled `CUDAARCHS` and tier VRAM. **Gated tier** is a disabled-by-default profile requiring explicit operator opt-in and spend limits.
