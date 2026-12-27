# GPU discovery results

**Status:** Discovery closed on 2026-12-26. Initial A100 screening and targeted confirmation were recorded on 2026-11-22 (source baseline `cb3e557459421e6b4f33e5b412b50719609ac55b`), followed by internal RTX 3060 confirmation on 2026-11-25, matched-depth and 4K scqubits screens on 2026-11-26, exact-image and API screens on 2026-11-27, sampling screens/confirmations on 2026-12-01 through 2026-12-12, and the final 28-qubit, 30-qubit, and 8K wrap-up screens on 2026-12-26. See [Final discovery disposition](#final-discovery-disposition) for the closing per-cell decisions.

The [December 9 sampling screen](#managed-jobs-sampling-screen-december-9)
found a CUDA speedup on the 26-qubit case. It is the first candidate for
[GPU-by-default sampling](requirements.md#sampling-confirmation).

## Placement and provenance

SkyPilot reported four allocatable V100 slots. Host telemetry showed one actual 16 GiB V100 with an existing process using about 8.1 GiB, and the idle RTX 3060 had 12 GiB. Neither met the reviewed internal allocation requirements. All GPU work used the existing SkyPilot authority. The owned Runpod attempts used one quoted Secure A100 at $1.79/hour. A custom-image attempt stalled at provisioning and its registry returned HTTP 401 to an anonymous pull. That attempt was canceled and removed. A public standard-image attempt found no US capacity. A subsequent SkyPilot request acquired one Secure A100 in Canada.

The successful allocation reported an NVIDIA A100 80 GB PCIe with 81,920 MiB VRAM and NVIDIA driver 595.112.07. The public Runpod base was pinned to `sha256:ffe1c3b1ec997f7eaaef8561c2a701792c79ece19754d528222a14ee25d24cb0`. SkyPilot transferred a hashed bundle containing synthetic fixtures, a discovery copy of the QASM adapter with only the width guard lifted to 30, and a wheel built from qsim `v0.22.1` (`8d7150a7f796e8f7ebbf7587e67e80ed2674a5d0`). The qsim wheel hash was `66407dddcd86812e5c1c03ee2825db773b8d3216bb6133e34794fb79b5ecd822`. Exact artifact, allocation and request details are retained privately. The run evaluated scqubits 4.3.1, CuPy 14.2.0 and qsimcirq 0.22.1 at the approved large discovery tier.

The discovery task used one unprivileged child at a time and capped its address space at 48 GiB, output at 12 MiB and each trial at 120 seconds. It checked host and device resource bounds before running a cell. The trial RSS and sampled device-memory peaks below describe this A100 worker. The internal V100 remains untested.

## CPU preparation

The immutable dependency base from [TASK-005](../discovery/gpu.md) supplies scqubits and the Python runtime. The qsim build recipe pins CUDA 12.8.1 and compiles the CPU, native CUDA and cuStateVec modules from the same source. The worker used the resulting wheel and the frozen fixture bundle. The local CPU preparation passed 13 scqubits arms and 10 qsim arms. qsim CPU preparation included both OpenQASM dialects, asymmetric bit order, exact deterministic samples and a 24-qubit random circuit. Direct CUDA and cuStateVec mode requests on a CPU-only system raised a CUDA initialization error. The repository CI script also passed locally in a Bookworm container with 2,198 Python tests and three console tests. The workstation run hit a glibc static thread-local storage error loading the packaged OpenMP library.

| Fixture | Driver SHA-256 | Manifest SHA-256 |
| --- | --- | --- |
| scqubits | `13f22a4383a33bb77409d6a3f76ed0cf4a60d780be70e63deecae12a5d228268` | `4e8374390da87d76811ed4dc8a06304c03cc668d19e505f519e88e7dc1e011d8` |
| qsim | `fc629d404757729a6d03bad0c9543e497dccac698283b46f251395547307864e` | `f92ff96b8670b2cd69c3d9c1bde72e2d262200861974caa53771a0095e4dfcc2` |

## scqubits outcome

Dense CuPy executed native device operations and met the selected numerical checks on the completed cells. The GPU arm used one CPU thread. The comparison selects the fastest correct CPU arm from one-thread and eight-thread SciPy methods, including structure-aware methods where supported. Fresh-child time includes imports, model construction, solve and encoding. Provisioning and API latency are separate.

| Fixture | Completed pairs | Fastest CPU median | Dense GPU median | Result |
| --- | ---: | ---: | ---: | --- |
| Transmon D61, 8 eigenpairs | 5 | 4.90 s | 5.74 s | GPU slower |
| Transmon D511, 8 eigenpairs | 5 | 4.92 s | 5.76 s | GPU slower |
| Fluxonium D512, 32 levels and operator | 5 | 5.01 s | 6.17 s | GPU slower |
| Fluxonium D1024, 8 eigenvalues | 5 | 5.51 s | 8.31 s | GPU slower |
| Fluxonium D2048, 32 levels and operator | 5 | 8.91 s | 27.93 s | GPU slower |
| FluxQubit D441, 32 levels and operator | 5 | 4.93 s | 5.76 s | GPU slower |
| FluxQubit D1089, 8 eigenvalues | 5 | 5.04 s | 5.87 s | GPU slower |
| FluxQubit D2025, 32 levels and operator | 5 | 5.51 s | 6.23 s | GPU slower |
| High-ratio Fluxonium D1024, 32 levels and operator | 5 | 5.57 s | 8.65 s | GPU slower |

Peak sampled device memory across the scqubits lane was 849 MiB. The largest observed host RSS among the completed GPU cells was 1,186 MiB. Fluxonium D2048 showed a GPU solve median of 0.258 s versus 0.293 s in the fastest CPU arm. Construction and fresh process startup account for most of the latency. The sparse GPU solver failed the D511 Transmon energy tolerance on all five trials, missing a selected eigenvalue by about 0.00028 GHz. FluxQubit sparse trials failed with `CUSPARSE_STATUS_NOT_SUPPORTED`. These cells do not qualify.

The independent CPU cutoff check found a 649 Hz maximum shift among the first 32 FluxQubit transition energies from D441 to D1089. The shift from D1089 to D2025 was below a millihertz for that fixture. For the pinned high-ratio Fluxonium fixture, the CPU energies at D1024 and D2048 agreed within a millihertz. The separate cutoff check below adds operator convergence for these fixtures.

The run reached the 26-minute scqubits phase deadline. The high-ratio D2048 and 4K cells did not complete five pairs. The conditional 8K tier was not started. Keep CPU for the tested cells. Any further Fluxonium trial should include a GPU arm with threaded host Hamiltonian construction. The recorded GPU arm used one host thread and does not establish the speed of that alternate profile.

## qsim outcome

The timings compare five fresh children per arm after worker provisioning. The GPU arm used one host thread and the fastest passing CPU arm used two or eight threads. Both arms include imports, QASM preparation, native execution and output encoding. They use identical fusion and inputs. API latency and SkyPilot dispatch are excluded.

The eight-qubit controls verified output ordering and deterministic terminal measurement. Both GPU backends met the simultaneous 99% confidence bound on the 4,096-shot GHZ control. The 256-shot deterministic control matched its analytic output exactly. Its generic pooled confidence interval was too wide to establish the stochastic equivalence bound.

The 24-qubit probability case took about 6.9 s across all three backends. Native CUDA lowered the solve median from 0.621 s to 0.040 s, but process startup dominated. The 26-qubit, depth-60 probability case cleared the five-pair latency threshold in both GPU modes. Both matched the CPU amplitudes and probabilities. In CUDA, the native stage took 0.340 s versus 7.424 s on the eight-thread CPU arm. CUDA's full median was 7.401 s versus 13.930 s and the sample p90 was 7.571 s versus 14.229 s. The CUDA arm reached 939 MiB sampled VRAM and 578 MiB host RSS.

The qsim probes recorded the selected native module and its SHA-256, synchronized the device after native execution and sampled device activity in the single assigned-GPU child interval. This established backend attribution for the screen. Separate kernel traces are required for full qualification.

At 28 qubits and depth 60, the two-thread CPU reference timed out in all five trials. The eight-thread CPU and GPU children returned outputs, but the benchmark could not verify them against the frozen reference. This leaves the case unqualified and distinguishes a missing comparator from a numerical discrepancy.

| Case and operation | CPU median | CUDA median | cuStateVec median | Verification |
| --- | ---: | ---: | ---: | --- |
| QASM2 8q control, probabilities | 6.33 s | 6.82 s | 6.88 s | Selected amplitudes and probabilities agreed |
| QASM3 8q control, probabilities | 6.18 s | 6.76 s | 6.75 s | Selected amplitudes and probabilities agreed |
| QASM2 8q control, 256 samples | 6.27 s | 6.84 s | 6.82 s | Exact deterministic support passed |
| QASM3 8q GHZ, 4,096 samples | 6.28 s | 6.83 s | 6.86 s | Distribution bound passed |
| QASM2 24q random, probabilities, depth 20 | 6.93 s | 6.97 s | 6.93 s | Selected amplitudes and probabilities agreed |
| QASM3 26q random, probabilities, depth 60 | 13.93 s | 7.40 s | 7.44 s | Selected amplitudes and probabilities agreed |
| QASM2 28q random, probabilities, depth 60 | n/a | n/a | n/a | Incomplete paired verification |
| QASM2 24q random, 256 samples, depth 20 | 7.14 s | 9.22 s | 7.06 s | Distribution bound remains open |
| QASM3 26q random, 4,096 samples, depth 20 | n/a | n/a | n/a | Incomplete paired verification |
| QASM3 28q GHZ, 4,096 samples | 9.07 s | 43.57 s | 6.89 s | Distribution bound passed |

The qsim phase reached its 43-minute deadline after one verified 26-qubit random sampling trial per arm. It did not reach the 30-qubit selected probabilities or the 28-qubit random 4,096-shot samples. The 28-qubit GHZ check verified terminal sampling on both GPU backends. CUDA was slower than CPU and cuStateVec's 1.32× improvement did not reach the latency threshold. The 24-qubit random 256-shot case passed output-shape checks but had insufficient sample count for the distribution bound. Neither sampling backend qualified for promotion.

The combined job ended with both phase deadlines reached and SkyPilot status `FAILED`. Completed-cell evidence was collected before teardown. Neither phase achieved full matrix coverage.

## qsim confirmation

The best passing screening candidate is native CUDA on the frozen QASM3 26-qubit, depth-60 probability case. Confirmation repeats that cell and the verified QASM2 24-qubit, depth-20 neighbor on the same A100 profile. The frozen comparator is the eight-thread CPU arm for both cases, selected from the screening runs. The two cases change depth as well as width.

The 26-qubit case passed 20 of 20 paired comparisons. The median fresh-child time was 13.996 s on CPU and 7.389 s on CUDA. The corresponding p90s were 14.205 s and 7.550 s. The 10,000-resample paired bootstrap gave a 95% interval of 1.87× to 1.92× for the median ratio and 6.51 s to 6.77 s for the time saved. The CUDA arm peaked at 939 MiB sampled VRAM and 579 MiB host RSS.

The 24-qubit neighbor also passed 20 of 20 comparisons. CPU took 7.044 s and CUDA took 7.067 s. Their p90s were 7.224 s and 7.153 s. The median speed ratio was 0.997× with a 95% paired interval of 0.982× to 1.015×. The CUDA arm peaked at 555 MiB sampled VRAM and 578 MiB host RSS. The confirmation job succeeded and its allocated device and library identities matched the screening profile.

## Allocation and cost

SkyPilot reported all four trial allocations terminated, and refreshed status returned an empty result for those names. The elapsed durations include setup and teardown where represented by SkyPilot. Compute estimates use the highest compatible quote, $1.79/hr, across the allowed Runpod regions.

| Attempt | SkyPilot elapsed | Quote-based compute |
| --- | ---: | ---: |
| Private-image provisioning stall | 323 s | $0.16 |
| Standard-image US capacity miss | 2 s | Less than $0.01 |
| Combined screen | 4,286 s | $2.13 |
| CUDA confirmation | 1,790 s | $0.89 |
| **Total** | **6,401 s** | **$3.18** |

SkyPilot returned zero computed cost for both regional A100 sessions. The quote-based total accounts for their full reported durations. Adding the run sheet's $3 ancillary allowance gives a $6.18 planning estimate against the $25 cap. Provider invoice charges were not available through SkyPilot. Request IDs, actual assignments, setup logs, termination receipts and the execution bundle are retained in private operator storage.

## Disposition

| Engine and operation | Decision |
| --- | --- |
| scqubits dense or sparse eigensystems | Keep CPU at tested sizes. Dense CuPy passed the completed numerical cases without a fresh-child latency win. Sparse failures and the larger basis tiers remain open. |
| qsim, selected probabilities | Retain the 26-qubit, depth-60 CUDA result as a candidate for a separate production design. The 24-qubit neighbor showed parity, and the 28-qubit case lacks a verified reference. The two fixtures cannot establish a width cutoff because depth also changed. |
| qsim, terminal measurement sampling | Keep CPU. The completed cases show no qualifying win, and the wider random circuits lack complete evidence. |

The time results apply to fresh local children on the benchmark worker. They exclude API queueing and provisioning. V100, larger basis tiers and qsim beyond the production width limit lack qualification. A production GPU profile still needs matched-depth characterization, separate kernel traces and exact-image acceptance through SkyPilot.

## Internal RTX 3060 confirmation

The owner approved this 12 GiB discovery profile on 2026-11-23 for the same 26-qubit, depth-60 probability case and its 24-qubit, depth-20 control. The physical RTX 3060 reported 12,288 MiB VRAM, zero use and no compute consumers before placement. SkyPilot placed one job on Kubernetes with one RTX 3060 and eight vCPUs. The pod rendered the requested host memory and ephemeral storage as 16 GB and 30 GB. The assigned worker used an AMD Ryzen 5 5500 and NVIDIA driver 580.178.04.

The disposable worker reused the pinned qsim wheel, inputs, seed, fusion setting and numerical checks from the A100 run. CUDA reported 11,910 MiB usable, about 97% of the physical VRAM. The 12 GiB probe now checks the physically verified model separately from the CUDA capacity and budgets from usable memory. The two- and eight-thread CPU arms and one-thread native CUDA arm ran in fresh children on the same worker. The initial 24-qubit control passed across all three arms and is excluded from timed trials.

Two base-image attempts stopped during SkyPilot bootstrap. The remote runtime selected SkyPilot 0.14.3 while the server provisioner used Ray 2.9.3. Restricting package resolution in the disposable worker before bootstrap selected the server’s SkyPilot 0.13.0 and resolved the mismatch. A subsequent attempt stopped on an OpenMP-sensitive CPU availability check. The run now checks the effective cgroup limit and the process affinity independently. The next attempt stopped at the CUDA usable-memory guard and the smoke validator’s interpreter lookup. The worker now uses the pinned interpreter for the smoke validator. All attempts used SkyPilot, and each stopped allocation was reconciled before the retry.

### First attempt and retained results

| Frozen fixture | Captured CPU/CUDA pairs | Fastest CPU median | RTX 3060 median | CPU / CUDA |
| --- | ---: | ---: | ---: | ---: |
| 26-qubit, depth-60 selected probabilities | 4 | 34.66 s | 6.35 s | 5.46× |
| 24-qubit, depth-20 startup control | 1 | 6.97 s | 5.42 s | 1.29× |

Every captured trial passed the selected-amplitude and probability checks. The 26-qubit CUDA arm used the native qsim module and peaked at 627 MiB sampled VRAM. Its native solve median was 0.91 s, compared with 29.65 s on the fastest CPU arm. The table reports fresh-child time and excludes placement, queueing and API overhead. CPU and CUDA ran on the same worker. The A100 run used a different host, so the ratios across the two runs do not rank the devices.

The local observer stopped during the interrupted turn. SkyPilot subsequently removed the worker. A refreshed lookup confirmed all five owned allocations were absent, and SkyPilot recorded zero cloud compute charges. The API retained the launch result and the last streamed partial benchmark snapshot. The final native job status and the remaining trial receipts were unavailable after teardown. The result remains partial and the 20-pair qualification gate is open. The repeat uses a service that streams receipts to private operator storage and attempts a final export before retiring the worker.

### Repeat with independent receipt capture

The 2026-11-25 repeat used the same bundle and exact local profile. A service
on the operator machine retained the live native job stream and collected the
final receipt. It ran independently of the interactive turn. SkyPilot used
the same Kubernetes scheduler and pinned runtime compatibility settings.

The 26-qubit case passed all 20 CPU/CUDA pairs. Fresh-child CPU and CUDA
medians were 34.60 s and 6.27 s. The two-thread CPU arm was the faster matched
comparator. The eight-thread median was 35.09 s. CPU and CUDA p90s were
35.13 s and 6.45 s. The paired 95% interval for speedup was 5.47× to 5.55×,
with 28.17 s to 28.46 s saved. CUDA solver time was 0.91 s. The worker used
the same native CUDA module as the A100 run and peaked at 627 MiB sampled VRAM
and 494 MiB host RSS.

The 24-qubit control also passed all 20 pairs. Fresh-child CPU and CUDA
medians were 7.09 s and 5.25 s, with p90s of 7.50 s and 5.37 s. The eight-thread
CPU arm was the faster comparator. The paired 95% speedup interval was
1.33× to 1.38×, below the 1.5× criterion. CUDA peaked at 243 MiB sampled VRAM.

Both fixtures passed all selected amplitude and probability comparisons. The
same-worker result confirms a speed benefit for the 26-qubit case. The A100
completed its native solve faster on a different host, with a 0.26 s median.
The different host CPU and import times matter for end-to-end latency.

The native job succeeded. Receipt capture completed before SkyPilot teardown,
and a refreshed lookup verified that the owned worker was gone. The
[deployment plan](deployment-plan.md) defines packaging and exact-image
acceptance for the bounded GPU canary.

### Native kernel evidence

A separate SkyPilot worker with the same RTX 3060 profile traced the fixed
trials without contributing any timing samples to the paired comparison.
CUPTI Python 12.8.0, CUDA bindings 12.8.0 and CUPTI 12.9.79 recorded qsim
gate kernels for both cases. The 26-qubit fixture produced 271 CUDA kernel
records with 0.874 s aggregate kernel duration, and the 24-qubit control
produced 85 with 0.069 s. The worker used the same native CUDA module and
exited successfully. The [CUPTI Activity API](https://docs.nvidia.com/cupti-python/tutorials/tutorials.html)
documents the trace method.

The confirmation and trace allocations ran for 2,124 s and 104 s
respectively in SkyPilot’s accounting. Both were terminated and returned no
cloud compute charges. Native traces and full raw result receipts remain in
private operator storage.

### Matched-depth screen

On 2026-11-26, SkyPilot placed one internal 12 GiB RTX 3060 with eight vCPUs
and 16 GB of host RAM. The device reported 12,288 MiB of physical memory,
zero use at startup and NVIDIA driver 580.178.04. The AMD Ryzen 5 5500
host ran both CPU arms. The job used the pinned qsim 0.22.1 wheel above
and discovery manifest
`fe92d68065081dd34e628539502a384e32099f2a90cf494121811032c2a553f0`.
It excluded the startup smoke from all timings.

Each fixture ran five fresh-child trials on each of the two- and eight-thread
CPU arms and the native CUDA arm. Every trial passed the selected-amplitude
and probability checks. The two-thread CPU arm had the faster median in each
cell. The ratios compare median timings on the same worker. The intervals
come from 10,000 paired bootstrap resamples within each cell.

| OpenQASM | Qubits | Depth | Verified pairs | CPU median / p90 | CUDA median / p90 | Speedup (95% interval) | Peak sampled VRAM |
| --- | ---: | ---: | ---: | --- | --- | --- | ---: |
| 2 | 24 | 20 | 5 | 7.01 / 7.21 s | 5.30 / 5.47 s | 1.32× (1.26–1.41×) | 243 MiB |
| 2 | 24 | 60 | 5 | 11.70 / 11.87 s | 5.66 / 5.92 s | 2.07× (1.96–2.14×) | 243 MiB |
| 3 | 26 | 20 | 5 | 14.89 / 14.99 s | 5.60 / 5.63 s | 2.66× (2.59–2.73×) | 627 MiB |
| 3 | 26 | 60 | 5 | 34.68 / 34.89 s | 6.33 / 6.54 s | 5.48× (5.27–5.56×) | 627 MiB |

CUDA peaked at 503 MiB host RSS. Three of the four cells cleared the 1.5×
screening threshold. Both 24-qubit circuits use OpenQASM 2 and both 26-qubit
circuits use OpenQASM 3. Each circuit seed is fixed at `481516 + width + depth`.
At both widths, the depth-60 fixture showed a greater speedup than the depth-20
fixture. A routing rule still needs replicated seeds, a common circuit dialect,
and cold and ready-worker API timings. The earlier 20-pair confirmation
remains the basis for the fixed canary.

The native job succeeded. SkyPilot terminated the owned allocation, and a
refreshed status check returned no matching worker. The full receipt was
captured before teardown. The internal session lasted 973 seconds and used no
paid cloud capacity.

### Two-seed OpenQASM 2 screen

A second internal SkyPilot allocation repeated the four cells using OpenQASM 2
throughout. The seed bases were `481516` and `961748`. The generator adds the
width and depth to each base. The frozen manifests have SHA-256 digests
`d93865f2e7b113738de28b393ec9b5e56ab599bf34d861cd6e55dade9c3fd10b`
and `5e604846284e0e1df6d8fa9498a2a82b7c7d228715e088d44fdf190992121e54`.
The same worker ran five paired trials per seed and cell. All 40 pairs passed
the same numerical and resource checks, including native CUDA attribution.

| Qubits | Depth | Base seed | Fastest CPU threads | CPU median / p90 | CUDA median / p90 | Speedup (95% interval) |
| ---: | ---: | ---: | ---: | --- | --- | --- |
| 24 | 20 | 481516 | 8 | 7.23 / 7.38 s | 5.16 / 5.46 s | 1.40× (1.31–1.44×) |
| 24 | 20 | 961748 | 2 | 6.99 / 7.25 s | 5.25 / 5.29 s | 1.33× (1.32–1.40×) |
| 24 | 60 | 481516 | 2 | 11.91 / 12.01 s | 5.64 / 5.77 s | 2.11× (2.02–2.18×) |
| 24 | 60 | 961748 | 8 | 11.61 / 11.84 s | 5.56 / 5.70 s | 2.09× (2.02–2.14×) |
| 26 | 20 | 481516 | 2 | 14.72 / 15.12 s | 5.53 / 5.60 s | 2.66× (2.59–2.75×) |
| 26 | 20 | 961748 | 8 | 14.78 / 15.04 s | 5.46 / 5.59 s | 2.71× (2.55–2.79×) |
| 26 | 60 | 481516 | 2 | 34.79 / 35.10 s | 6.34 / 6.38 s | 5.48× (5.43–5.61×) |
| 26 | 60 | 961748 | 2 | 34.56 / 35.19 s | 6.41 / 6.46 s | 5.39× (5.32–5.61×) |

The three faster cells exceeded 1.5× at both seeds. The shallow 24-qubit
cell missed the threshold both times. Peak sampled device memory was 243
MiB at 24 qubits and 627 MiB at 26 qubits. CUDA host RSS remained below
501 MiB. The native job succeeded. The full receipt was captured before
teardown, then a fresh SkyPilot query verified the allocation was absent.
The internal session lasted about 30 minutes and used no paid cloud
capacity. These times exclude API and provisioning latency.

## scqubits basis convergence with operator output

A separate CPU check computed the lowest 33 eigenpairs of the frozen models
with SciPy's EVR driver, then compared the lowest 32 after aligning phases in
their shared basis. The extra eigenpair checked the final gap. Fluxonium used
the common oscillator basis and FluxQubit used the common centered charge
grid. The comparison used scqubits 4.3.1 and SciPy 1.18.1.

| Model and dimensions | Maximum transition shift | Relative operator infinity-norm error |
| --- | ---: | ---: |
| High-ratio Fluxonium D1024 → D2048 | 0.00049 Hz | (5.65 × 10^{-13}) |
| High-ratio Fluxonium D2048 → D4096 | 0.00077 Hz | (8.77 × 10^{-13}) |
| FluxQubit D441 → D1089 | 649 Hz | (7.46 × 10^{-6}) |
| FluxQubit D1089 → D2025 | 0.000020 Hz | (5.11 × 10^{-12}) |
| FluxQubit D2025 → D4225 | 0.000028 Hz | (7.96 × 10^{-12}) |

The tested 32-level operator met the (10^{-8}) tolerance from D1024 on
high-ratio Fluxonium and from D1089 on FluxQubit. D441 missed that tolerance.
This closes operator convergence for these fixed models and operators. Larger
bases remain useful for measuring solver scaling.

## A100 large-basis scqubits screen

On 2026-11-26, the internal V100 reported about 8.1 GiB already in use.
SkyPilot placed one Secure A100 80 GB PCIe on Runpod. It reported 81,920 MiB
of physical VRAM, zero use at startup and NVIDIA driver 595.112.07. The
run used scqubits 4.3.1, CuPy 14.2.0 and the frozen scqubits manifest
listed above. It requested eight vCPUs, at least 64 GiB of host RAM and
50 GB of ephemeral storage.

The eight-thread SciPy subset solver was the fastest correct CPU arm in all
three cells. Each cell recorded five matched pairs. The probe compared
energies and aligned eigenspaces, checked eigenpair residuals and orthogonality,
and compared the transformed operator in the operator case.

| Model and returned data | CPU median / p90 | A100 median / p90 | Speedup (95% interval) |
| --- | --- | --- | --- |
| High-ratio Fluxonium D2048, 32 levels and operator | 11.41 / 11.57 s | 9.74 / 11.26 s | 1.17× (0.85–1.24×) |
| Fluxonium D4096, 32 eigenpairs | 37.25 / 51.30 s | 37.61 / 42.60 s | 0.99× (0.87–1.43×) |
| FluxQubit D4225, 32 eigenpairs | 9.87 / 11.05 s | 7.58 / 7.87 s | 1.30× (1.21–1.55×) |

The one-thread Fluxonium D4096 CPU arm reached the 120-second limit in all
five trials. Its eight-thread reference passed. All 15 eight-thread CPU/GPU
pairs met the numerical checks. None met the 1.5× median latency criterion.
Peak device occupancy sampled by NVIDIA telemetry was 2,115 MiB. Maximum
GPU-child host RSS was about 2.85 GiB. Keep the tested scqubits operations
on CPU.

The native job succeeded, and SkyPilot's refreshed status confirmed removal of
the paid allocation. SkyPilot recorded 1,679 seconds. At the $1.79/hour quote,
the run's compute estimate is $0.83. Counting all prior tracked attempts at
the conservative $2.50/hour ceiling plus the $3 ancillary allowance brings the
round's planning estimate to $8.65 against the $25 cap. The provider invoice
was unavailable through SkyPilot. Full receipts are retained privately.

## Exact staged qsim CUDA image

On 2026-11-27, SkyPilot launched an immutable qsim candidate built from the
frozen source snapshot `5010a55`. The allocated RTX 3060 exposed 12 GiB of
physical VRAM. The runtime reported about 11.63 GiB usable and 11.52 GiB free
before simulation. The realized image digest matched the staged archive.
Every CUDA child loaded the same native `qsimcirq.qsim_cuda` module.

| OpenQASM 2 case | Correct CPU/CUDA pairs | CPU median | CUDA median | Speedup | Peak sampled VRAM |
| --- | --- | --- | --- | --- | --- |
| 8-qubit bit-order control | 1 | 5.89 s | 6.85 s | 0.86× | 113 MiB |
| 24 qubits, depth 20 | 3 | 11.38 s | 6.58 s | 1.73× | 243 MiB |
| 26 qubits, depth 60 | 3 | 75.62 s | 7.65 s | 9.89× | 627 MiB |

These are fresh-child times on the same worker, using the service's CPU qsim
options and the candidate's CUDA options. The two-seed discovery used
different CPU options. The 24-qubit result is a useful control for this
package, with three pairs and a different comparator from discovery. It has
no broader admission decision. The 26-qubit case remains the fixed release
canary candidate. The timing study measures service and provisioning delays
separately.

Initial attempts reached a SkyPilot bootstrap version mismatch, a transient
private registry resolution failure, and a short-kernel utilization screen
that missed activity. The successful run used a compatible worker bootstrap
and retained device-memory and utilization samples. Numerical parity,
matching native and image identities, bounded device memory, successful
native job status, and refreshed SkyPilot teardown all passed. No Runpod
allocation was requested. The hosted package and actual release gates have
separate evidence.

## Cold and ready-worker qsim API screen

The isolated WQS service completed 52 successful timing trials on 2026-11-27.
Each case and backend had three cold SkyPilot `launch` trials and ten
ready-worker `exec` trials. The ready trials reused the same worker pod for
their cohort and started a fresh numerical child for each request. The client
timed POST through SSE completion and download of the verified NPZ. Cold
trials provisioned new workers from images already present on their nodes.

| OpenQASM 2 case | Worker state | CPU median / p90 | RTX 3060 median / p90 |
| --- | --- | --- | --- |
| 24 qubits, depth 20 | Cold | 55.60 / 58.30 s | 55.21 / 55.42 s |
| 24 qubits, depth 20 | Ready | 15.46 / 18.64 s | 18.52 / 21.51 s |
| 26 qubits, depth 60 | Cold | 101.65 / 107.58 s | 55.30 / 55.38 s |
| 26 qubits, depth 60 | Ready | 64.73 / 67.85 s | 21.60 / 21.63 s |

API admission medians were 3–4 ms. Median cold placement and setup took
38–40 seconds across the two profiles. The 26-qubit case was 1.84× faster
cold and 3.00× faster with a ready worker. The 24-qubit case had similar cold
latency and was slower on the ready GPU worker. These are comparisons of
the scheduled service profiles on different hosts. The same-host comparison
above measures fresh-child performance on the exact image. The cold p90 is the
largest of three observations and serves as screening evidence.

The first attempt at the third 24-qubit CUDA cohort exhausted its placement
window after 257 seconds. The accelerator had free logical slots, but the
host lacked the requested CPU and RAM. The remaining CPU work ran first.
The missing CUDA cohort completed after host capacity returned. This failed
launch is retained separately from the successful latency distributions.

Interrupted SSE clients could replay the same submission and resume events
without a new job. In the follow-up single-worker check, the study attempted
dispatch of the second durable job while the first held the worker. The
study's worker limit deferred it, and it later ran on the same worker pod.
All timing results passed numerical and artifact checks. Refreshed SkyPilot
status and the pod inventory confirmed removal of all 14 timing allocations,
including the failed placement, and both allocations from the queue recheck.
No paid GPU was used. Keep the 26-qubit
case as the fixed release-verifier candidate and the 24-qubit case as a
control. The next gate is the live held-release check for the promoted CI
artifact. [Deployment plan](deployment-plan.md#canary-tasks-and-evidence)

## Internal native CUDA sampling screen

The owner-approved 2026-12-01 screen stopped at the first failed sampling
control. Exact-image CPU preparation passed 22 fresh children across all
11 planned pairs in the CPU-only check. The preparation exercised the
production sampling worker and compared its artifacts with the screen
wrapper. All five local 26-qubit CPU wrapper runs passed, with 8.214 s
median fresh-child latency and 8.320 s empirical p90. The internal run
produced zero qualified CPU/CUDA pairs.
[Sampling amendment](sampling-amendment.md)

After checking the live placement catalog and policy, the screen asked
SkyPilot for two vCPUs, 16 GB of host RAM, 30 GB of ephemeral storage, and one
compatible internal GPU. The request offered V100, RTX 3060, RTX 5060 Ti,
and RTX 5080. SkyPilot selected the accelerator for each attempt. The plan
called for one allocation. Correcting three launcher setup failures took
four serial allocations in total, with one allocation active at a time.
All four were retired within the original 60-minute window.

| Attempt | SkyPilot assignment | Observed result |
| --- | --- | --- |
| 1 | RTX 3060 | The private launcher could not read its script. |
| 2 | RTX 3060 | The launcher lacked the `PYTHONPATH` entry needed to import `qsim`. |
| 3 | V100 | The first control stopped at subprocess startup. Setting a readable working directory in the private launcher cleared that startup failure on the next attempt. |
| 4 | V100 | The Case 2 CUDA child started and returned a generic, sanitized worker error before producing valid output. The underlying cause remains unknown. |

| Frozen case | Qualified CPU/CUDA pairs | Disposition |
| --- | ---: | --- |
| 2, QASM2 deterministic control, 8 qubits, 256 shots | 0 of 1 | CUDA child failed. The pair was excluded. |
| 3, QASM3 GHZ control, 8 qubits, 4,096 shots | 0 of 5 | Unreached after the Case 2 failure. |
| 9, QASM3 random sampling, 26 qubits, depth 20, 4,096 shots | 0 of 5 | Unreached after the Case 2 failure. |

Operator receipts confirm retirement of all four allocations. The screen
incurred zero cloud spend. It establishes no CUDA sampling latency,
crossover, or attributable VRAM peak. Keep CPU for terminal sampling.
The random 24-qubit 256-shot cell and the wider random sampling cells,
including the 28-qubit 4,096-shot cell, remain open.

The original probability probe, recipe, and manifest remain reproducible
from commit `58f6f1300bc86d3b282a1e6b444a864d20042cf1` under
`tests/fixtures/physics/gpu-qsim/`. The current fixture adds redacted failure
diagnostics after the screen. Those changes have offline test coverage and
were added after the V100 attempt.

### December 2 rerun

SkyPilot advertised RTX 5080 and received the same four compatible GPU
alternatives. It chose an RTX 3060. The refreshed CPU reference passed all
11 inputs in both paths. The first CUDA replay reached native qsim
sampling and then failed the harness's device check before synchronization.
No pair qualified, so the screen stopped before the GHZ and 26-qubit cases.
SkyPilot confirmed retirement of the single allocation 84 seconds after
submission. The run used internal capacity.

The diagnostics isolated the failure to the harness comparison of two
`CUdevice` objects. In the replay image's pinned bindings, separate
handles for ordinal 0 compare unequal as Python objects. Compare the
integer device identifiers and still reject a mismatched device before
synchronizing. Offline regression tests cover both cases. A live run
with the correction is pending. The earlier V100 failure lacks the
diagnostics needed to confirm the same cause.

### December 4 validation on main

The screen used the harness from the [PR #101 merge](https://github.com/Wehden/wqs-quantum-sim/pull/101)
and retained the pinned native worker build. CPU preparation passed all 11
inputs in both paths. SkyPilot selected a V100 from the four compatible
alternatives, and confirmed retirement of the single allocation 89 seconds
after submission. The run used internal capacity.

The Case 2 CUDA replay passed. It returned all 256 expected `10010000`
samples, synchronized successfully, and recorded one sampling kernel on
the assigned device with zero dropped records. This validates the updated
device check on V100.

The first timed child selected `qsim_avx2` on the assigned worker. The
separately frozen CPU reference used `qsim_avx512`. The artifact and
stable-summary hashes matched exactly, but the CPU backend identity check
excluded the pair and stopped the screen. The timed CUDA arm and both later
cases were unreached. This run provides no qualifying CPU/CUDA timing or
process VRAM peak. The next screen needs a frozen reference for the CPU
backend selected by the worker.

### December 6 worker-local reference screen

The pinned image passed CPU preparation for all 11 inputs. The harness
generated each live reference with the production CPU path on the assigned
worker, keeping the reference outside the timed pair. SkyPilot selected an
RTX 5060 Ti from the same four compatible GPU alternatives.

The deterministic reference used `qsim_avx2` and returned all 256 expected
`10010000` samples. The CUDA replay stopped during CUDA device
initialization or discovery with driver status 2
(`CUDA_ERROR_OUT_OF_MEMORY`). The receipt does not identify the specific
driver call or the source of the memory error. No timed arm ran, so there
were zero qualifying pairs and no sampling latency or VRAM peak. SkyPilot
confirmed retirement about 352 seconds after submission.

### December 9 CUDA initialization diagnosis

The worker-local AVX2 reference passed, and `cuInit(0)` returned
`CUDA_ERROR_OUT_OF_MEMORY` on an RTX 5060 Ti. The worker reported about
15.4 GiB free VRAM. A separate A/B on one SkyPilot worker used the same
image and the same 16,000,000,000-byte container memory limit. Both fresh
children with the 12 GiB address-space cap failed at `cuInit(0)`. Both
children without that cap initialized CUDA successfully. Free VRAM stayed
at 15,767 MiB across the four attempts. This comparison verified CUDA
initialization. It yielded zero qualified sampling pairs.

## Remaining GPU measurements

The frozen 28-qubit, depth-60 qsim circuit completed one local CPU reference
with eight threads in 26.78 seconds. This gives the next same-worker trial a
comparator within the 120-second bound. The large scqubits CPU preparation
also passed on the D2048 high-ratio Fluxonium, D4096 Fluxonium and D4225
FluxQubit fixtures. Neither check establishes GPU performance.

An earlier attempt at the matched-depth comparison found free RTX 3060 slots
without the required host CPU and RAM. The V100
passed SkyPilot's resource dry run, then Kubernetes reported insufficient
CPU for the real request. The quoted A100 PCIe and SXM requests returned no
capacity. SkyPilot also tried the eligible L40 offering across all 14 quoted
regions without finding capacity. SkyPilot reported all five requests
terminated, with no benchmark allocation remaining, and $0.013 in estimated
Runpod charges. Provider invoice charges remain unverified.

Keep the 26-qubit, depth-60 RTX 3060 result as a candidate for the fixed
release canary. Additional sampling, larger-basis GPU timings beyond the
three completed dense cells, and release-verifier acceptance still need
execution. [Deployment plan](deployment-plan.md)

## Managed Jobs sampling screen, December 9

Internal Managed Job 279 ran the harness at `8608a86894551188886f7e391bb05bd06d6bc0c3`.
SkyPilot selected an RTX 3060 and the worker selected `qsim_avx2` for the CPU
arm. The job completed all 11 CPU/CUDA pairs in 602.31 seconds of
controller-reported job time. Its worker pods were absent after completion.

| Case | Qualified pairs | CPU median | CUDA median |
| --- | ---: | ---: | ---: |
| 8-qubit deterministic | 1 | 5.98 s | 5.82 s |
| 8-qubit GHZ | 5 | 5.49 s | 6.22 s |
| 26-qubit, depth 20, 4,096 shots | 5 | 33.19 s | 18.14 s |

The 26-qubit case was 1.83× faster at the median. Empirical p90 was 40.15 s
on CPU and 18.20 s on CUDA. The largest difference among the sampled
observables was 0.044 percentage points. Its simultaneous upper bound was
3.16 percentage points, within the 5-point acceptance margin. Peak GPU
allocations attributed to the sampling process were 512.13 MiB.

These are fresh-process timings on one assigned worker. Public queue,
provisioning and API latency are separate. The 26-qubit cell passed the screen
and advanced to paired confirmation. The small GHZ cell favors CPU in this screen.
Other circuit depths and workloads need their own crossover measurements. [Confirmation and routing](requirements.md#sampling-confirmation)

## Matched sampling confirmation, December 12

Internal Managed Job 280 selected an RTX 5060 Ti. Both OpenQASM 3 circuits
used depth 20 and 4,096 shots per arm. The CPU was `qsim_avx2`, with two
threads selected for 24 qubits and one for 26 qubits by the worker's
calibration against the production CPU output.

| Qubits | Valid pairs | CPU median / p90 | CUDA median / p90 | Median speedup (95% paired bootstrap interval) | 99% simultaneous upper bound on observable differences |
| --- | ---: | ---: | ---: | ---: | ---: |
| 24 | 20 | 8.83 / 9.80 s | 8.88 / 9.03 s | 0.99× (0.94–1.06×) | 1.57 percentage points |
| 26 | 20 | 18.53 / 18.79 s | 16.59 / 16.72 s | 1.12× (1.11–1.12×) | 1.58 percentage points |

SkyPilot recorded `FAILED` after 1,321.44 seconds with zero recoveries.
The original harness excluded all CUDA attempts because its CUPTI
`MEMORY2` collector returned no usable peak. The retained receipts show
successful CUDA initialization, native qsim sampling and device synchronization
for all 40 GPU attempts.

Managed Job 284 reproduced the trace failure on the RTX 5060 Ti with
the same sampling case and CUPTI library. Callback registration and
activity enable succeeded. After sampling, `cuptiActivityDisable`
returned result 2 (`CUPTI_ERROR_INVALID_DEVICE`). The collector returned
early, leaving the final flush uncalled and the VRAM peak unknown.
The same diagnostic image in Managed Job 283 on an RTX 5080 delivered
six allocation and release records, zero drops and a 512.13 MiB peak.
The reported CUDA driver API versions differed, so these runs isolate
the failing call on the 5060 Ti setup without establishing the driver-level
cause. [CUPTI result codes](https://docs.nvidia.com/cupti/12.8/api/group__CUPTI__RESULT__API.html)

The table comes from an independent audit of both arms' retained sample
artifacts and process receipts. All pairs passed the 5-point distribution
margin. The recovered timings measure process launch through exit, including
trace shutdown. The RTX 3060 screen above measured launch through result
write and ran on a different CPU/GPU combination.

CPU remains the default for both tested sampling sizes. The RTX 3060
screen's five 26-qubit pairs justified confirmation. On the RTX 5060 Ti,
both matched sizes fell below the 1.5× speedup threshold. These data
qualify neither size for GPU-default routing.

## Internal 28-qubit qsim screen, December 26

Preflight checked the placement policy (falling back per policy to the
repository catalog snapshot when the live dashboard endpoint returned HTTP 403)
and live Kubernetes GPU availability, confirming Ollama-reserved V100 slots
were excluded and zero owned discovery allocations were active. Internal
Managed Job 492 requested eight vCPUs, 16 GB of host RAM and one GPU from the
compatible internal set (`RTX 5060 Ti`, `RTX 5080`, `RTX 3060`) using the
digest-pinned CUDA worker image
(`sha256:c1c09b4556a7581a059ca5e4c8615008376d3c4f82796ddcfa1dbfe5656b6a03`,
Python 3.12.14, `qsimcirq 0.22.1`, `cirq-core 1.7.0`, `numpy 2.5.5`, plus
CUPTI `12.9.79`, `cupti-python 12.8.0` and `cuda-bindings 12.8.0`). SkyPilot
assigned an `NVIDIA GeForce RTX 5060 Ti` (16,311 MiB physical VRAM,
15,767 MiB free at startup, compute capability 12.0, driver 580.196.07) on an
AMD Ryzen 7 5700G host with a 16,000,000,000-byte container memory limit.

Both 28-qubit depth-60 OpenQASM 2 cells ran five paired fresh-child trials
comparing eight-thread `qsimcirq.qsim_avx2`
(`94e9633d947e450355b7003c777e6a48bf015d4c39e0bab810b9fdf78a671489`) against
one-thread `qsimcirq.qsim_cuda`
(`0493b4c829ccb715f90a7a86912110f7da0d648b3bfcdd9ee37db8194176988d`) with a
240-second per-trial limit. Separate CUPTI replay trials captured kernel
execution outside the timed window.

| Case and operation | Verified pairs | CPU8 median / p90 | CUDA median / p90 | Speedup (95% paired bootstrap CI) | CUPTI replay kernels | NVML peak VRAM |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| `#6`: QASM2 28q depth-60 selected probabilities (64 bitstrings, `f=4`) | 5 / 5 | 57.27 / 59.21 s | 5.56 / 5.65 s | 10.31× (10.20–10.78×) | 300 (0 dropped, 3.372 s) | 2,264 MiB |
| `#10`: QASM2 28q depth-60 terminal sampling (4,096 shots, `f=2`) | 5 / 5 | 135.28 / 135.73 s | 50.00 / 50.12 s | 2.71× (2.69–2.71×) | 813 (0 dropped, 47.923 s) | 2,264 MiB |

All numerical and device-execution checks passed:

- **Case `#6`:** Native solve medians were 55.56 s (CPU8) versus 3.54 s (CUDA),
  saving 51.72 s at the fresh-child median (95% CI 50.68–53.65 s). Across all
  five pairs, maximum absolute amplitude error was `1.92 × 10⁻¹⁰` and maximum
  absolute probability error was `2.66 × 10⁻¹⁴`, well within the
  `2e-6 + 2e-4 × |reference|` tolerance. Peak host RSS was 312 MiB on CUDA
  versus 2,247 MiB on CPU8.
- **Case `#10`:** Native solve medians were 133.47 s (CPU8) versus 48.11 s
  (CUDA), saving 85.28 s at the fresh-child median (95% CI 84.84–85.73 s).
  Across 20,480 pooled shots per arm and 55 predeclared observables, the
  maximum absolute difference was `0.00088` (0.088 percentage points), the
  Bonferroni 99% simultaneous radius was `0.03125` (3.12 percentage points),
  and the simultaneous upper bound was `0.03213` (3.21 percentage points,
  within the `0.05` / 5-percentage-point acceptance bound). Peak host RSS was
  313 MiB on CUDA versus 2,247 MiB on CPU8.
- **VRAM telemetry scope:** `wqs_vram.so` was absent in the pinned cluster
  image (`library_not_found`), so per-process `CUPTI_MEMORY2` allocation
  tracing was unavailable on Job 492. Device-level NVML polling captured the
  2,264 MiB peak across all timed trials (2,276 MiB during CUPTI replay),
  about 13.9% of the 16,311 MiB device VRAM.

Managed Job 492 finished `SUCCEEDED` with zero recoveries (`23m 1s` queue total
duration, `22m 4s` job duration, 1,406.40 s controller elapsed) and $0 cloud
spend. Post-run SkyPilot and Kubernetes checks confirmed zero remaining owned
pods. Both 28-qubit cells exceed WQS's current 26-qubit production width
ceiling (`GPU-007`); they remain screening candidates only and require a
separate reviewed >26-qubit admission, memory-budget, process-VRAM-traced
20-pair confirmation and exact-image acceptance design if ever promoted.

## Runpod A100-80GB 30-qubit qsim and 8K scqubits screen, December 26

Preflight re-verified Runpod `1x_A100-80GB_SECURE` pricing at $1.79/hour across
all 14 regions (within the $2.50/hour ceiling), confirmed zero active owned GPU
jobs and passed a clean SkyPilot dry run. The Runpod bundle used the pinned
public base image
(`sha256:ffe1c3b1ec997f7eaaef8561c2a701792c79ece19754d528222a14ee25d24cb0`), an
SM-8.0 `qsimcirq 0.22.1` wheel (SHA-256
`f15ea22661d75c1e82e04d50966b098477bdb4fd490e876a0c0f2266f4b72a81`, with
`cuobjdump` confirming an embedded `sm_80` cubin), `wqs_vram.so`
(`1fc3750faeea3c774d2d3d03d7b30cf0177f3b57e9ae0fcd00ca1b0adcd7dc7e`), and
separate Python 3.12.13 virtual environments for `qsim` (`qsimcirq 0.22.1`,
`cirq-core 1.7.0`, `numpy 2.5.5`, CUPTI `12.9.79`) and `scqubits`
(`scqubits 4.3.1`, `scipy 1.18.1`, `cupy-cuda12x 14.3.0`, `numpy 2.5.5`).

Attempt 1 (Managed Job 493) fell back from AU to Canada after an AU capacity
miss and launched one Secure A100 80GB PCIe (driver 595.112.13). Setup
succeeded, then the launcher script exited early without running timed trials
because `awk` formatted the host's ~1 TB `MemTotal` in scientific notation,
breaking integer host-RAM parsing. SkyPilot tore down the allocation cleanly
(150.36 s controller elapsed, $0.07 quote-based compute).

After fixing the host-RAM calculation, Attempt 2 (Managed Job 494) acquired one
Secure A100 80GB PCIe in Canada (81,920 MiB VRAM, 81,153 MiB free at startup,
compute capability 8.0, driver 595.112.07, AMD EPYC 7763 host, 108 GiB
container memory limit) and executed both lanes sequentially under a 90-minute
job ceiling.

### Lane 1: 30-qubit qsim selected probabilities (Case `#7`)

Case `#7` (OpenQASM 3, 30 qubits, depth 60, 64 selected bitstrings, `f=4`) ran
five paired fresh-child trials with a 300-second per-trial limit comparing
eight-thread `qsimcirq.qsim_avx2` against one-thread SM-8.0
`qsimcirq.qsim_cuda`
(`29d2df0d9efbdffa4e4feb3680a48b01ede1032a37da3499cb2969d5cd820406`).

- **Correctness and pairing:** 5 / 5 pairs passed with maximum absolute
  amplitude error `1.19 × 10⁻¹⁰` and maximum absolute probability error
  `6.83 × 10⁻¹⁵`.
- **Latency:** CPU8 median / p90 was `154.94 / 170.89 s` (solve median
  `152.63 s`) versus CUDA median / p90 `6.39 / 6.46 s` (solve median `4.00 s`).
  Median speedup was **24.26×** (95% paired bootstrap CI `22.76–26.46×`), saving
  `148.55 s` at the median (95% CI `138.43–164.43 s`).
- **Kernel and memory proof:** The separate CUPTI replay recorded 331 `qsim`
  gate kernels with 0 dropped records and 3.755 s aggregate kernel duration.
  `wqs_vram.so` (`CUPTI_MEMORY2`) succeeded on all 5 / 5 timed trials with 0
  dropped records, measuring an exact process allocation peak of
  **8,192.03 MiB** (`8,589,968,768` bytes, matching the 8 GiB 30-qubit state
  vector plus workspace). NVML sampled peak device occupancy was **8,631 MiB**
  (~10.5% of 80 GiB VRAM). Host RSS peaked at 379 MiB on CUDA versus 8,359 MiB
  on CPU8.
- **Scope:** Case `#7` clears the discovery speed and numerical criteria but
  exceeds WQS's current 26-qubit production width ceiling (`GPU-007`). It is
  retained as a measured size-extension candidate deferred to any future
  >26-qubit admission, memory-tier and exact-image acceptance design.

### Lane 2: Conditional 8K scqubits dense tier (Cases `#14` and `#15`)

Lane 2 ran with a bounded 40-minute (2,400 s) phase cap and a 360-second
per-trial timeout (fixture SHA-256
`5ea00a8d5aa8a7b9f8ed62a052b89ab191b2b319cfde748e078ef7d81df00e10`).

- **Case `#14` (`Fluxonium` D8192, 32 eigenpairs):** 3 / 3 eight-thread
  `cpu-dense` trials passed (`residual 6.04 × 10⁻¹⁶`,
  `orthogonality 7.93 × 10⁻¹⁵`, peak host RSS 9.23 GiB) with a **269.11 s**
  median fresh-child latency (`247.68–283.70 s`). Host Hamiltonian construction
  consumed **252.77 s** (**93.9%**) at the median, dense diagonalization took
  **14.81 s** (**5.5%**), and imports/encoding took 1.56 s (0.6%). All 3 / 3
  one-thread `gpu-dense` trials timed out at 360 s (NVML sampled peaks
  425–847 MiB, max GPU utilization 1–3%), stalled in single-threaded host
  Hamiltonian construction before completing GPU diagonalization. Even if the
  GPU arm reused eight-thread host construction and reduced solve time to zero,
  Amdahl's law caps fresh-child speedup at **1.06×** (`1.058×` at the median;
  `1.058–1.066×` across the three trials), preventing it from meeting the 1.5×
  threshold without rewriting Hamiltonian construction on GPU.
- **Case `#15` (`FluxQubit` D8281 / `ncut=45`, 32 eigenpairs):** Unreached when
  Lane 2 stopped at the bounded 40-minute phase cap (`exit 124`). Deferred as
  unmeasured rather than spending further cloud compute, because physical basis
  convergence for this FluxQubit fixture was already established at D1089
  (transition shifts below a millihertz and `5.11 × 10⁻¹²` operator error from
  D1089 to D2025) and no tested dense `scqubits` cell from D61 through D8192
  met the 1.5× fresh-child criterion.

### December 26 allocation, cost and teardown accounting

| Managed Job | Allocation | Terminal status | Controller elapsed | Quote-based compute |
| --- | --- | --- | ---: | ---: |
| 492 | Internal RTX 5060 Ti (28q qsim) | `SUCCEEDED` | 1,406.40 s | $0.00 |
| 493 | Runpod CA A100-80GB (early exit on host-RAM formatting) | `SUCCEEDED` | 150.36 s | $0.07 |
| 494 | Runpod CA A100-80GB (30q qsim + 8K scqubits) | `SUCCEEDED` | 3,376.77 s | $1.68 |
| **December 26 Runpod subtotal** | **Jobs 493–494 at $1.79/hour** | **Cleaned up** | **3,527.13 s** | **$1.75** |

Adding $1.75 to the prior cumulative round planning estimate ($8.65, which
already includes the $3 ancillary allowance) brings the closing round planning
estimate to **$10.40** against the **$25.00** hard cap (**$14.60** headroom).
Post-run `sky jobs queue --all-users --skip-finished` and
`sky status --all-users` confirmed zero active owned GPU or Runpod allocations.
Provider invoice charges remain unverified through SkyPilot. Raw receipts,
traces and controller logs are retained privately.

## Final discovery disposition

| Engine and operation | Size / regime | Measured evidence | Final disposition |
| --- | --- | --- | --- |
| `scqubits` dense eigensystems and operators | D61–D4225 (Transmon, Fluxonium, FluxQubit), D8192 Fluxonium; D8281 FluxQubit deferred/unmeasured | All completed D61–D4225 cells missed 1.5× (0.99–1.30× on A100 2K/4K); D8192 Fluxonium hit a ≤1.06× Amdahl ceiling from 93.9% host construction; physical convergence already met by D1024/D1089. | **Keep CPU (closed)** |
| `scqubits` sparse eigensystems | D511 Transmon, FluxQubit | Failed D511 energy tolerance by ~0.00028 GHz on 5/5 trials; FluxQubit failed with `CUSPARSE_STATUS_NOT_SUPPORTED`. | **Keep CPU — disqualified (closed)** |
| `qsim` selected probabilities | ≤24 qubits (depth 20) | 0.997× on A100 (20 pairs), 1.32–1.40× on RTX 3060, slower on ready GPU API worker. Depth-60 24q screened 2.07–2.11× fresh-child on RTX 3060 without API qualification. | **Keep CPU (closed)** |
| `qsim` selected probabilities | 26 qubits, depth 60 | Confirmed 1.87–1.92× (A100, 20 pairs) and 5.47–5.55× (RTX 3060, 20 pairs), CUPTI traces, 9.89× exact-image, 1.84× cold / 3.00× ready API, and 2026-11-29 held production release on RTX 5060 Ti. | **Held-release-verified GPU canary candidate (closed)** |
| `qsim` terminal measurement sampling | ≤26 qubits (24q/26q depth 20, 4,096 shots) | Matched 20-pair confirmation on RTX 5060 Ti gave 0.99× (24q) and 1.12× (26q), both below 1.5×. | **Keep CPU (closed)** |
| `qsim` wide circuits | 28q depth-60 probabilities & 4,096-shot sampling; 30q depth-60 probabilities | Screened 10.31× (28q probs, RTX 5060 Ti), 2.71× (28q sampling, RTX 5060 Ti) and 24.26× (30q probs, A100-80GB, 8,192.03 MiB traced VRAM); all exceed WQS's 26-qubit ceiling. | **Measured size-extension candidates — deferred to future >26q admission design (closed)** |
