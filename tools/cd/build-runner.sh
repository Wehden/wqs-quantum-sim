#!/usr/bin/env bash
# Operator build only. The binary pin is supplied independently of the source image.
set -euo pipefail
if [[ $# != 3 || ! $1 =~ ^[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}$ ||
      ! $2 =~ ^[0-9a-f]{64}$ || -z $3 ]]; then
  echo 'Usage: build-runner.sh SOURCE_IMAGE@sha256:DIGEST APPROVED_PLUGIN_SHA256 OUTPUT_TAG' >&2
  exit 2
fi
# Isolate the private source reference from the final build and its provenance.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
docker build --platform linux/amd64 --build-context "approved=docker-image://$1" \
  --output "type=local,dest=$work/plugin" - <<'DOCKERFILE'
FROM scratch
COPY --from=approved /usr/local/bin/age-plugin-yubikey /usr/local/bin/age-plugin-yubikey
DOCKERFILE
docker build --platform linux/amd64 -f tools/cd/runner.Dockerfile \
  --build-context "plugin-bytes=$work/plugin" --build-arg "PLUGIN_SHA256=$2" \
  --iidfile "$work/image" -t "$3" .
bash tools/ci/check-deployment-runner.sh "$(cat "$work/image")" "$2"
