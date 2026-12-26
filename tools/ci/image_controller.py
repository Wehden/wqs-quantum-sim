"""One image assignment. No checkout from the candidate runs in this job."""

import json
import os
import signal
import sys
import time
from pathlib import Path

from tools.ci.image_dispatch import (
    BRANCH,
    CONTROLLER,
    DISPATCH,
    IMAGE,
    RUNS,
    Attempt,
    api_client,
    child_run,
    controller,
    final_jobs,
    jobs,
    number,
    output,
    ready,
    require,
    unique,
)
from tools.ci.local_attempt import APIError, write_child_receipt


def note(text):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(stamp, text, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        print(f"- {stamp} {text}", file=out)


def direct(reason):
    note(f"Images on GitHub-hosted Ubuntu. Standpunkt skipped before submission ({reason}).")
    output(lane="hosted", reason=reason, cleanup="unused")


def identity(runner, generation):
    return Attempt(
        number(os.environ["GITHUB_RUN_ID"]),
        number(os.environ["GITHUB_RUN_ATTEMPT"]),
        os.environ["GITHUB_SHA"],
        runner,
        generation,
        os.environ["PIN"],
    )


def submit(api, attempt, state, path, child=None):
    key = "receipt" if child else "image"
    require(key not in state, "Dispatch already attempted")
    state[key] = None
    write_child_receipt(path, state)
    body = {"ref": BRANCH, "inputs": attempt.inputs(child)}
    if not child:
        try:
            attempt.check_slot()
        except ValueError:
            state.pop(key)
            write_child_receipt(path, state)
            return None
    started = time.monotonic()
    result = api("POST", DISPATCH + "/dispatches", body)
    run_id = result["workflow_run_id"]
    require(type(run_id) is int and run_id > 0, "Missing dispatch identity")
    state[key] = run_id
    write_child_receipt(path, state)
    note(f"Dispatched {attempt.title(bool(child))} as run {run_id}.")
    return run_id, started


def cancel(api, attempt, parent, run_id, retired=False):
    accepted = False
    try:
        api("POST", RUNS + str(run_id) + "/cancel")
        accepted = True
    except APIError as error:
        if error.status != 409:
            raise
    note(f"Cancellation of {run_id} accepted={accepted}.")
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        run = child_run(api, attempt, parent, run_id, retired)
        if run["status"] == "completed":
            return run, accepted
        time.sleep(2)
    raise ValueError("Terminal cancellation unconfirmed")


def monitor(api, attempt, parent, run_id, started):
    deadline = started + 120
    assigned = expired = accepted = False
    while True:
        run = child_run(api, attempt, parent, run_id)
        if run["status"] == "completed":
            break
        image = jobs(api, run_id).get(IMAGE, {})
        observed = time.monotonic()
        if image.get("runner_id") and not assigned:
            require(image["runner_id"] == attempt.runner, "Wrong assignment")
            assigned = True
            # A late assignment still forbids fallback, but cannot extend the queue budget.
            if observed < deadline:
                deadline = observed + 45 * 60
            note(f"Image job {image['id']} assigned runner {attempt.runner}.")
        if time.monotonic() >= deadline:
            expired = not assigned
            run, accepted = cancel(api, attempt, parent, run_id)
            break
        time.sleep(min(10 if assigned else 2, max(0, deadline - time.monotonic())))
    require(unique(api, attempt, parent) == run_id, "Producer became ambiguous")
    image = final_jobs(api, attempt, run)
    if not image.get("runner_id"):
        require(
            {"runner_id", "runner_name", "steps"} <= image.keys()
            and image["steps"] == []
            and (image["runner_id"] is None or type(image["runner_id"]) is int and image["runner_id"] == 0)
            and image["runner_name"] in (None, ""),
            "Unassigned inventory incomplete",
        )
        if not assigned and run["conclusion"] == "success" and image["conclusion"] == "skipped":
            from tools.ci.image_artifacts import capacity_marker

            capacity_marker(api, attempt, run_id)
            return "busy slot"
        require(
            not assigned
            and expired
            and accepted
            and run["conclusion"] == "cancelled"
            and image["conclusion"] == "cancelled",
            "Cannot prove unassigned expiry",
        )
        return "unassigned expiry"
    return run, image


def retire(api, attempt, parent, state, path, image):
    from tools.ci.image_artifacts import retirement

    deadline = time.monotonic() + 300
    # Repository variables resolve when a run queues. Allow disposal and publication.
    time.sleep(90)
    run_id, _ = submit(api, attempt, state, path, state["image"])
    while time.monotonic() < deadline:
        receipt = child_run(api, attempt, parent, run_id, True)
        if receipt["status"] == "completed":
            require(
                unique(api, attempt, parent, True) == run_id and receipt["conclusion"] == "success",
                "Missing retirement receipt",
            )
            final_jobs(api, attempt, receipt, True)
            retirement(api, attempt, run_id, state["image"], image["id"])
            require(time.monotonic() <= deadline, "Retirement deadline exceeded")
            note(f"Retired runner {attempt.runner} confirmed in {run_id}.")
            return
        time.sleep(3)
    raise ValueError("Retirement not confirmed")


def cleanup(api, path):
    if not path.exists():
        return
    state = json.loads(path.read_text())
    if state.get("terminal") or "image" not in state:
        return
    attempt = identity(state["runner"], state["generation"])
    parent = api("GET", RUNS + str(attempt.parent))
    require(
        parent["run_attempt"] == attempt.attempt and parent["id"] == attempt.parent,
        "Parent changed during cleanup",
    )
    for key in ("image", "receipt"):
        if key not in state:
            continue
        retired = key == "receipt"
        run_id = state[key]
        if run_id is None:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                run_id = unique(api, attempt, parent, retired)
                if run_id:
                    break
                time.sleep(2)
        require(run_id, "Unresolved dispatch, reconcile this attempt before reuse")
        run = child_run(api, attempt, parent, run_id, retired)
        if run["status"] != "completed":
            run, _ = cancel(api, attempt, parent, run_id, retired)
        note(
            f"Interrupted {key} {run_id} terminal {run['conclusion']}. "
            f"Confirm supervisor retirement for any assigned runner {attempt.runner}."
        )


def route(api, path):
    require(not path.exists(), "Previous dispatch needs reconciliation")
    try:
        slot = ready()
    except (ValueError, TypeError) as error:
        return direct(str(error) if type(error) is ValueError else "unknown Docker capacity")
    try:
        attempt = identity(slot["runner_id"], slot["label"])
        parent = controller(api, attempt)
        branch = api("GET", "/git/ref/heads/" + BRANCH)
        require(branch["object"]["sha"] == attempt.dispatch, "Dispatch ref moved")
    except (APIError, ValueError, KeyError, TypeError, AttributeError):
        return direct("parent or dispatch approval unavailable")
    require(not unique(api, attempt, parent), "Previous image dispatch exists")
    state = {"runner": attempt.runner, "generation": attempt.generation}
    note(
        f"{parent['event']} {attempt.title()} age {int(time.time()) - slot['observed_at']}s. "
        f"Hosted controller {CONTROLLER}, dispatch revision {attempt.dispatch}."
    )
    sent = submit(api, attempt, state, path)
    if not sent:
        return direct("expired or changed Docker capacity")
    run_id, started = sent
    write_child_receipt(path, dict(state, started=started))
    write_child_receipt(path.with_name("image-submitted.json"), attempt.marker(run_id))
    output(submitted="true")


def reconcile(api, path):
    state = json.loads(path.read_text())
    attempt = identity(state["runner"], state["generation"])
    run_id = state["image"]
    parent = api("GET", RUNS + str(attempt.parent))
    require(
        parent["run_attempt"] == attempt.attempt and parent["status"] == "in_progress",
        "Inactive parent after dispatch",
    )
    monitored = monitor(api, attempt, parent, run_id, state["started"])
    if isinstance(monitored, str):
        write_child_receipt(path, dict(state, terminal=True))
        note(f"Child {run_id} {monitored}, no execution. Hosted fallback.")
        return output(lane="hosted", reason=monitored, cleanup="unused", child=run_id)
    run, image = monitored
    note(f"Image job {image['id']}, runner {attempt.runner}, result {image['conclusion']}. Hosted build skipped.")
    retire(api, attempt, parent, state, path, image)
    require(unique(api, attempt, parent) == run_id, "Competing producer during retirement")
    write_child_receipt(path, dict(state, terminal=True))
    require(
        run["conclusion"] == image["conclusion"] == "success",
        "Assigned image work failed",
    )
    output(
        lane="local",
        reason="assigned",
        cleanup="retired",
        runner=attempt.runner,
        generation=attempt.generation,
        child=run_id,
        job=image["id"],
    )


if __name__ == "__main__":

    def interrupt(signum, frame):
        raise KeyboardInterrupt("Controller interrupted")

    signal.signal(signal.SIGTERM, interrupt)
    path = Path(os.environ["RUNNER_TEMP"]) / "image-intent.json"
    if sys.argv[1:] == ["--cleanup"]:
        cleanup(api_client(), path)
    elif sys.argv[1:] == ["--monitor"]:
        reconcile(api_client(), path)
    else:
        route(api_client(), path)
