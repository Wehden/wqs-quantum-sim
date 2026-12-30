# WQS specification status

This index records the repository's current scope and links to the evidence
that closes each release checkpoint.

| Specification | Status |
| --- | --- |
| [QASM support](qasm-support/README.md) and [Aer classical conditions](qasm-support/classical-conditions/design.md) | The documented CPU subsets are implemented and deployed. [Exact release, cases and backout](qasm-support/release.md) |
| [CPU physics engines](physics-engines/README.md) | Lindblad, scqubits and JoSIM are in the verified 21-case release. [Native acceptance](physics-engines/validation.md#verified-cpu-release-2026-11-25) |
| [GPU discovery](physics-engines/gpu-discovery/context.md) | Discovery closed on 2026-12-26 (`TASK-037`–`TASK-049`). The fixed 26-qubit qsim probability canary passed held-release acceptance; scqubits (dense and disqualified sparse) and ≤26-qubit qsim sampling stay on CPU; measured 28- and 30-qubit qsim candidates are deferred beyond the current 26-qubit production ceiling to a separate admission design. [Results and final disposition](physics-engines/gpu-discovery/results.md#final-discovery-disposition) |
| [Production GPU routing](physics-engines/gpu-routing/context.md) | Increment 1 (`GPUR-T01`–`GPUR-T05`, `895fbb5`) and Increment 2 (`GPUR-T06`–`GPUR-T08`, `10cae3d`) passed live production CD (`52421695978`: 22 managed cases, 1 GPU case; `52532260047`: 24 managed cases, 3 GPU cases, `capabilities_max_qubits: 28`, `disabled_30q_verified: true`). `qsim-gpu-30q-v1` remains disabled by default (`QSIM_GPU_30Q_ENABLED=0`) pending explicit operator opt-in and spend cap. [28q confirmation](physics-engines/gpu-routing/28q-confirmation.md) · [Tasks](physics-engines/gpu-routing/tasks.md) |
| [SkyPilot Managed Jobs](managed-jobs/plan.md) | Production uses managed dispatch. TASK-041–045 passed cutover, backout rehearsal and 21-case release verification. [Receipts and measured latency](managed-jobs/plan.md#production-evidence) |
| [Secret management and recovery](secrets/tasks.md) | The live release has fresh encrypted backup/readback evidence. Credential rotation and a real production restore are deferred. Cluster datastore encryption remains a separate infrastructure check. |
| [ON04A welcome](tenancy/on04a/verification.md), [read-only WAL](welcome-readonly-wal/verification.md) and [Authconsole parity](authconsole-parity/plan.md) | The configured bootstrap providers passed live authenticated reads. Command lifecycle tests use synthetic identities. The parent tenancy/token-authority migration remains deferred. |

The [CI runbook](../docs/ci.md) records the actual runner paths and release
smoke requirements. Use the [release procedure](../docs/releases.md) and
[recovery record](../docs/cd-recovery.md) for deployment evidence.
