# SkyPilot Managed Jobs for WQS

Production submits work with `sky jobs launch`. The legacy WQS dispatcher
starts clusters with `sky.launch` and submits to idle
workers with `sky.exec`. These paths persist a cluster name and a cluster-local
job ID. Managed Jobs give WQS a controller-level job ID and move allocation
lifecycle ownership to SkyPilot. The held CUDA verifier uses the managed path. [Current dispatcher](../../qsim/controller.py) ·
[Held verifier](../../qsim/held_cuda.py) ·
[SkyPilot Managed Jobs](https://docs.skypilot.ai/en/stable/examples/managed-jobs.html)

Discovery already uses Managed Jobs. A read-only check on December 17
retrieved jobs 279, 280 and 284 using the WQS lockfile's SkyPilot 0.14.3 client
against the existing 0.13.0 server. The queue returned terminal states,
end timestamps and durations. This verifies cross-version queue reads.

The synthetic CPU worker in Managed Job 285 confirmed that the same client
can submit with detached JSON output and receive a single managed ID. The
worker verified the test secret. The literal value was absent from the
retained task, CLI streams, job row and logs. SkyPilot recorded success in
5.27 seconds of job time. Job 286 reported `FAILED` after the deliberate
application error, with zero recoveries. SkyPilot accepted cancellation of
job 287 after its queued identity was observed and recorded `CANCELLED`.
No owned pods remained for any of the three jobs. Controller logs reported
53.75 and 46.61 seconds of cluster launch for the success and failure
cases.

The terminal queue row had a duration and end timestamp. Its start timestamp
and allocation fields were empty. Capture assigned resources and actual
image identity while the allocation exists, or use a retained controller
record that binds both to the managed ID. Require that proof for release
acceptance.

Managed Job 288 ran the current CPU worker image against a disposable WQS
API. The normal worker fetched its authenticated request and returned a
32-by-2 OpenQASM 2 sampling artifact. Every shot matched the expected bits.
The API replayed the same logical ID before and after completion. A pod
label scoped to the test gave one live placement record, and the runtime
image ID matched the submitted digest. SkyPilot measured 10.93 seconds
for the job. API submission through result verification and cleanup
took 82.95 seconds. The operator drove the CLI in this probe. The production study
below measures automatic dispatch separately.

## Requirements

| ID | Requirement | Acceptance evidence |
| --- | --- | --- |
| MJ-001 | When WQS starts a new managed execution, it shall submit one immutable task through `sky jobs launch` on the configured SkyPilot authority. The task shall carry the admitted image digest and resources. | The installed client sends the expected command and task. The controller queue confirms one matching job ID, name, workspace and owner. The worker proves the expected image and profile. |
| MJ-002 | When submission or observation is interrupted, WQS shall reconcile the original execution intent and keep ownership across restart. | Loss of the response, delayed queue visibility and dispatcher restart each yield one logical WQS job and one owned managed execution. An ambiguous match remains pending reconciliation. |
| MJ-003 | When execution completes, WQS shall reconcile SkyPilot terminal status with the validated callback and record allocation cleanup. | A completed managed job with an accepted result passes. Missing or rejected artifacts, native failure and cancellation have distinct outcomes. Recovery and duplicated callbacks preserve the existing result and ownership guarantees. |
| MJ-004 | When a release changes the dispatcher, it shall retain the protected backup, held admission, exact-image worker and native acceptance checks. | The existing 21 CPU cases produce verified managed IDs and cleanup receipts. Adoption and rollback tests prove that both old and new dispatch records retain an owner. Any requested GPU canary remains the fixed verifier case. |
| MJ-005 | When the controller or observer loses contact with SkyPilot, it shall keep the service responsive and preserve the execution record. | A stalled request, queue error or disconnected SSE client leaves the logical job available for reconciliation. SkyPilot's terminal status determines execution duration. |

## Design

Persist the execution mode with each dispatch record. Add the managed job
name and ID alongside the existing cluster fields. Bind the name to the
WQS job and service instance, using the installed CLI's allowed name
length. Commit the submission intent before the CLI call. Keep the public
job ID and its callback token through SkyPilot recovery. The immutable
task uses the existing execution profile and callback protocol.

Run three concurrent `sky jobs launch` clients in the controller and keep
queue observation independent. The controller has 1 GiB of memory and a
local CLI help invocation peaked at 151 MiB RSS. The [release measurements](#production-evidence)
cover the whole container during overlapping submissions. Each client takes
the next queued submission as soon as its CLI call returns. SkyPilot owns
job concurrency and placement. Exclude every in-flight submission from
queue adoption until its call returns or the dispatcher restarts.

Use detached `--output json` job IDs and `--secret` with the per-job
callback token inherited from the environment. The command line carries the
variable name. Retain the synthetic job's redaction checks for the production
integration.
Apply the existing controller identity and workspace. If the client cannot
obtain a unique ID, reconcile by the persisted name and scope before
taking another action. Absence during an outage or retention gap leaves the
original intent pending.

Keep remote observations outside SQLite transactions and share queue reads
across dispatcher work. Store the ID and latest normalized native state for
the observer, release probe and admin read models. Authenticate callbacks and
reuse the stored artifact checks. Confirm retirement from the exact owned
allocation evidence after a terminal job. A stale observation or a missing
queue row cannot verify retirement. Distinguish transport inactivity from
execution duration and preserve SSE cursors on reconnect.

Preserve legacy rows and their cleanup path while they drain. Hold new
admissions through the existing release procedure during cutover. Route new
execution intents through the managed path after the controller and observer
can interpret those rows. A rollback restores the old dispatcher only after
managed work is settled or a compatible reconciler is still available.
Use the existing backup and release receipts for both directions.

Capture queue, setup, execution and result-delivery timings against the
current cold and ready-worker evidence. The first isolated acceptance uses
individual managed jobs. Evaluate SkyPilot-managed pools if provisioning
cost dominates representative API latency. Workload code continues using
the configured resource profile and SkyPilot placement. A separate review
covers any added pool, resource profile or public GPU routing. [SkyPilot worker pools](https://docs.skypilot.ai/en/stable/examples/pools.html)

### Dispatcher integration (TASK-043)

The controller selects how it submits new, unclaimed jobs through
`QSIM_DISPATCH_MODE` (default `legacy`). For the managed mode, set a stable
`QSIM_MANAGED_INSTANCE` and retain the controller's existing remote SkyPilot
endpoint and identity. The controller uses the configured SkyPilot workspace
or the explicit `QSIM_MANAGED_WORKSPACE`. Keep this configuration available
when switching new work back to legacy so already-managed work can
still reconcile.

The dispatch row stores the intent, scope fingerprint, immutable image, task
digest, managed job name and ID, and the latest matched terminal or active
status. The queue query uses the submitting identity and requires a unique
name, ID and workspace match. A pending intent with missing or ambiguous
evidence stays pending. A cancellation targets the exact queue-confirmed ID.
Native completion preserves an accepted callback result. Allocation retirement
remains a separate verification step in TASK-044. Production activation
and live acceptance are tracked in TASK-045.

### Observation and release verification (TASK-044)

The observer reads the existing worker namespace through its pod-list permission.
`QSIM_WORKER_NAMESPACE` must identify the namespace where the configured
SkyPilot Kubernetes context launches WQS workers. Each task carries the durable
WQS managed name as a pod label. The observer joins that label and the
SkyPilot cluster identity to the managed ID. It captures the worker pod UID,
actual node, runtime image digest, and requested resources while the pod is
visible. Kubernetes reports memory requests in decimal gigabytes for these
SkyPilot profiles. The release verifier compares the resulting bytes.

Retirement requires a complete pod list acquired after the controller has
recorded an owned terminal state. Deleting pods still block retirement.
An interrupted list retains prior evidence. The release probe independently
requires a matching runtime image and unambiguous allocation record for each
successful managed case. A missed or ambiguous placement cannot qualify a
release. The console reports managed IDs and native status separately from
legacy cluster-local IDs.

The held CUDA verifier journals its intent, launches through the same
Managed Jobs CLI, and resumes the original attempt by name and scope after
an interrupted reply. Its fixed numerical result comes from that managed
job's retained logs. Successful acceptance requires the live image and GPU
allocation record, the native terminal state, and observed retirement. The
existing held-admission, backup, and CPU smoke workflow remains the entry
point. TASK-045 covered production activation and live CPU acceptance.

## Task sequence

| Task | Deliverable | Verification and owning paths |
| --- | --- | --- |
| TASK-041 | Finish the lifecycle reconciliation from #105 and #106 on current main. | Worker-selected references, SSE reconnection and the existing #111 VRAM boundary pass in focused tests and required CI. Own the existing harness, canary and release paths in [#114](https://github.com/Wehden/wqs-quantum-sim/pull/114). |
| TASK-042 | Verify the installed Managed Jobs CLI and worker callback contract in an isolated service. | Jobs 285–287 cover CLI identity, terminal outcomes, secret delivery and cleanup. Job 288 covers the normal WQS result callback, API replay, live image identity and a cold latency observation. |
| TASK-043 | Implement submission and restart reconciliation with additive dispatch state. | Test old schema migration, one submission per logical job, lost responses, delayed and duplicate queue matches, callback replay, ownership and cancellation. Own `qsim/controller.py`, `qsim/store.py` and their focused tests. |
| TASK-044 | Integrate observation, held canary and release verification. | Exercise current and legacy records through the observer, release probe and admin read models. Migrate the held CUDA launch and verify managed ownership, image, result and allocation retirement. Own the observer, held verifier, release probe and their acceptance tests. |
| TASK-045 | Qualify and cut over under the existing release hold. | Exact-image CI, encrypted backup creation and readback, all 21 CPU acceptance cases, cleanup for each owned managed ID, and rollback rehearsal. Compare cold and ready API timings and verify the release receipt before reopening admission. |

TASK-042 and TASK-041 can proceed independently. TASK-043 uses the verified
CLI and queue contract. TASK-044 receives the frozen dispatch schema before
integration. TASK-045 needs both implementations, their joined acceptance
results and review of this deployment design.

## Cutover protocol (TASK-045)

The protected release uses the current controller identity and exact CI
images. The first managed rollout must pass the existing backup gate and
the complete managed smoke matrix. The release takes and retains the
admission hold while it verifies placement, image, artifact and retirement
for each owned ID. Before opening, it confirms the main revision again and
rehearses the compatible dispatch-mode backout with all admissions sealed.
The verified receipt preserves the backout result and per-case API timings.
The live receipt and matched timing comparison are recorded below.

## Production evidence

The lifecycle work from #106 reached main through [#114](https://github.com/Wehden/wqs-quantum-sim/pull/114).
[#116](https://github.com/Wehden/wqs-quantum-sim/pull/116) and
[#117](https://github.com/Wehden/wqs-quantum-sim/pull/117) implemented the
dispatcher and observer. These protected releases verified the CPU matrix.

| Revision | Production evidence |
| --- | --- |
| `1fc6df3` | [Cutover](https://github.com/Wehden/wqs-quantum-sim/actions/runs/50538350459) verified all 21 managed cases and recorded `dispatch_backout_verified: true`. |
| `b1b9969` | [Concurrent submission](https://github.com/Wehden/wqs-quantum-sim/actions/runs/50699042778) verified all 21 managed cases with three CLI clients. |
| `d616f42` | [Protected CD](https://github.com/Wehden/wqs-quantum-sim/actions/runs/51111837198) took the exact [CI bundle](https://github.com/Wehden/wqs-quantum-sim/actions/runs/51107034399) through backup tool preflight, encrypted backup and readback, managed CPU acceptance and admission reopening. |

Each verified release requires exact worker identity, native success, owner and
allocation checks, verified numerical results and retirement. The public
receipt reports the revision, CI run and managed count. Detailed allocation
records stay private. These releases establish no new CUDA qualification.

The first two releases used the same 21 cases, matched by case name and
request digest. All times below are seconds. The dispatch span covers the
20 independent requests. The dependent Lindblad request waits for scqubits
export and is included in all medians.

| Measurement | Serial | Concurrent |
| --- | ---: | ---: |
| First to last independent dispatch intent | 259.29 | 170.07 |
| Median creation to intent | 115.28 | 73.19 |
| Median intent to callback | 69.90 | 83.03 |
| Median native job duration | 10.64 | 10.43 |
| Median creation to callback | 188.17 | 159.16 |

Median callback latency fell even as the median interval
after intent increased. The samples do not isolate queue time from provisioning.
The concurrent controller's largest observed working set was 661.84 MiB across
nine snapshots taken 25–37 seconds apart. The measurements include the whole
container and can miss short peaks.

The [cold and ready-worker API study](../physics-engines/gpu-discovery/results.md#cold-and-ready-worker-qsim-api-screen)
measured different qsim circuits through artifact download. For the 24-qubit
CPU case it found 55.60 s cold and 15.46 s ready. Those timings cannot measure
a managed pool speedup. These managed releases used individual jobs and did
not test a ready managed pool.

## Definition of done

- [x] Implement submission and reconciliation using the configured SkyPilot Managed Jobs authority.
- [x] Pass isolated tests for native failure, lost responses, restarts, cancellation and legacy rows.
- [x] Complete packaged-image and live release acceptance, including the owned allocation receipts.
- [x] Record measured latency and the cutover and backout evidence in the release ledger.
