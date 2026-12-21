"""Guest preflight fixtures use no real Docker or network access."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools.ci import image_preflight as check


def test_preflight_before_candidate():
    job = yaml.safe_load(Path(".github/workflows/ci.yml").read_text())["jobs"]["image"]
    trusted, preflight, checkout = job["steps"][:3]
    assert trusted["with"]["path"] == "trusted"
    assert trusted["with"]["ref"] == "${{ github.sha }}"
    assert preflight["run"] == "python3 -I trusted/tools/ci/image_preflight.py"
    assert preflight["timeout-minutes"] == 1
    assert checkout["with"]["path"] == "candidate"


@pytest.mark.parametrize(
    "drift",
    [
        "",
        "root",
        "wrong_user",
        "stale",
        "credential",
        "dangling",
        "kube",
        "shared",
        "host_socket",
        "remote",
        "volume",
        "container",
        "image",
        "physical",
        "denial_missing",
    ],
)
def test_disposable_guest(monkeypatch, tmp_path, drift):
    home = tmp_path / "home"
    runner = home / "actions-runner"
    runner.mkdir(parents=True)
    reg = tmp_path / "registration"
    reg.mkdir()
    workspace = tmp_path / "workspace"
    (workspace / "trusted").mkdir(parents=True)
    if drift == "credential":
        (reg / ".credentials").touch()
    if drift == "dangling":
        (runner / ".credentials_rsaparams").symlink_to(reg / ".missing")
    if drift == "stale":
        (workspace / "candidate").mkdir()
    monkeypatch.setattr(check, "HOME", home)
    monkeypatch.setattr(check, "REGISTRATION", reg)
    monkeypatch.setattr(check.os, "geteuid", lambda: {"root": 0, "wrong_user": 1002}.get(drift, 1001))
    monkeypatch.setattr(check.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1001))
    monkeypatch.setattr(check.Path, "is_socket", lambda _: True)
    monkeypatch.setattr(check.Path, "exists", lambda _: False)
    proxy = "http://192.0.2.100:3128"
    env = {
        "http_proxy": proxy,
        "https_proxy": proxy,
        "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_NAME": "wqs-image-" + "a" * 32,
        "EXPECTED_RUNNER": "wqs-image-" + "a" * 32,
    }
    if drift == "kube":
        env["KUBECONFIG"] = "forbidden"
    monkeypatch.setattr(check.os, "environ", env)
    mounts = "1 2 3:0 / / rw - ext4 /dev/vda1 rw\n"
    if drift == "shared":
        mounts += "4 2 3:1 / /mnt rw - virtiofs shared rw\n"
    if drift == "host_socket":
        mounts += "4 2 3:1 /docker.sock /run/docker.sock rw - tmpfs tmpfs rw\n"
    monkeypatch.setattr(check.Path, "read_text", lambda _: mounts)

    def command(*args):
        if args[0] == "systemd-detect-virt":
            return "none" if drift == "physical" else "kvm"
        if args[1] == "context":
            return "tcp://remote" if drift == "remote" else "unix:///var/run/docker.sock"
        if args[1] == "info":
            return check.socket.gethostname() + " linux x86_64"
        return "previous" if args[1] == drift else ""

    calls = []

    class Proxy:
        def __init__(self, host, port, timeout):
            assert host == "192.0.2.100" and port == 3128 and 0 < timeout <= 5

        def request(self, method, target):
            calls.append((method, target))

        def getresponse(self):
            return SimpleNamespace(status=200 if drift == "denial_missing" else 403)

        def close(self):
            pass

    monkeypatch.setattr(check, "command", command)
    monkeypatch.setattr(check.http.client, "HTTPConnection", Proxy)
    if drift:
        with pytest.raises(ValueError):
            check.verify()
    else:
        check.verify()
        assert calls == [("CONNECT", "192.0.2.1:443")]
