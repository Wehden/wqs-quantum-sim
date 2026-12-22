#!/usr/bin/env bash
set -euo pipefail
if (( $# == 0 )); then
  # CI has no access to the private approved image. Only its disposable
  # fixture gets a locally computed pin.
  work=$(mktemp -d)
  image="wqs-deployer-check:${GITHUB_SHA:-local}-$$"
  cleanup() {
    rm -rf "$work"
    if [[ ${GITHUB_ACTIONS:-} == true ]]; then
      docker image rm "$image" >/dev/null
    fi
  }
  trap cleanup EXIT
  build=(docker build -f tools/cd/runner.Dockerfile)
  "${build[@]}" --target ci-plugin --output "type=local,dest=$work/plugin" .
  tool="$work/plugin/usr/local/bin/age-plugin-yubikey"
  pin=$(sha256sum "$tool" | cut -d ' ' -f 1)
  build+=(--build-context "plugin-bytes=$work/plugin" --build-arg "PLUGIN_SHA256=$pin")
  "${build[@]}" -t "$image" .
  # A different binary with the same version must fail for the right reason.
  chmod u+w "$tool"
  printf x >>"$tool"
  if "${build[@]}" --progress=plain --output=type=cacheonly . >"$work/rejected.log" 2>&1; then
    echo 'Build accepted a modified backup plugin' >&2
    exit 1
  fi
  grep -Eq '(^| )Backup plugin identity check failed$' "$work/rejected.log" || {
    cat "$work/rejected.log" >&2
    exit 1
  }
elif (( $# == 2 )) && [[ $2 =~ ^[0-9a-f]{64}$ ]]; then
  # Operator-supplied image and independent pin. Never retire an operator image.
  image=$1
  pin=$2
else
  exit 2
fi
# No registration, cluster credential, Docker socket or network in this check.
installed=$(docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --entrypoint sha256sum "$image" /usr/local/bin/age-plugin-yubikey)
[[ ${installed%% *} == "$pin" ]] || { echo 'Installed plugin pin mismatch' >&2; exit 1; }
version=$(docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /home/runner/_diag:uid=1001,gid=1001 \
  --tmpfs /tmp --entrypoint /home/runner/bin/Runner.Listener "$image" --version)
grep -Fx 2.339.1 <<<"$version"
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --entrypoint bash "$image" -euc '
    test "$(id -u)" = 1001
    python3 -c "import sys; assert sys.version_info[:2] == (3, 12)"
    python3 -c "import numpy; assert numpy.__version__ == \"2.5.4\""
    python3 -c "import boto3, bech32, jsonschema, cryptography"
    test "$(age --version)" = v1.2.1
    test "$(LANG=C age-plugin-yubikey --version)" = "age-plugin-yubikey 0.5.1"
    gh --version
    docker --version
    kubectl version --client=true
    bash -n /usr/local/bin/wqs-deployment-runner
  '
docker run --rm -i --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --entrypoint python3 "$image" \
  < tools/ci/check-recipient-encryption.py
