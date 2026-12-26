FROM docker:cli@sha256:6fae2214c3121a28d5aa639d09032f61310b7c9c75ffbad1025f261a1b621800 AS docker
FROM registry.k8s.io/kubectl@sha256:6e4fce3c83651edb91b74bc67701c5cd263dd8aa3cd4254b1798d6425a5ab789 AS kubectl
FROM ghcr.io/astral-sh/uv:0.11.6 AS uv

# Only credential-free CI requests this fixture. A source rebuild is not
# evidence of production binary identity, even with a locked dependency tree.
FROM rust:1.90-bookworm@sha256:3914072ca0c3b8aad871db9169a651ccfce30cf58303e5d6f2db16d1d8a7e58f AS age-plugin
RUN apt-get update && apt-get install -y --no-install-recommends libpcsclite-dev pkg-config && rm -rf /var/lib/apt/lists/*
# Capture the image toolchain before the upstream checkout selects Rust 1.67
# and tries to download a second compiler in the isolated CI guest.
RUN toolchain="$(rustup show active-toolchain)" && export RUSTUP_TOOLCHAIN="${toolchain%% *}" \
    && git clone https://github.com/str4d/age-plugin-yubikey.git /src && cd /src \
    && git checkout --detach 9329e31dd3d0819d5d7b739aef59e455e10fcfa1 \
    && rustc --version | grep -E '^rustc 1\.90\.' \
    && cargo build --release --locked
FROM scratch AS ci-plugin
COPY --from=age-plugin /src/target/release/age-plugin-yubikey /usr/local/bin/age-plugin-yubikey

# BuildKit replaces this empty stage with a named context. A bare build has
# no binary to copy and cannot accidentally fall back to the CI fixture.
FROM scratch AS plugin-bytes
FROM ghcr.io/actions/actions-runner:2.339.1@sha256:c42d2486c3e48af611257202bf1616cceaa916d5b56d5a1c84a5a138d206e84f
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3.12 python3.12-venv gh ca-certificates curl libpcsclite1 && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
RUN uv venv --python /usr/bin/python3.12 /opt/wqs-hooks && uv pip install --python /opt/wqs-hooks/bin/python numpy==2.5.4 jsonschema==4.26.0 cryptography==50.0.2 boto3==1.43.114 bech32==1.2.0
COPY tools/ci/install-age.sh /tmp/install-age.sh
RUN WQS_AGE_CACHE=/opt/wqs-age bash /tmp/install-age.sh && rm /tmp/install-age.sh
ENV PATH="/opt/wqs-hooks/bin:/opt/wqs-age/age:${PATH}"
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY --from=plugin-bytes --chmod=755 /usr/local/bin/age-plugin-yubikey /usr/local/bin/age-plugin-yubikey
ARG PLUGIN_SHA256
RUN set -eu; tool=/usr/local/bin/age-plugin-yubikey; \
    test ! -L "$tool" && test -f "$tool" && \
    test "$(sha256sum "$tool" | cut -d ' ' -f 1)" = "${PLUGIN_SHA256:?missing plugin pin}" || \
    { echo 'Backup plugin identity check failed' >&2; exit 1; }
COPY --chmod=755 tools/cd/runner-entrypoint.sh /usr/local/bin/wqs-deployment-runner
USER 1001:1001
ENTRYPOINT ["/usr/local/bin/wqs-deployment-runner"]
