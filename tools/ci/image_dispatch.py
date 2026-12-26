"""Hosted checks shared by the pinned WQS controller and its dispatch branch."""

import base64
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from tools.ci.local_attempt import API, validate_parent, workflow_matches

REPO = "Wehden/wqs-quantum-sim"
REPO_ID = 1414855741
WORKFLOW = ".github/workflows/ci.yml"
BRANCH = "codex/wqs-image-dispatch-v1"
CONTROLLER = "WQS image assignment"
IMAGE = "Standpunkt image checks"
VALIDATOR = "Validate image dispatch"
RUNS = "/actions/runs/"
DISPATCH = "/actions/workflows/ci.yml"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def positive(value):
    return type(value) is int and value > 0


def number(raw):
    require(re.fullmatch("[1-9][0-9]{0,18}", raw), "Malformed identity")
    return int(raw)


def label(value):
    return isinstance(value, str) and re.fullmatch("wqs-image-[0-9a-f]{32}", value)


def revision(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{40}", value)


def status():
    value = json.loads(os.environ.get("WQS_DOCKER_CI_STATUS", ""))
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "schema",
            "state",
            "observed_at",
            "dispatch_before",
            "runner_id",
            "label",
            "retired_runner_ids",
        }
        and positive(value["schema"])
        and value["schema"] == 1
        and positive(value["observed_at"]),
        "unknown Docker capacity",
    )
    age = int(time.time()) - value["observed_at"]
    require(-15 <= age <= 120, "stale Docker capacity")
    retired = value["retired_runner_ids"]
    require(
        isinstance(retired, list) and all(map(positive, retired)) and len(set(retired)) == len(retired),
        "invalid retirement evidence",
    )
    if value["state"] == "ready":
        require(
            positive(value["runner_id"])
            and value["runner_id"] not in retired
            and label(value["label"])
            and positive(value["dispatch_before"])
            and value["observed_at"] < value["dispatch_before"],
            "inconsistent Docker slot",
        )
    else:
        require(
            value["state"] in ("busy", "offline", "draining", "unknown")
            and all(value[key] is None for key in ("runner_id", "label", "dispatch_before")),
            "inconsistent Docker state",
        )
    return value


def ready():
    require(
        all(os.environ.get(name) == "true" for name in ("WQS_LOCAL_CI_ENABLED", "WQS_DOCKER_CI_ENABLED")),
        "local Docker CI disabled",
    )
    slot = status()
    require(slot["state"] == "ready", "Docker slot " + slot["state"])
    require(int(time.time()) < slot["dispatch_before"], "Docker slot expired")
    return slot


@dataclass(frozen=True)
class Attempt:
    parent: int
    attempt: int
    checkout: str
    runner: int
    generation: str
    dispatch: str

    def __post_init__(self):
        require(
            all(map(positive, (self.parent, self.attempt, self.runner)))
            and label(self.generation)
            and revision(self.checkout)
            and revision(self.dispatch),
            "Invalid attempt",
        )
        require(
            self.dispatch == os.environ.get("WQS_DOCKER_DISPATCH_SHA"),
            "Unapproved dispatch revision",
        )

    def title(self, retired=False):
        kind = "retired" if retired else "image"
        return f"ci-{kind}-{self.parent}-{self.attempt}-{self.checkout}-{self.runner}"

    def marker(self, run_id):
        return {
            "parent": self.parent,
            "attempt": self.attempt,
            "checkout": self.checkout,
            "child": run_id,
            "runner": self.runner,
            "generation": self.generation,
            "dispatch": self.dispatch,
            "cuda": os.environ.get("WQS_HELD_GPU_CANARY", ""),
        }

    def inputs(self, child=None):
        return {
            "parent": str(self.parent),
            "attempt": str(self.attempt),
            "checkout": self.checkout,
            "runner": str(self.runner),
            "generation": self.generation,
            "mode": "retired" if child else "image",
            "child": str(child or ""),
            "cuda": os.environ.get("WQS_HELD_GPU_CANARY", ""),
        }

    def check_slot(self):
        slot = ready()
        require(
            (slot["runner_id"], slot["label"]) == (self.runner, self.generation),
            "Docker slot changed",
        )
        return slot


def inventory(api, path, key):
    data = api("GET", path)
    values = data[key]
    require(
        isinstance(values, list)
        and len(values) == data["total_count"] <= 100
        and len({item["id"] for item in values}) == len(values),
        "Incomplete " + key + " inventory",
    )
    return values


def jobs(api, run, attempt=1):
    values = inventory(api, f"{RUNS}{run}/attempts/{attempt}/jobs?per_page=100", "jobs")
    require(
        all(job["run_id"] == run and job["run_attempt"] == attempt and positive(job["id"]) for job in values),
        "Wrong job producer",
    )
    require(len({job["name"] for job in values}) == len(values), "Duplicate jobs")
    return {job["name"]: job for job in values}


def hosted(job):
    return (
        positive(job.get("runner_id"))
        and job.get("runner_group_name") == "GitHub Actions"
        and job.get("labels") == ["ubuntu-24.04"]
    )


def approval(api, checkout, head):
    digest = os.environ.get("WQS_DOCKER_PARENT_SHA256", "")
    require(re.fullmatch("[0-9a-f]{64}", digest), "No valid workflow approval")
    for sha in (checkout, head):
        require(revision(sha), "Bad workflow revision")
        data = api("GET", f"/contents/{WORKFLOW}?ref={sha}")
        require(
            data.get("type") == "file" and data.get("path") == WORKFLOW and data.get("encoding") == "base64",
            "Workflow contents unavailable",
        )
        content = base64.b64decode(data["content"].replace("\n", ""), validate=True)
        require(
            content and hashlib.sha256(content).hexdigest() == digest,
            "Unapproved parent workflow",
        )


def active_run(read, run_id, attempt):
    """Wait only for a queued aggregate to catch up. Never repeat a dispatch."""
    deadline = time.monotonic() + 20
    for poll in range(11):
        run = read()
        require(run["id"] == run_id and run["run_attempt"] == attempt, "Run identity changed")
        status = run["status"]
        require(run.get("conclusion") is None, "Run already concluded")
        if status == "in_progress":
            return run
        require(status == "queued", f"Inactive run {run_id}: {status!r}")
        if poll == 0:
            print(f"Run {run_id} attempt {attempt} reported queued. Rechecking the same run.", flush=True)
        if poll == 10 or time.monotonic() + 2 > deadline:
            raise ValueError(f"Run {run_id} attempt {attempt} remained queued")
        time.sleep(2)


def controller(api, attempt, receipt=False):
    parent = active_run(
        lambda: validate_parent(api, attempt.parent, attempt.attempt, attempt.checkout),
        attempt.parent, attempt.attempt,
    )
    require(
        parent["id"] == attempt.parent
        and parent["repository"]["id"] == REPO_ID
        and parent["status"] == "in_progress"
        and positive(parent.get("workflow_id")),
        "Wrong parent",
    )
    for name in ("actor", "triggering_actor"):
        actor = parent[name]
        require(
            positive(actor["id"]) and actor["login"] and actor["login"] != "dependabot[bot]",
            "Restricted actor",
        )
    job = jobs(api, attempt.parent, attempt.attempt).get(CONTROLLER, {})
    require(
        hosted(job) and job["status"] == "in_progress",
        "Missing active hosted controller",
    )
    if not receipt:
        approval(api, attempt.checkout, parent["head_sha"])
    return parent


def unique(api, attempt, parent, retired=False):
    query = urlencode(
        {
            "event": "workflow_dispatch",
            "branch": BRANCH,
            "created": ">=" + parent["run_started_at"],
            "per_page": 100,
        }
    )
    runs = inventory(api, DISPATCH + "/runs?" + query, "workflow_runs")
    prefix = f"ci-{'retired' if retired else 'image'}-{attempt.parent}-{attempt.attempt}-"
    matches = [r for r in runs if r["display_title"].startswith(prefix)]
    require(
        not matches or matches[0]["display_title"] == attempt.title(retired),
        "Competing dispatch",
    )
    require(len(matches) <= 1, "Ambiguous dispatch")
    return matches[0]["id"] if matches else None


def child_run(api, attempt, parent, run_id, retired=False):
    # The POST can return before Actions publishes the computed run-name.
    # Never accept a placeholder or retry a different identity.
    expected = attempt.title(retired)
    for poll in range(4):
        run = read_dispatch(api, attempt, parent, run_id)
        title = run["display_title"]
        if title == expected:
            return run
        require(
            poll < 3 and run["status"] in ("requested", "pending", "queued")
            and run.get("conclusion") is None and isinstance(title, str)
            and not title.startswith(("ci-image-", "ci-retired-")),
            "Wrong dispatch title",
        )
        print(f"Waiting for dispatch {run_id} run-name on the same queued attempt.", flush=True)
        time.sleep(2)


def read_dispatch(api, attempt, parent, run_id):
    run = api("GET", RUNS + str(run_id))
    require(
        run["id"] == run_id
        and run["event"] == "workflow_dispatch"
        and run["run_attempt"] == 1
        and run["head_sha"] == attempt.dispatch
        and run["head_branch"] == BRANCH
        and run["workflow_id"] == parent["workflow_id"]
        and workflow_matches(run["path"], "ci.yml")
        and run["repository"]["id"] == run["head_repository"]["id"] == REPO_ID,
        "Wrong dispatch identity",
    )
    for name in ("actor", "triggering_actor"):
        actor = run[name]
        require(
            actor["id"] == 41898282 and actor["login"] == "github-actions[bot]",
            "Not an Actions dispatch",
        )
    return run


def final_jobs(api, attempt, run, retired=False):
    require(run["status"] == "completed", "Child still active")
    result = jobs(api, run["id"])
    require(
        set(result) == {VALIDATOR, IMAGE} and all(j["status"] == "completed" for j in result.values()),
        "Missing terminal jobs",
    )
    check, image = result[VALIDATOR], result[IMAGE]
    require(hosted(check) and check["conclusion"] == "success", "Validation did not pass")
    if retired:
        require(
            image["conclusion"] == "skipped" and not image.get("runner_id"),
            "Unexpected receipt execution",
        )
    elif image.get("runner_id"):
        require(
            image["runner_id"] == attempt.runner
            and image["runner_name"] == attempt.generation
            and image["runner_group_name"] == "wqs-image-ci"
            and attempt.generation in image["labels"],
            "Unexpected image runner",
        )
    return image


def authorize(api, attempt, run_id, child=None):
    parent = controller(api, attempt, receipt=bool(child))
    run = active_run(lambda: child_run(api, attempt, parent, run_id, bool(child)), run_id, 1)
    require(
        run["status"] == "in_progress" and unique(api, attempt, parent, bool(child)) == run_id,
        "Invalid or replayed child",
    )
    from tools.ci.image_artifacts import assignment_marker

    assignment_marker(api, attempt, parent, child or run_id)
    require(
        unique(api, attempt, parent) == (child or run_id),
        "Competing child after marker",
    )
    if child:
        image = final_jobs(api, attempt, child_run(api, attempt, parent, child))
        value = status()
        require(
            image["runner_id"] == attempt.runner and attempt.runner in value["retired_runner_ids"],
            "Missing retirement evidence",
        )
        Path("retirement.json").write_text(
            json.dumps(
                {
                    "receipt": run_id,
                    "child": child,
                    "runner": attempt.runner,
                    "job": image["id"],
                    "observed_at": value["observed_at"],
                    "correlation": attempt.title(),
                }
            )
        )
    else:
        snapshot = status()
        if snapshot["state"] == "busy" and all(
            os.environ.get(key) == "true" for key in ("WQS_LOCAL_CI_ENABLED", "WQS_DOCKER_CI_ENABLED")
        ):
            Path("busy.json").write_text(
                json.dumps(
                    {
                        "child": run_id,
                        "observed_at": snapshot["observed_at"],
                        "correlation": attempt.title(),
                    }
                )
            )
            output(busy="true")
        else:
            attempt.check_slot()
    return parent


def api_client():
    require(os.environ["GITHUB_REPOSITORY"] == REPO, "Wrong repository")
    api = API(REPO, os.environ["GH_TOKEN"])
    api.version = "2026-03-10"
    return api


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        for key, value in values.items():
            require(
                "\n" not in str(value) and "\r" not in str(value),
                "Invalid workflow output",
            )
            print(f"{key}={value}", file=out)


def parse_dispatch(inputs):
    """Treat absent optional empty strings as empty, preserving every identity check."""
    require(isinstance(inputs, dict), "Invalid dispatch envelope")
    inputs = inputs.copy()
    for key in ("child", "cuda"):
        if inputs.get(key) is None:
            kind = "null" if key in inputs else "omitted"
            print(f"Dispatch optional input {key} was {kind}. Checking against the expected value.")
            inputs[key] = ""
    require(all(isinstance(v, str) for v in inputs.values()), "Non-string dispatch input")
    required = {"parent", "attempt", "checkout", "runner", "generation", "mode"}
    require(required <= inputs.keys(), "Missing required dispatch inputs")
    require(set(inputs) == required | {"child", "cuda"}, "Unexpected dispatch keys")
    attempt = Attempt(
        number(inputs["parent"]),
        number(inputs["attempt"]),
        inputs["checkout"],
        number(inputs["runner"]),
        inputs["generation"],
        os.environ["GITHUB_SHA"],
    )
    child = number(inputs["child"]) if inputs["mode"] == "retired" else None
    expected = attempt.inputs(child)
    mismatch = sorted(k for k in expected if inputs[k] != expected[k])
    require(not mismatch, "Dispatch mismatch in " + ", ".join(mismatch))
    return attempt, child


if __name__ == "__main__":
    require(os.environ["GITHUB_REF"] == "refs/heads/" + BRANCH, "Wrong dispatch ref")
    inputs = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["inputs"]
    attempt, child = parse_dispatch(inputs)
    parent = authorize(api_client(), attempt, number(os.environ["GITHUB_RUN_ID"]), child)
    if not child and not Path("busy.json").exists():
        output(
            generation=attempt.generation,
            checkout=attempt.checkout,
            event=parent["event"],
            head=parent["head_sha"],
        )
