"""Image handoff. Never load an archive or execute files from a producer."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

from tools.cd.bundle import checksum
from tools.cd.release import CUDA_TARGET, TARGETS, validate_bundle
from tools.ci.image_dispatch import (
    CONTROLLER,
    RUNS,
    Attempt,
    api_client,
    child_run,
    final_jobs,
    hosted,
    inventory,
    jobs,
    number,
    output,
    positive,
    require,
    unique,
)

JUNIT = "physics-joined.xml"
INVENTORY = "tested.json"
MAX_BYTES = 24 * 1024**3


def files(cuda):
    targets = (*TARGETS, CUDA_TARGET) if cuda else TARGETS
    return {target + ext for target in targets for ext in (".tar", ".json")}


def proof(root, xml, sha, cuda, producer):
    require(
        all((root / name).is_file() and not (root / name).is_symlink() for name in files(cuda))
        and xml.is_file()
        and not xml.is_symlink(),
        "Missing or linked proof",
    )
    records = validate_bundle(root, sha, cuda)
    tested = {}
    for target, record in records.items():
        require(
            type(record["schema"]) is int and re.fullmatch("sha256:[0-9a-f]{64}", record["image_id"]),
            "Invalid tested identity",
        )
        tested[target] = {
            "image": record["image_id"],
            "config": record["config_digest"],
            "native": record.get("native_sha256"),
            "archive": record["archive_sha256"],
            "manifest": checksum(root / (target + ".json")),
        }
    return {
        "producer": producer,
        "checkout": sha,
        "tested": tested,
        "physics": checksum(xml),
    }


def capture():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    inputs = event["inputs"]
    sha = os.environ["CHECKOUT"]
    root = Path("../candidate/build/release")
    xml = Path("../candidate/test-results") / JUNIT
    cuda = (root / (CUDA_TARGET + ".json")).exists()
    require(
        {file.name for file in root.iterdir()} == files(cuda),
        "Unexpected release outputs",
    )
    producer = {
        "child": number(os.environ["GITHUB_RUN_ID"]),
        "attempt": 1,
        "job": "image",
        "runner": number(inputs["runner"]),
        "parent": number(inputs["parent"]),
        "parent_attempt": number(inputs["attempt"]),
        "head": os.environ["PARENT_HEAD"],
        "event": os.environ["PARENT_EVENT"],
        "cuda": os.environ["WQS_HELD_GPU_CANARY"],
    }
    require(
        os.environ["GITHUB_JOB"] == "image" and os.environ["GITHUB_RUN_ATTEMPT"] == "1",
        "Unexpected producing job",
    )
    with (root / INVENTORY).open("x") as out:
        json.dump(proof(root, xml, sha, cuda, producer), out)


def artifacts(api, run):
    values = inventory(api, f"{RUNS}{run}/artifacts?per_page=100", "artifacts")
    require(len({item["name"] for item in values}) == len(values), "Duplicate artifacts")
    return {item["name"]: item for item in values}


def unpack(stream, expected, root):
    with zipfile.ZipFile(stream) as archive:
        require(
            len(archive.namelist()) == len(expected)
            and set(archive.namelist()) == set(expected)
            and sum(item.file_size for item in archive.infolist()) <= MAX_BYTES,
            "Invalid ZIP inventory",
        )
        for item in archive.infolist():
            limit = MAX_BYTES if item.filename.endswith(".tar") else 16 * 1024**2
            require(
                item.orig_filename == item.filename
                and Path(item.filename).name == item.filename
                and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG)
                and item.file_size <= limit,
                "Unsafe artifact member",
            )
            with (
                archive.open(item) as source,
                (root / item.filename).open("xb") as target,
            ):
                shutil.copyfileobj(source, target, 1024**2)


def download(api, item, run, sha, expected, root):
    require(
        positive(item["id"])
        and item["workflow_run"]["id"] == run
        and item["workflow_run"]["head_sha"] == sha
        and item["expired"] is False
        and re.fullmatch("sha256:[a-f0-9]{64}", item["digest"])
        and 0 < item["size_in_bytes"] <= MAX_BYTES,
        "Unverified artifact producer",
    )
    request = urllib.request.Request(api.root + f"/actions/artifacts/{item['id']}/zip")
    # GitHub redirects to signed storage. Never forward the Actions token.
    request.add_unredirected_header("Authorization", "Bearer " + api.token)
    request.add_unredirected_header("X-GitHub-Api-Version", api.version)
    digest = hashlib.sha256()
    with tempfile.TemporaryFile() as stream:
        try:
            with urllib.request.urlopen(request, timeout=45) as source:
                while block := source.read(1024**2):
                    digest.update(block)
                    require(
                        stream.write(block) and stream.tell() <= MAX_BYTES,
                        "Oversized artifact",
                    )
        except OSError:
            raise ValueError("Artifact download failed") from None
        require("sha256:" + digest.hexdigest() == item["digest"], "Artifact digest mismatch")
        unpack(stream, expected, root)
    print(f"Verified artifact {item['id']} {item['digest']} from {run}")


def assignment_marker(api, attempt, parent, run):
    # Require the specific hosted upload step. Another job in the parent run
    # could claim this name first, in which case the immutable upload fails.
    name = f"image-submitted-{attempt.parent}-{attempt.attempt}"
    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        job = jobs(api, attempt.parent, attempt.attempt).get(CONTROLLER, {})
        require(hosted(job) and job["status"] == "in_progress", "Lost assignment controller")
        steps = [step for step in job["steps"] if step["name"] == "Publish image dispatch identity"]
        if len(steps) == 1 and steps[0]["status"] == "completed":
            require(
                steps[0]["conclusion"] == "success",
                "Controller failed to publish identity",
            )
            item = artifacts(api, attempt.parent).get(name)
            if item:
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp)
                    download(
                        api,
                        item,
                        attempt.parent,
                        parent["head_sha"],
                        {"image-submitted.json"},
                        path,
                    )
                    require(
                        json.loads((path / "image-submitted.json").read_text()) == attempt.marker(run),
                        "Child does not match authenticated POST result",
                    )
                return
        time.sleep(2)
    raise ValueError("Missing hosted dispatch identity")


def capacity_marker(api, attempt, run):
    items = artifacts(api, run)
    name = f"busy-{run}-1"
    require(set(items) == {name}, "Missing positive busy receipt")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        download(api, items[name], run, attempt.dispatch, {"busy.json"}, path)
        data = json.loads((path / "busy.json").read_text())
        observed = data.pop("observed_at")
        require(
            positive(observed)
            and -15 <= int(time.time()) - observed <= 120
            and data == {"child": run, "correlation": attempt.title()},
            "Unrelated capacity receipt",
        )


def retirement(api, attempt, run, child, job):
    items = artifacts(api, run)
    name = f"retirement-{run}-1"
    require(set(items) == {name}, "Unexpected receipt inventory")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        download(api, items[name], run, attempt.dispatch, {"retirement.json"}, path)
        data = json.loads((path / "retirement.json").read_text())
        observed = data.pop("observed_at")
        require(
            positive(observed)
            and -15 <= int(time.time()) - observed <= 120
            and data
            == {
                "receipt": run,
                "child": child,
                "runner": attempt.runner,
                "job": job,
                "correlation": attempt.title(),
            },
            "Stale or unrelated retirement receipt",
        )


def verify_junit(xml, worker):
    # Use the verifier from the pinned tree, never a script in the artifact.
    marker = "WQS_VERIFY_PHYSICS_JUNIT"
    verifier = Path("tests/check_worker_image.sh").read_text().split("<<'" + marker + "'\n", 1)[1]
    verifier, end, _ = verifier.partition("\n" + marker)
    require(end and verifier.strip(), "Missing native proof verifier")
    subprocess.run(
        [sys.executable, "-", str(xml)],
        input=verifier,
        text=True,
        check=True,
        timeout=30,
        env={"WQS_JOINED_WORKER_REF": "registry.example.invalid/worker@" + worker},
    )


def fetch(api, attempt, child, job_id):
    parent = api("GET", RUNS + str(attempt.parent))
    require(
        parent["run_attempt"] == attempt.attempt
        and parent["status"] == "in_progress"
        and unique(api, attempt, parent) == child,
        "Stale producer",
    )
    run = child_run(api, attempt, parent, child)
    image = final_jobs(api, attempt, run)
    require(
        run["conclusion"] == image["conclusion"] == "success"
        and image["id"] == job_id
        and image["runner_id"] == attempt.runner,
        "Unsuccessful or wrong producer",
    )
    planned = os.environ.get("WQS_HELD_GPU_CANARY", "")
    cuda = False
    if planned:
        commit = api("GET", "/git/commits/" + attempt.checkout)
        parents = commit["parents"]
        cuda = planned == attempt.checkout or (len(parents) == 2 and parents[1]["sha"] == planned)
    items = artifacts(api, child)
    bundle, physics = f"image-transfer-{child}-1", f"physics-image-results-{child}-1"
    require(set(items) == {bundle, physics}, "Unexpected child artifacts")
    root = Path("verified-images")
    root.mkdir()
    download(api, items[bundle], child, attempt.dispatch, files(cuda) | {INVENTORY}, root)
    download(api, items[physics], child, attempt.dispatch, {JUNIT}, Path("."))
    producer = {
        "child": child,
        "attempt": 1,
        "job": "image",
        "runner": attempt.runner,
        "parent": attempt.parent,
        "parent_attempt": attempt.attempt,
        "head": parent["head_sha"],
        "event": parent["event"],
        "cuda": planned,
    }
    receipt = proof(root, Path(JUNIT), attempt.checkout, cuda, producer)
    require(json.loads((root / INVENTORY).read_text()) == receipt, "Tested image mismatch")
    verify_junit(Path(JUNIT), receipt["tested"]["worker"]["image"])
    (root / INVENTORY).rename(INVENTORY)
    release = parent["event"] == "push" and parent["head_branch"] == "main"
    name = "wqs-release-" + attempt.checkout if release else f"wqs-ci-only-{attempt.parent}-{attempt.attempt}"
    staging = cuda and parent["event"] == "pull_request"
    existing = artifacts(api, attempt.parent)
    require(
        name not in existing and (not staging or "wqs-cuda-staging-" + attempt.checkout not in existing),
        "Ambiguous existing parent artifact",
    )
    output(name=name, staging=str(staging).lower())


def verify_parent(api, attempt):
    items = artifacts(api, attempt.parent)
    root = Path("verified-images")
    tested = json.loads(Path(INVENTORY).read_text())
    expected = files(CUDA_TARGET in tested["tested"])
    targets = [
        (os.environ["NAME"], expected, "ARCHIVE_ID"),
        (
            f"physics-image-results-{attempt.parent}-{attempt.attempt}",
            {JUNIT},
            "PHYSICS_ID",
        ),
    ]
    if os.environ["STAGING"] == "true":
        targets.append(
            (
                "wqs-cuda-staging-" + attempt.checkout,
                {name for name in expected if name.startswith(CUDA_TARGET + ".")},
                "CUDA_ID",
            )
        )
    for name, names, key in targets:
        item = items[name]
        require(item["id"] == number(os.environ[key]), "Wrong parent artifact ID")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            download(api, item, attempt.parent, tested["producer"]["head"], names, path)
            for file in names:
                original = Path(file) if file == JUNIT else root / file
                require(checksum(path / file) == checksum(original), "Parent bytes changed")
    output(verified="true")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        for name, _, key in targets:
            print(
                f"- {name} {items[name]['id']} {items[name]['digest']} verified",
                file=out,
            )


if __name__ == "__main__":
    if sys.argv[1:] == ["capture"]:
        capture()
    else:
        attempt = Attempt(
            number(os.environ["GITHUB_RUN_ID"]),
            number(os.environ["GITHUB_RUN_ATTEMPT"]),
            os.environ["GITHUB_SHA"],
            number(os.environ["SLOT"]),
            os.environ["GENERATION"],
            os.environ["PIN"],
        )
        if sys.argv[1:] == ["fetch"]:
            fetch(
                api_client(),
                attempt,
                number(os.environ["CHILD"]),
                number(os.environ["JOB_ID"]),
            )
        elif sys.argv[1:] == ["verify"]:
            verify_parent(api_client(), attempt)
        else:
            raise SystemExit("Unknown operation")
