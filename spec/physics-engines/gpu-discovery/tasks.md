# Discovery task plan

**Status:** Owner approved the amendment and run sheet on 2026-11-22, and approved the Option B wrap-up batch on 2026-12-26. GPU discovery closed on 2026-12-26 (`TASK-037`–`TASK-049`); see [results.md](results.md#final-discovery-disposition). Existing TASK-005 and first-release TASK-027/028/029 keep their historical scope and evidence.

## Task Graph Overview (short)

TASK-037 and TASK-038 can prepare independently in their leases. Each lane must pass CPU preparation before its SkyPilot session. TASK-039 runs eligible lanes sequentially, then TASK-040 reports the disposition.

## Tasks (the full list)

### TASK-037 Prepare scqubits fixtures and CPU reference

- **Goal and steps.** Freeze the scqubits models, requested levels and convergence cases. Build the digest-pinned image, implement dense/sparse comparisons and verify the reference and memory bounds on CPU.
- **Dependencies and mode.** Owner review of the design before execution. Test engineer. Covers GPU-003 and GPU-005.
- **Risk.** High. Large Hamiltonian intermediates and wrong low-energy eigenpair selection can distort results.
- **Verification.** Prove the D61 and D511 controls and fault checks for wrong eigenpairs, oversized inputs, missing GPU provenance and excessive outputs. Freeze the CPU comparator selection rule and run the CPU-only path in the pinned image. Record the exact commands and digests.
- **Backout.** Retain failed evidence and skip this lane until its CPU reference passes.
- **Change budget.** 4 files, 12 new test-only symbols, interface policy `none`.

```text
^tests/fixtures/physics/gpu-scqubits/(Dockerfile|probe\.py|cases\.json|test_probe\.py)$
```

### TASK-038 Prepare qsim fixtures and CPU reference

- **Goal and steps.** Freeze QASM2/QASM3 circuit, bitstring and sampling controls. Build and pin CPU and GPU qsim targets from the same source. Record native build flags and dependencies. Exercise the existing parsing and result-shape semantics through CPU fixtures.
- **Dependencies and mode.** Owner review of the design before execution. Test engineer. Covers GPU-004 and GPU-005.
- **Risk.** High. Device fallback, host state-vector copies and measurement-order differences can misstate coverage.
- **Verification.** Check bit-order and probability controls against independent references, verify sampling output and storage bounds, and demonstrate failure for unsupported GPU mode. Record exact CPU commands, source and artifact digests.
- **Backout.** Retain failing cases and hold this lane for a corrected build.
- **Change budget.** 4 files, 12 new test-only symbols, interface policy `none`.

```text
^tests/fixtures/physics/gpu-qsim/(Dockerfile|probe\.py|cases\.json|test_probe\.py)$
```

### TASK-039 Execute the reviewed SkyPilot run sheet

- **Goal and steps.** Refresh the live inventory and quotes, validate task definitions, freeze code and fixture IDs, then schedule the prepared lanes. Collect cold and warm measurements and reconcile owned allocations and charges. Use the internal tier first and the costed fallback for eligible gaps.
- **Dependencies and mode.** Approved launch scope and each lane's completed CPU preparation. Executor. Covers GPU-001 through GPU-007.
- **Risk.** High. Capacity can change and failed provisioning can leave billable resources.
- **Verification.** Use the [run-sheet checkpoints](run-sheet.md#operator-checkpoints). Prove scheduler and numerical identities, resource bounds, paid-stop behavior and teardown. Report timed-out, failed and uncovered cells.
- **Backout.** Cancel or tear down owned work through SkyPilot. Preserve receipts and stop paid submissions if reconciliation fails.
- **Change budget.** 0 production or tracked files, 0 symbols, interface policy `none`. Keep task definitions, provider configurations and receipts in private operator storage. No tracked write lease.

### TASK-040 Review crossover and promotion scope

- **Goal and steps.** Report each measured cell with correctness, latency, host/device memory, full cost and any uncovered stages. Recommend an operation-specific CPU/GPU disposition and draft a separate implementation proposal only for cells that qualify.
- **Dependencies and mode.** TASK-039 evidence or a documented blocker. Test engineer. Covers GPU-003 through GPU-007.
- **Risk.** Medium. A kernel-only win, unrepresentative basis or uncertain sample can lead to a poor production profile.
- **Verification.** Apply the frozen criteria to paired runs and audit receipts against native device IDs, scope, budget and cleanup. Connect each recommended cell to its supporting evidence.
- **Backout.** Retain the CPU disposition for unqualified cells.
- **Change budget.** 1 spec file, 0 symbols, interface policy `none`.

```text
^spec/physics-engines/gpu-discovery/results\.md$
```

## Definition of Done Checklist

- [x] Owner reviews the requirements, design and launch scope.
- [x] Fixture, reference and image identities are pinned and CPU preparation passes.
- [x] Live placement, compatibility and any Runpod quote are checked before submission.
- [x] Independent CPU cutoff comparisons cover the tested scqubits operators. The eight-thread CPU reference for the 28-qubit qsim fixture fits the trial deadline.
- [x] The four-cell RTX 3060 selected-probability screen has same-worker CPU and CUDA receipts with five correct pairs per cell.
- [x] A repeat on the same resource profile used OpenQASM 2 for all four cells and two seed bases, with 40 correct pairs and SkyPilot teardown verified.
- [x] The larger dense scqubits A100 screen covered the D2048 operator and D4096/D4225 eigenpair fixtures with 15 correct eight-thread CPU/GPU pairs. All three missed the speed criterion.
- [x] The exact staged qsim CUDA candidate passed the bit-order control and all six paired probability runs. The scheduler allocation and the native CUDA module were verified, and teardown was confirmed.
- [x] Complete cold and ready-worker API timings for both designated qsim cells, including the durable queue, replay and cleanup checks.
- [x] The [held production release](https://github.com/Wehden/wqs-quantum-sim/actions/runs/46343772651) passed for main commit `57ed3b4` on 2026-11-29 Pacific. CD verified a fresh backup before the canary. SkyPilot selected an RTX 5060 Ti, native CUDA matched all 64 reference probabilities, and SkyPilot confirmed retirement. All 21 CPU cases passed and admission reopened.
- [x] Record the [matched 24- and 26-qubit sampling results](results.md#matched-sampling-confirmation-december-12). Both remain on CPU. The retained samples passed numerical checks, and the original job failed VRAM telemetry validation.
- [x] Close the remaining scqubits sparse and larger-basis tiers and wider qsim cells with audited evidence: scqubits sparse is closed as disqualified from prior A100 failures; scqubits dense is closed on CPU after D8192 Fluxonium hit a ≤1.06× Amdahl ceiling (D8281 FluxQubit unreached at the 40-minute phase cap and deferred as unmeasured); qsim 28q (depth-60 probabilities and 4,096-shot sampling) and 30q (depth-60 probabilities) are recorded as measured >26-qubit candidates deferred to any future admission design. GPU routing remains behind the evidence and acceptance requirements for each cell.
- [x] Every owned allocation is reconciled. The quote-based estimate is below the cap, including the ancillary allowance. The provider invoice was unavailable through SkyPilot.
- [x] Results and remaining qualification work are recorded for owner review.

## Execution Notes (tooling, environment, checkpoints)

The [results](results.md) record the completed screening cells and gaps. The internal RTX 3060 confirmed the frozen 26-qubit case with 20 pairs, and the 24-qubit control missed the speed criterion. [Deployment plan](deployment-plan.md) covers subsequent exact-image acceptance. TASK-037 and TASK-038 produced frozen recipes, CPU controls and the executed synthetic fixtures. TASK-039 reached both combined-job phase deadlines, retained the evidence and tore down its allocation. It completed the bounded qsim confirmation for the screened CUDA case and its neighbor. TASK-040 records the resulting CPU/GPU disposition for owner review.

Use current main and standalone fixtures under the task leases. Keep shared reporting with the coordinator. Existing production suites remain independent. Use the existing SkyPilot authority for all discovery GPU work and retain private run records without committing credentials, provider identifiers or hostnames. Report launch and teardown ID mismatches before further requests.

## Traceability (REQ IDs -> TASK IDs)

| Requirements | Tasks |
| --- | --- |
| GPU-001, GPU-002 | TASK-039, TASK-047, TASK-048 |
| GPU-003 | TASK-037, TASK-039, TASK-040, TASK-046, TASK-048, TASK-049 |
| GPU-004 | TASK-038, TASK-039, TASK-040, TASK-046, TASK-047, TASK-048, TASK-049 |
| GPU-005 | TASK-037, TASK-038, TASK-039, TASK-040, TASK-046, TASK-047, TASK-048, TASK-049 |
| GPU-006, GPU-007 | TASK-039, TASK-040, TASK-047, TASK-048, TASK-049 |
| GPU-004, GPU-005, GPU-007, PHY-019 | [QSIM-CUDA-001 through QSIM-CUDA-004](deployment-plan.md#canary-tasks-and-evidence) |

## Final wrap-up batch (Option B, 2026-12-26)

**Provenance:** Owner approved Gate 0 Option B on 2026-12-26 under a bounded System2 plan reusing the approved [context](context.md), [requirements](requirements.md), [design](design.md), and [run sheet](run-sheet.md). Production APIs, schemas, credentials, routing, and backup/release gates remain unchanged.

### TASK-046 Prepare wide-circuit qsim and 8K scqubits discovery harnesses — Completed (2026-12-26)

- **Status.** Completed. Extended `tests/fixtures/physics/gpu-qsim/` and `tests/fixtures/physics/gpu-scqubits/` with wide-circuit and 8K discovery modes plus offline tests, and compiled the pinned SM-8.0 `qsimcirq 0.22.1` wheel (SHA-256 `f15ea22661d75c1e82e04d50966b098477bdb4fd490e876a0c0f2266f4b72a81`, `cuobjdump` verified `sm_80` cubin).
- **Goal and steps.** Extend the private discovery fixtures within their existing file leases to run the remaining unmeasured cells without altering production code or existing ≤26-qubit tests:
  - In `tests/fixtures/physics/gpu-qsim/`: add a discovery-only wide mode supporting `cases.json` entries `#6` (QASM2 28q depth-60 probabilities), `#10` (QASM2 28q depth-60 4,096-shot sampling), and `#7` (QASM3 30q depth-60 probabilities) with worker-local 8-thread CPU references, native CUDA attribution, and VRAM telemetry while keeping all existing ≤26-qubit sampling tests green.
  - In `tests/fixtures/physics/gpu-scqubits/`: add the conditional 8K cases (`Fluxonium` cutoff 8192 and `FluxQubit` `ncut` 45, 32 eigenpairs) to `cases.json`, allow fallback to the 8-thread `cpu-dense` reference when 1-thread times out, and support a configurable per-trial timeout (up to 300 s) for 8K trials.
  - Build a pinned `qsimcirq-0.22.1` wheel with `CUDAARCHS="80-real"` (A100) into ignored `var/` scratch for the Runpod bundle (the existing cluster `worker-qsim-cuda` image targets SM 7.0/8.6/12.0 and covers the internal lane).
- **Dependencies and mode.** Gate 4 approval. Executor + test-engineer. Covers GPU-003, GPU-004, GPU-005, GPU-007.
- **Risk.** Medium. Must preserve existing sampling fixture tests and exact numerical checks.
- **Verification.** Offline pytest/unittest on both fixture suites plus local CPU smoke check of the added fixture modes; record source and wheel SHA-256 digests.
- **Backout.** Revert fixture changes; no cluster resources touched.
- **Write lease.** `^tests/fixtures/physics/(gpu-qsim|gpu-scqubits)/.*$` (plus ignored `var/` scratch).

### TASK-047 Execute internal 28-qubit qsim Managed Job — Completed (2026-12-26)

- **Status.** Completed via internal Managed Job `492` (`SUCCEEDED`, RTX 5060 Ti, 1,406.40 s controller elapsed, $0 cloud spend, zero remaining owned pods). Audited receipts in private `var/gpu-discovery/task-047/` verified 5/5 pairs for Case `#6` (10.31×) and Case `#10` (2.71×), CUPTI kernel traces (300 and 813 kernels, 0 dropped), and NVML peak VRAM (2,264 MiB; `wqs_vram.so` absent in pinned image). See [Internal 28-qubit qsim screen, December 26](results.md#internal-28-qubit-qsim-screen-december-26).
- **Goal and steps.** Refresh the live Grafana catalog (`model-gpu-inventory`) and `sky gpus list --infra k8s`, then submit one non-preempting SkyPilot Managed Job (`sky jobs launch` on internal Kubernetes, offering unordered `RTX3060`, `RTX5060TI`, `RTX5080` — excluding Ollama-reserved `V100` — with 8 vCPU, 16 GB RAM, 30 GB disk, no node/UUID pins). Run 5 paired fresh-child trials each for Case `#6` (28q depth-60 probabilities) and Case `#10` (28q depth-60 4,096-shot sampling), plus kernel-execution replay and VRAM telemetry. Collect receipts to private `var/gpu-discovery/` and confirm Managed Job completion and pod retirement.
- **Dependencies and mode.** TASK-046 complete. Executor. Covers GPU-001, GPU-004, GPU-005, GPU-006, GPU-007.
- **Risk.** Medium. Shared internal GPUs (`RTX3060` / `RTX5060TI`) may show transient capacity or host-RAM contention.
- **Verification.** Managed Job terminal `SUCCEEDED` (or documented refusal), verified numerical/shape/kernel/VRAM receipts, zero remaining owned pods, \$0 cloud spend.
- **Backout.** Cancel via `sky jobs cancel`, verify zero owned pods, retain partial receipts.
- **Write lease.** None (private `var/gpu-discovery/` receipts only).

### TASK-048 Execute bounded Runpod A100-80GB Managed Job (30q qsim + 8K scqubits) — Completed (2026-12-26)

- **Status.** Completed via Runpod Managed Jobs `493` (early exit on host-RAM formatting, 150.36 s, $0.07) and `494` (3,376.77 s, $1.68; total $1.75 at $1.79/hr, cumulative round estimate $10.40 vs $25.00 cap; zero active allocations confirmed). Audited receipts in private `var/gpu-discovery/task-048/` verified 5/5 pairs for Case `#7` (30q depth-60 probabilities, 24.26×, 331 CUPTI kernels, 8,192.03 MiB exact `wqs_vram.so` peak), 3/3 CPU8 passes / 3/3 GPU timeouts at 360 s for Case `#14` (`Fluxonium D8192`, ≤1.06× Amdahl ceiling), and Case `#15` (`FluxQubit D8281`) deferred as unreached at the 40-minute phase cap. See [Runpod A100-80GB 30-qubit qsim and 8K scqubits screen, December 26](results.md#runpod-a100-80gb-30-qubit-qsim-and-8k-scqubits-screen-december-26).
- **Goal and steps.** Re-verify Runpod `A100-80GB` pricing ($\le\$2.50/\text{hr}$, currently $\$1.79/\text{hr}$) and zero active owned GPU jobs. Submit one bounded Runpod `A100-80GB` Managed Job (8 vCPU, $\ge 64$ GB RAM, 50 GB disk, 90-minute hard cutoff; estimated compute $\approx\$2.70$, cumulative round total $\approx\$11.35$ against the $\$25$ cap) using a pinned public CUDA 12.8 image and `file_mounts` carrying the SM-8.0 `qsimcirq` wheel and frozen fixtures:
  - Case `#7`: QASM3 30q depth-60 `basis_probabilities` (5 paired fresh-child CPU8 vs CUDA trials + kernel proof and VRAM peak).
  - Conditional 8K `scqubits` dense tier: `Fluxonium D8192` and `FluxQubit D8281`, 32 eigenpairs (5 paired fresh-child CPU8 vs CuPy dense trials + CUDA event timing and VRAM peak).
  Stream/export receipts to private `var/gpu-discovery/` before teardown and confirm termination via `sky jobs queue --all-users` and `sky status --all-users`.
- **Dependencies and mode.** TASK-046 and TASK-047 complete (at most one owned GPU allocation at a time). Executor. Covers GPU-001 through GPU-007.
- **Risk.** High. Paid Runpod compute; requires strict 90-minute cutoff, verified teardown, and reconciled spend.
- **Verification.** Verified numerical/device/memory receipts for completed cells, explicit recording of any timeout/limit, confirmed zero lingering Runpod allocation, reconciled quote-based spend under the \$25 cap.
- **Backout.** Immediate `sky jobs cancel` / teardown verification on stall or budget boundary; retain partial receipts.
- **Write lease.** None (private `var/gpu-discovery/` receipts only).

### TASK-049 Audit results, close GPU discovery spec, and run final review — Audit & Spec Closeout Complete (2026-12-26)

- **Status.** Independent receipt audit, `results.md` / `tasks.md` / `spec/README.md` closeout, and full repository CI verification completed; awaiting final independent `code-reviewer` sign-off and Gate 5 closure.

- **Goal and steps.** Audit all private receipts from TASK-047 and TASK-048 against `GPU-001`–`GPU-007` and the 1.5× / 0.5 s / p90 promotion criteria. Record sanitized results, final per-cell CPU/GPU dispositions (including closing `scqubits` sparse as disqualified from prior A100 failures), allocation/cost ledger, and teardown verification in `results.md`. Check off the remaining DoD item in `tasks.md` and update `spec/README.md`. Run `bash tools/ci/check.sh` and independent `code-reviewer` final review before Gate 5.
- **Dependencies and mode.** TASK-047 and TASK-048 complete. Test-engineer + code-reviewer. Covers GPU-003 through GPU-007.
- **Risk.** Low. Documentation and test verification only.
- **Verification.** Passing `bash tools/ci/check.sh`, clean `code-reviewer` final review, verified traceability across `results.md`, `tasks.md`, and `spec/README.md`.
- **Backout.** Revert spec edits.
- **Write lease.** `^spec/(README\.md|physics-engines/gpu-discovery/(results|tasks)\.md)$`.
