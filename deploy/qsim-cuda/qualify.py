"""Run the fixed matrix from the actual candidate image in a SkyPilot job."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import numpy as np

from qsim.qsim_cuda_canary import CASES, fixture


def solve(case, arm, directory, *, export=False):
    source = directory / "input.json"
    output = directory / "result.json"
    source.write_text(json.dumps(fixture(case), sort_keys=True))
    output.unlink(missing_ok=True)
    env = {"PATH": "/usr/bin:/bin", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
    for key in ("CUDA_VISIBLE_DEVICES", "LD_LIBRARY_PATH"):
        if key in os.environ:
            env[key] = os.environ[key]
    started = time.monotonic()
    with tempfile.TemporaryFile(mode="w+") as samples:
        monitor = None
        if arm == "cuda":
            with contextlib.suppress(OSError):
                monitor = subprocess.Popen([
                    "/usr/bin/nvidia-smi", "--query-gpu=memory.used,utilization.gpu",
                    "--format=csv,noheader,nounits", "--loop-ms=100",
                ], stdout=samples, stderr=subprocess.DEVNULL)
        try:
            process = subprocess.run(
                [sys.executable, "-m", "qsim.qsim_cuda_canary", arm, str(source), str(output)],
                check=True, stdout=subprocess.PIPE, text=True, env=env, timeout=120,
            )
        finally:
            if monitor is not None:
                monitor.terminate()
                try:
                    monitor.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    monitor.kill()
                    monitor.wait()
        samples.seek(0)
        telemetry = []
        for line in samples:
            fields = line.replace(" ", "").strip().split(",")
            if len(fields) == 2 and all(field.isdigit() for field in fields):
                telemetry.append(tuple(map(int, fields)))
    elapsed = time.monotonic() - started
    native = json.loads(process.stdout)
    response = json.loads(output.read_text())
    if response["status"] != "SUCCEEDED":
        raise RuntimeError("The worker did not produce a complete result")
    artifact = base64.b64decode(response["artifact"], validate=True)
    with np.load(io.BytesIO(artifact), allow_pickle=False) as data:
        probabilities = data["probabilities"]
        np.testing.assert_array_equal(data["bitstrings"], fixture(case)["bitstrings"])
        if set(data.files) != {"probabilities", "bitstrings"}:
            raise ValueError("Unexpected NPZ fields")
    if probabilities.shape != (64,) or not np.all(
        np.isfinite(probabilities) & (probabilities >= 0) & (probabilities <= 1.000002)
    ):
        raise ValueError("Invalid probabilities")
    np.testing.assert_array_equal(probabilities, response["summary"]["probabilities"])
    if case == "bit-order":
        expected = np.zeros(64)
        expected[2] = 1
        np.testing.assert_allclose(probabilities, expected, atol=2e-6, rtol=0)
    peak_vram_mib = max((memory for memory, _ in telemetry), default=0)
    peak_utilization = max((utilization for _, utilization in telemetry), default=0)
    receipt = {
        "case": case, "arm": arm, "fresh_s": elapsed,
        "worker_s": response["summary"]["elapsed_seconds"],
        "peak_vram_mib": peak_vram_mib, "peak_utilization": peak_utilization,
        "fixture_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "artifact_sha256": hashlib.sha256(artifact).hexdigest(), **native,
    }
    if export:
        receipt["artifact"] = response["artifact"]
        print("WQS_CUDA_RELEASE " + json.dumps(receipt, sort_keys=True), flush=True)
    else:
        print(json.dumps(receipt, sort_keys=True), flush=True)
    return probabilities


def main():
    if os.getuid() != 1000:
        raise RuntimeError("Run the qualification as the image's qsim user")
    if sys.argv[1:] == ["--held-release"]:
        with tempfile.TemporaryDirectory() as directory:
            solve("26q", "cuda", Path(directory), export=True)
        return
    if sys.argv[1:] == ["--check-package"]:
        import qsimcirq

        if qsimcirq.qsim_gpu.__name__ != "qsimcirq.qsim_cuda" or qsimcirq.qsim_custatevec is not None:
            raise RuntimeError("Unexpected native CUDA backend")
        with tempfile.TemporaryDirectory() as directory:
            solve("bit-order", "cpu", Path(directory))
        return
    with tempfile.TemporaryDirectory() as directory:
        for case, (width, _) in CASES.items():
            for trial in range(1 if case == "bit-order" else 3):
                arms = ("cpu", "cuda") if trial % 2 == 0 else ("cuda", "cpu")
                results = {arm: solve(case, arm, Path(directory)) for arm in arms}
                scale = 1 if case == "bit-order" else 2**width
                np.testing.assert_allclose(
                    results["cuda"] * scale, results["cpu"] * scale, atol=1e-3, rtol=3e-3,
                )
                print(json.dumps({"case": case, "trial": trial + 1, "paired": "pass"}), flush=True)


if __name__ == "__main__":
    main()
