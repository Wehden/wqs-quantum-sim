"""Read-only checks on the fresh runner before checking out candidate code."""

import http.client
import ipaddress
import os
import pwd
import socket
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path("/home/runner")
REGISTRATION = Path("/run/wqs-registration")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=5).stdout.strip()


def verify():
    env = os.environ
    require(os.geteuid() == pwd.getpwnam("runner").pw_uid != 0, "Wrong guest UID")
    require(env["RUNNER_NAME"] == env["EXPECTED_RUNNER"], "Wrong slot generation")
    require(command("systemd-detect-virt", "--vm") in ("kvm", "qemu"), "Expected virtual guest")
    require({p.name for p in Path(env["GITHUB_WORKSPACE"]).iterdir()} == {"trusted"}, "Prior workspace data")
    require(
        not any(
            env.get(name)
            for name in (
                "KUBECONFIG",
                "KUBERNETES_SERVICE_HOST",
                "RUNNER_TOKEN",
                "ACTIONS_RUNNER_INPUT_JITCONFIG",
                "DOCKER_HOST",
                "SSH_AUTH_SOCK",
            )
        ),
        "Unexpected credentials or external service",
    )
    for directory in (REGISTRATION, HOME / "actions-runner"):
        # The listener still owns .runner metadata. The job hook must have removed
        # both bootstrap secrets and their symlinks before the first job step.
        require(
            not {".credentials", ".credentials_rsaparams"}.intersection(p.name for p in directory.iterdir()),
            "Runner credentials remain",
        )
    require(
        not (HOME / ".kube").exists() and not Path("/var/run/secrets/kubernetes.io").exists(),
        "Unexpected Kubernetes access",
    )
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount, filesystem = line.split(" - ", 1)
        target = mount.split()[4]
        require(
            filesystem.split()[0] not in ("9p", "virtiofs", "nfs", "nfs4", "cifs", "fuse.sshfs")
            and not target.endswith("/docker.sock")
            and not target.startswith(("/var/lib/kubelet", "/run/secrets", "/var/run/secrets", "/host/"))
            and target != "/host",
            "Unexpected guest mount",
        )
    require(
        Path("/var/run/docker.sock").is_socket()
        and command("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        == "unix:///var/run/docker.sock",
        "Unexpected Docker endpoint",
    )
    info = command("docker", "info", "--format", "{{.Name}} {{.OSType}} {{.Architecture}}")
    require(
        info in (socket.gethostname() + " linux x86_64", socket.gethostname() + " linux amd64"),
        "Expected guest-local amd64 Linux Docker",
    )
    for resource, flags in (("container", "-aq"), ("image", "-aq"), ("volume", "-q")):
        require(not command("docker", resource, "ls", flags), "Prior Docker data")

    proxy = urlsplit(env["https_proxy"])
    require(
        env["https_proxy"] == env["http_proxy"]
        and proxy.scheme == "http"
        and not proxy.username
        and not proxy.password
        and proxy.port == 3128,
        "Missing guest egress proxy",
    )
    # Only the configured guest proxy sees this TEST-NET request. No direct
    # destination connection, DNS lookup, tunnel or external payload.
    connection = http.client.HTTPConnection(str(ipaddress.IPv4Address(proxy.hostname)), proxy.port, timeout=5)
    try:
        connection.request("CONNECT", "192.0.2.1:443")
        require(connection.getresponse().status == 403, "Missing proxy denial")
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        verify()
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, http.client.HTTPException):
        raise SystemExit("Guest preflight evidence unavailable") from None
    print("Guest identity, workspace, bootstrap cleanup, mounts, Docker and proxy denial verified.")
