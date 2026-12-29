# 28-Qubit `CUPTI_MEMORY2`-Traced Confirmation Report (`GPUR-T06`)

**Status:** Passed (2026-12-28 to 2026-12-29). Completes Increment 2 Gate 1 (`GPUR-T06` in [tasks.md](tasks.md)), satisfying the pre-release 20-pair `CUPTI_MEMORY2` process-VRAM confirmation requirement under `GPUR-007`, `GPUR-008`, and `GPUR-010` in [requirements.md](requirements.md) and [design.md](design.md). Freezes the sanitized 28-qubit probability acceptance reference in [cuda_28q_release_reference.json](../../../qsim/cuda_28q_release_reference.json).

## Executive Summary

Both 28-qubit depth-60 workloads passed 20/20 paired fresh-child trials against 8-thread `qsimcirq.qsim_avx512` inside the Increment 1 live-verified `worker-qsim-cuda` image on an internal 16 GiB non-V100 GPU (`NVIDIA GeForce RTX 5080`, compute capability `12.0`), with `$0.00` cloud spend and verified teardown:

| Cell (28q depth-60 `qasm3`) | Pairs | Parity / Statistical Bound | Fresh-Child Median (CPU8 AVX-512 vs CUDA) | Traced Process VRAM (`wqs_vram.so`) | Host RSS Peak (CUDA vs CPU8) | Gate Disposition |
| --- | ---: | --- | --- | ---: | --- | --- |
| `basis_probabilities` (`f=4`, 64 bitstrings) | 20/20 | Max `2^28`-scaled err `7.006e-06` (`<= 1e-3`); raw `2.610e-14` | `27.022 s` vs `4.973 s` (**`5.433×`**, saving `22.049 s`) | `2,048.033 MiB` (`0` drops) | `409.52 MiB` vs `2,269.06 MiB` | **Pass** (latency + size extension) |
| `sample` (`f=2`, 4,096 shots/trial) | 20/20 | 99% simultaneous bound `1.714 pp` (`<= 5.0 pp`, 55 observables) | `65.709 s` vs `46.267 s` (**`1.420×`**, saving `19.443 s`) | `2,048.313 MiB` (`0` drops) | `409.49 MiB` vs `2,268.77 MiB` | **Pass** (size extension; see note below) |

- **VRAM safety envelope:** Exact `CUPTI_MEMORY2` process peaks were `2,048.033 MiB` (`basis_probabilities`) and `2,048.313 MiB` (`sample`)—consistent with one single-precision 28-qubit state vector (`2^28 * 8 bytes = 2,048 MiB`) plus negligible runtime overhead. Every trial cleared the `4,096 MiB` `qsim-gpu-28q-v1` pre-execution free-VRAM floor by more than `10.5 GiB` with zero observed post-run memory leak.
- **Sampling comparator note:** On this AVX-512 host, 28-qubit 4,096-shot sampling achieved `1.420×` fresh-child speedup (`1.457×` native solve) against 8-thread AVX-512, compared to `2.71×` against an 8-thread AVX2 host during discovery. Under `GPUR-008` and [design.md](design.md), 28-qubit sampling qualifies cleanly as a **size-extension cell**: production CPU workers remain capped at `<= 26` qubits and `RLIMIT_AS = 3 GiB` (28-qubit CPU execution consumes `2,268.77 MiB` RSS and exceeds a `3 GiB` virtual address-space limit), whereas CUDA executes within `409.49 MiB` host RSS and `2,048.313 MiB` traced VRAM.
- **Unblocked work:** `GPUR-T06` is complete and unblocks Increment 2 implementation (`GPUR-T07`). Public `>26`-qubit admission remains disabled (`QSIM_GPU_28Q_ENABLED=0`, `QSIM_GPU_30Q_ENABLED=0`) until `GPUR-T07` and live held-release exact-image acceptance (`GPUR-T08`) pass.

## Execution Envelope & Provenance

All measurements ran inside a single non-pinning internal SkyPilot Managed Job on internal Kubernetes after cluster preflight checks:

- **Placement & policy compliance (`GPUR-004`):** Requested `gpus: 1` via unordered `any_of: ["RTX5060TI", "RTX5080"]` (excluding reserved V100 serving GPUs; zero hostname, IP, pod, node-affinity, or GPU UUID pins). Pod configuration requested `cpus: 8`, `memory: 16` GiB, `use_spot: false`, `ephemeral-storage: 30G`, `set_pod_resource_limits: true`, and `automountServiceAccountToken: false`.
- **Job outcome & teardown:** Terminal status `SUCCEEDED`, `recovery_count: 0`, job duration `2,966.21 s`, controller wall time `3,005.65 s`, `$0.00` cloud spend. Post-run SkyPilot queue, status, and GPU inventory checks confirmed zero remaining owned allocations.
- **Image & native runtime provenance (`GPUR-003`):**
  - Worker image: Increment 1 live-verified `worker-qsim-cuda@sha256:970415d1507566c670e985d39fc0d14c7c82dd813d64f8def80f34dbedb448aa`.
  - Native CUDA module: `qsimcirq.qsim_cuda`, `native_sha256 = 82a70dbf6fb9ebb8744c4fc70288afea9655ac453eeb213d891d5fcdfb59edf2` (verified inside `sys.prefix`).
  - Native CPU comparator: 8-thread `qsimcirq.qsim_avx512`, `native_sha256 = 46e01a073188e91720bf5c95f4cd626c45afa4c4a89d570a1ac77fabaa88b424`.
  - Runtime stack: Python `3.12.14`, `qsimcirq 0.22.1`, `cirq-core 1.7.0`, `numpy 2.5.5`.
  - Assigned accelerator: `NVIDIA GeForce RTX 5080`, compute capability `12.0`, CUDA driver API `13020`, `15,838.75 MiB` usable CUDA VRAM.
- **Containment (`GPUR-005`):** Verified on every CUDA child process: UID `1000`, `RLIMIT_AS` omitted, `RLIMIT_FSIZE = 12 MiB`, `RLIMIT_CORE = 0`, `qsim.worker._runtime_policy()` passed, and `qsim_cuda` resolved inside `sys.prefix`.
- **Driver scope note:** Because Increment 1's `worker-qsim-cuda` image still enforces `quantum <= 26` in `qsim/qasm_adapter.py` until `GPUR-T07`, the confirmation driver invoked Cirq `QasmParser`, `qsimcirq.QSimSimulator`, and `/opt/qsim/vram/wqs_vram.so` directly inside fresh unprivileged children, as specified in `GPUR-T06` ([tasks.md](tasks.md)).

## Cell 1: 28-Qubit `qasm3` `basis_probabilities`

- **Workload:** 28-qubit depth-60 OpenQASM 3 circuit (`55,991` chars, `810` `cx` gates), `max_fused_gate_size = 4` (`f=4`), `64` big-endian bitstrings, `20` interleaved fresh-child CPU/CUDA pairs, seed `184`, `10,000` paired bootstrap resamples.
- **Frozen reference ([cuda_28q_release_reference.json](../../../qsim/cuda_28q_release_reference.json)):**
  - `circuit_sha256`: `28b70f4f5432939ada68df86ee582574d27feef1541a5f59afb11748e40bb3f8`
  - `request_sha256`: `334fceedfd2eb8dab0a4b278ff1609a0315ab43a3b460eb25c4b3eaf284c6f76`
  - `source_artifact_sha256`: `6e1525681421752c1cd3854b2a3c6ca01c36d1220c66544d56b1801c4eb90914`

### Numerical Parity (`20/20` Passed)

| Metric | Observed Maximum | Acceptance Criterion (`GPUR-007`) | Result |
| --- | ---: | --- | --- |
| Max abs amplitude error | `2.561e-10` (`2^14`-scaled: `4.196e-06`) | Reference parity | Pass |
| Max abs raw probability error | `2.610e-14` | `<= 2e-6 + 2e-4 * \|ref\|` | Pass |
| Max `2^28`-scaled probability error | `7.006e-06` | `atol=1e-3, rtol=3e-3` | Pass |
| CPU repeat drift across 20 trials | `0.0` | Deterministic reference | Pass |

### Latency, Memory & Kernel Attribution

| Metric | CPU8 AVX-512 | CUDA (`RTX 5080`) | Comparison / Notes |
| --- | ---: | ---: | --- |
| Fresh-child median / p90 | `27.022 s / 27.138 s` | `4.973 s / 4.979 s` | **`5.433×`** (95% CI `5.427×–5.482×`); saves **`22.049 s`** (95% CI `22.024–22.106 s`) |
| Native solve median / p90 | `23.862 s / 23.969 s` | `1.626 s / 1.627 s` | **`14.677×`** native solve speedup |
| Traced process VRAM (`wqs_vram.so`, `CUPTI_MEMORY2`) | n/a | `2,147,517,824` bytes (`2,048.033 MiB`) | `20/20` measured, `4` events/trial, `0` drops |
| `cuMemGetInfo_v2` free VRAM (before -> after) | n/a | `14,865.562–14,928.062 MiB` -> `14,865.500–14,928.625 MiB` | `20/20 >= 4,096 MiB` floor; no memory leak |
| NVML peak VRAM / utilization | n/a | `3,046 MiB` (`19.2%`) / `100%` util | Includes CUDA driver/context overhead |
| Host RSS peak | `2,269.06 MiB` | `409.52 MiB` | `5.54×` lower host RSS on CUDA |
| Separate CUPTI `CONCURRENT_KERNEL` replay | n/a | `300` device kernels | `0` drops (independent GPU execution proof) |

## Cell 2: 28-Qubit `qasm3` `sample` (`4,096` Shots)

- **Workload:** 28-qubit depth-60 OpenQASM 3 sampling circuit (`56,015` chars), `max_fused_gate_size = 2` (`f=2`), `4,096` shots/trial, seeds `3317..3336`, `20` interleaved fresh-child CPU/CUDA pairs (`81,920` pooled shots per arm).
- **Digest:** `circuit_sha256 = f0ba759c714d5475d330bb1a73daaf0d3f48744beabbe95ac3aa11d0d9709ccb`.

### Statistical Parity (`20/20` Passed)

| Metric (55 Binary Observables, `81,920` Shots/Arm) | Observed Value | Acceptance Criterion (`GPUR-007`) | Result |
| --- | ---: | --- | --- |
| Max abs observable delta | `0.001514` | — | — |
| 99% Bonferroni Hoeffding radius | `0.015624` | — | — |
| Simultaneous 99% upper bound | **`0.017138` (`1.714 pp`)** | `<= 5.0 pp` (`0.05`) | Pass |

### Latency, Memory & Kernel Attribution

| Metric | CPU8 AVX-512 | CUDA (`RTX 5080`) | Comparison / Notes |
| --- | ---: | ---: | --- |
| Fresh-child median / p90 | `65.709 s / 65.844 s` | `46.267 s / 46.290 s` | **`1.420×`** vs AVX-512 (95% CI `1.419×–1.422×`); saves **`19.443 s`** |
| Native solve comparison | — | — | **`1.457×`** native solve speedup; saves **`19.623 s`** |
| Traced process VRAM (`wqs_vram.so`, `CUPTI_MEMORY2`) | n/a | `2,147,811,336` bytes (`2,048.313 MiB`) | `20/20` measured, `6` events/trial, `0` drops |
| `cuMemGetInfo_v2` free VRAM (before -> after) | n/a | `14,907.562–14,925.188 MiB` -> `14,873.750–14,925.188 MiB` | `20/20 >= 4,096 MiB` floor; no memory leak |
| NVML peak VRAM / utilization | n/a | `3,015 MiB` (`19.0%`) / `100%` util | Includes CUDA driver/context overhead |
| Host RSS peak | `2,268.77 MiB` | `409.49 MiB` | `5.54×` lower host RSS on CUDA |
| Separate CUPTI `CONCURRENT_KERNEL` replay | n/a | `813` device kernels | `0` drops (independent GPU execution proof) |

**Size-extension rationale (`GPUR-008`):** Although the fresh-child ratio on this AVX-512 host (`1.420×`) is smaller than the discovery screen against an 8-thread AVX2 host (`2.71×`), 28-qubit sampling is admitted under `qsim-gpu-28q-v1` strictly as a **size-extension tier** with no production CPU path. Production CPU workers retain `max_qubits = 26` and `RLIMIT_AS = 3 GiB`, which cannot host a 28-qubit state vector (`2,268.77 MiB` RSS alone, virtual footprint `> 3 GiB`). CUDA completes 4,096-shot 28-qubit sampling in `409.49 MiB` host RSS and `2,048.313 MiB` traced device VRAM while remaining `19.443 s` faster than an unconstrained 8-thread AVX-512 process.

## Gate Verification & Privacy Disposition

| Gate Criterion (`GPUR-T06`, `GPUR-007`, `GPUR-008`, `GPUR-010`) | Status | Evidence |
| --- | --- | --- |
| 20/20 paired 28q `basis_probabilities` parity & frozen reference | **Pass** | Max `2^28`-scaled err `7.006e-06`, raw `2.610e-14`; frozen in [cuda_28q_release_reference.json](../../../qsim/cuda_28q_release_reference.json) |
| 20/20 paired 28q `sample` (`4,096` shots) distribution bound | **Pass** | Simultaneous 99% upper bound `1.714 pp <= 5.0 pp` across `55` observables |
| `wqs_vram.so` (`CUPTI_MEMORY2`) exact process-VRAM trace & headroom | **Pass** | `2,048.033 MiB` / `2,048.313 MiB` peaks (`0` drops); `40/40` trials `>= 4,096 MiB` free VRAM floor; no leak |
| Independent GPU kernel execution & worker containment | **Pass** | `300` and `813` CUPTI `CONCURRENT_KERNEL` events (`0` drops); UID `1000`, `RLIMIT_AS` omitted, `RLIMIT_FSIZE=12 MiB`, `RLIMIT_CORE=0`, `_runtime_policy()` passed |
| Non-pinning Managed Jobs placement, `$0` spend, clean teardown | **Pass** | Unordered `any_of: ["RTX5060TI", "RTX5080"]`, `$0.00` cloud spend, `SUCCEEDED` (`recovery_count: 0`), zero remaining owned allocations |
| Repository privacy hygiene (`GPUR-010`) | **Pass** | Raw receipts, Managed Job IDs, placement logs, and internal infrastructure metadata are retained solely in private ignored `var/gpu-routing/28q-confirmation/` and excluded from Git |
