#!/usr/bin/env bash
set -euo pipefail
sha="$(git rev-parse HEAD)"
mkdir -p build/release
for target in api controller; do
  image="wqs-release-ci:${target}-${sha}"
  docker build --target "$target" --label "org.opencontainers.image.revision=$sha" -t "$image" -f deploy/Dockerfile .
  docker run --rm --network none --tmpfs /data:uid=1000,gid=1000,mode=0700 --tmpfs /tmp --mount "type=bind,src=$PWD/tools/cd/image_smoke.py,dst=/check.py,readonly" --entrypoint python "$image" -c 'exec(open("/check.py").read())' "$target"
  docker run --rm --network none --entrypoint uv "$image" --no-cache pip check --python /app/.venv/bin/python
  python3 -m tools.cd.bundle "$target" "$image" "$sha"
  docker image rm "$image"
done
image="wqs-release-ci:worker-${sha}"
docker build --target worker --label "org.opencontainers.image.revision=$sha" -t "$image" -f deploy/Dockerfile .
bash tests/check_worker_image.sh "$image"
python3 -m tools.cd.bundle worker "$image" "$sha"
docker image rm "$image"

target=worker-qsim-cuda
image="wqs-release-ci:${target}-${sha}"
docker build --target "$target" --platform linux/amd64 --provenance=false \
  --label "org.opencontainers.image.revision=$sha" -t "$image" -f deploy/Dockerfile .
docker run --rm --network none --user 1000:1000 "$image" \
  /opt/qsim-venv/bin/python /opt/qsim/qualify.py --check-package
docker run --rm --network none --user 1000:1000 "$image" \
  /opt/qsim-venv/bin/python -c 'import os, pathlib; from qsim import worker; assert os.geteuid() == 1000; policy = worker._runtime_policy(); assert "gpu_routing.py" in policy["source_sha256"] and "qsim_cuda_canary.py" in policy["source_sha256"]; p = pathlib.Path("/opt/josim/share/physics-policy.json"); q = pathlib.Path("/opt/qsim/qsim"); assert all(d.stat().st_uid == 0 and not os.access(d, os.W_OK) for d in (p.parent, q)); assert p.stat().st_uid == 0 and not os.access(p, os.W_OK); files = sorted(q.glob("*.py")); assert files and all(f.stat().st_uid == 0 and not os.access(f, os.W_OK) for f in files)'
docker run --rm --network none --user 1000:1000 --entrypoint uv "$image" \
  --no-cache pip check --python /opt/qsim-venv/bin/python
native_sha=$(docker run --rm --network none --user 1000:1000 "$image" \
  /opt/qsim-venv/bin/python -c 'import hashlib,qsimcirq; from pathlib import Path; print(hashlib.sha256(Path(qsimcirq.qsim_gpu.__file__).read_bytes()).hexdigest())')
python3 -m tools.cd.bundle "$target" "$image" "$sha" "$native_sha"
docker image rm "$image"
