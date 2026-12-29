"""Protected release-verifier entry point for a single fixed CUDA job."""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import time

from . import controller, gpu_routing, managed_evidence, release_control, settings, store
from .qsim_cuda_canary import fixture

HEX = r"[0-9a-f]{64}"
IMAGE = r"[^\s@]+@sha256:" + HEX
# Compatible non-V100 amd64 accelerator labels in the Laminar Kubernetes context.
# The CI image contains native cubins for SM 8.0, 8.6 and 12.0 (V100 / SM 7.0 excluded).
PROFILE = {"accelerators": list(gpu_routing.INTERNAL_26Q_ACCELERATORS),
           "cpus": 2, "memory_gb": 16,
           "ephemeral_storage_gb": 30, "use_spot": False}


def fixed_request_sha():
    return hashlib.sha256(json.dumps(fixture("26q"), sort_keys=True).encode()).hexdigest()


def verify_result(output, native_sha):
    import numpy as np

    prefix = "WQS_CUDA_RELEASE "
    plain = re.sub(r"\x1b\[[0-9;]*m", "", output)
    records = [line.split(prefix, 1)[1] for line in plain.splitlines() if prefix in line]
    if len(records) != 1 or len(records[0]) > 16384:
        raise ValueError("Expected one bounded CUDA result")
    result = json.loads(records[0])
    if (result.get("case") != "26q" or result.get("arm") != "cuda"
            or result.get("native_module") != "qsimcirq.qsim_cuda"
            or result.get("native_sha256") != native_sha
            or result.get("fixture_sha256") != fixed_request_sha()
            or not 0 < result["fresh_s"] or not math.isfinite(result["fresh_s"])):
        raise ValueError("CUDA device, fixture, module or resource evidence mismatch")
    artifact = base64.b64decode(result.pop("artifact"), validate=True)
    if hashlib.sha256(artifact).hexdigest() != result["artifact_sha256"]:
        raise ValueError("CUDA artifact digest mismatch")
    reference = json.loads(Path(__file__).with_name("cuda_release_reference.json").read_text())
    with np.load(io.BytesIO(artifact), allow_pickle=False) as npz:
        if set(npz.files) != {"bitstrings", "probabilities"}:
            raise ValueError("CUDA artifact fields mismatch")
        np.testing.assert_array_equal(npz["bitstrings"], fixture("26q")["bitstrings"])
        p = npz["probabilities"]
        if p.shape != (64,) or not np.all(np.isfinite(p) & (p >= 0) & (p <= 1)):
            raise ValueError("Invalid CUDA probabilities")
        np.testing.assert_allclose(p * 2**26, reference["probabilities_scale_2_26"],
                                   rtol=3e-3, atol=1e-3)
    result["reference_sha256"] = reference["source_artifact_sha256"]
    result["mathematics_verified"] = True
    return result


def cuda_resources():
    return {
        "cpus": PROFILE["cpus"], "memory": PROFILE["memory_gb"], "use_spot": False,
        "any_of": [{"accelerators": f"{gpu}:1"} for gpu in PROFILE["accelerators"]],
    }


def task_config(image, infra, name=None):
    if not re.fullmatch(r"k8s(?:/[A-Za-z0-9_.-]+)?", infra):
        raise ValueError("The CUDA canary requires Kubernetes through SkyPilot")
    task = {
        "name": name or "wqs-held-cuda",
        "resources": {**cuda_resources(), "infra": infra, "image_id": "docker:" + image},
        "config": {"kubernetes": {"set_pod_resource_limits": True,
            "pod_config": {"spec": {"automountServiceAccountToken": False, "containers": [
                {"name": "ray-node", "imagePullPolicy": "IfNotPresent",
                 "resources": {"requests": {"ephemeral-storage": "30G"},
                               "limits": {"ephemeral-storage": "30G"}},
                 "env": [{"name": "UV_EXCLUDE_NEWER", "value": "2026-08-01"}]},
            ]}}}},
        "run": ("cd /opt/qsim && /usr/bin/sudo -n -H -u qsim "
                "--preserve-env=CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH "
                "/opt/qsim-venv/bin/python /opt/qsim/qualify.py --held-release"),
    }

    if name:
        task["resources"]["labels"] = {
            "workload": "qsim", managed_evidence.LABEL: name,
        }
    return task


def persist(path, record):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as stream:
        json.dump(record, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def native_result(cli, record, journal):
    while True:
        native = controller._owned_native_row(
            cli, record, *controller.managed_queue_indexes(cli.queue()),
        )
        if native is not None:
            job_id = native['job_id']
            if record['managed_id'] is None:
                record['managed_id'] = job_id
                persist(journal, record)
            with store.connect() as db:
                db.execute('UPDATE managed_allocations SET managed_id=? WHERE name=?',
                           (job_id, record['managed_name']))
            if native['status'] in controller.MANAGED_TERMINAL:
                return native
        time.sleep(3)


def wait_retirement(name):
    while True:
        with store.connect() as db:
            row = db.execute('SELECT * FROM managed_allocations WHERE name=?', (name,)).fetchone()
        if row is None:
            raise ValueError('Missing held canary allocation watch')
        if row['retired_at'] is not None:
            return row
        time.sleep(3)


def execute(cli, sha, owner, image, native_sha, catalog_sha):
    if (not re.fullmatch(r"[0-9a-f]{40}", sha) or not owner
            or not re.fullmatch(IMAGE, image) or not re.fullmatch(HEX, native_sha)
            or not re.fullmatch(HEX, catalog_sha)):
        raise ValueError("Invalid held CUDA release identity")
    with store.connect() as db:
        state = release_control.snapshot(db)
    if state["release"] != sha or state["smoke_owner"] != owner or state["pending"]:
        raise ValueError("Matching drained smoke admission required")
    if cli is None:
        cli = controller._managed_config(default_instance='wqs-held-cuda')
    context = {"sha": sha, "owner": owner, "worker_image": image, "native_sha256": native_sha,
               "fixture_sha256": fixed_request_sha(), "profile": PROFILE}
    name = controller.managed_job_name(cli.scope, sha, owner)
    journal = settings.DATA / ("held-cuda-" + sha + ".json")
    with journal.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        new_attempt = not journal.exists()
        if not new_attempt:
            record = json.loads(journal.read_text())
            if (record['context'] != context or record.get('managed_name') != name
                    or record.get('managed_scope') != cli.scope or record.get('catalog_sha256') != catalog_sha):
                raise ValueError('Held CUDA journal identity mismatch')
            if record.get('status') == 'verified':
                return record
            if record.get('status') == 'failed':
                raise ValueError('Existing held CUDA job failed')
        else:
            infra = os.environ.get("QSIM_SKY_INFRA", "k8s")
            task = task_config(image, infra, name)
            record = {"context": context, "managed_name": name, "managed_scope": cli.scope,
                      "managed_id": None, "catalog_sha256": catalog_sha, "status": "launch_intent"}
            persist(journal, record)
        with store.connect() as db:
            db.execute('INSERT OR IGNORE INTO managed_allocations(name) VALUES(?)', (name,))
        if new_attempt:
            record['managed_id'] = cli.submit(name, json.dumps(task, allow_nan=False))
            persist(journal, record)
        if 'terminal_at' not in record:
            native = native_result(cli, record, journal)
            record.update(native_status=native['status'], terminal_at=time.time(),
                          native_times={key: native.get(key) for key in ('submitted_at', 'start_at', 'end_at')},
                          native_duration_seconds=native.get('job_duration'))
            persist(journal, record)
        with store.connect() as db:
            db.execute('UPDATE managed_allocations SET managed_id=?,terminal_at=? WHERE name=?',
                       (record['managed_id'], record['terminal_at'], name))
        # SkyPilot can report SUCCEEDED before it copies the final logs off
        # the worker. Wait for its allocation to retire before reading them.
        retired = wait_retirement(name)
        allocation = managed_evidence.read_allocation(retired)
        record.update(retired=True, retired_at=retired['retired_at'])
        if (record['native_status'] != 'SUCCEEDED' or retired['ambiguous']
                or not managed_evidence.verified_allocation(
                    allocation, name, record['managed_id'], image,
                    gpus=1, cpus=PROFILE['cpus'], memory=PROFILE['memory_gb'],
                    storage=PROFILE['ephemeral_storage_gb'])):
            record['status'] = 'failed'
            persist(journal, record)
            raise ValueError('Managed CUDA job or allocation evidence failed')
        record['result'] = verify_result(cli.logs(record['managed_id']), native_sha)
        record.update(status='verified', allocation=allocation)
        persist(journal, record)
        return record


def main():
    import signal

    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("sha", "owner", "image", "native-sha", "catalog-sha"):
        parser.add_argument("--" + field, required=True)
    args = parser.parse_args()
    os.umask(0o077)

    def terminate(_signum, _frame):
        raise InterruptedError("Held CUDA verifier interrupted")

    signal.signal(signal.SIGTERM, terminate)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            record = execute(None, args.sha, args.owner, args.image, args.native_sha, args.catalog_sha)
        print(json.dumps(record))
    except Exception as exc:
        raise SystemExit("Held CUDA canary failed: " + type(exc).__name__) from None


if __name__ == "__main__":
    main()
