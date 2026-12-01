# Supply a digest-pinned worker-qsim-cuda image built from the reviewed worker tree.
ARG WORKER_IMAGE
FROM ${WORKER_IMAGE}
WORKDIR /opt/qsim
ENV PATH="/opt/qsim-venv/bin:$PATH" PYTHONPATH=/opt/qsim
COPY qsim/models.py /opt/qsim/qsim/models.py
COPY tests/fixtures/physics/gpu-qsim/probe.py tests/fixtures/physics/gpu-qsim/cases.json /opt/qsim/sampling/
RUN printf '%s\n' \
      'cupti-python==12.8.0 --hash=sha256:92a6fae3fb785269e460a2dcc4c7db7c4588aa1b869e2f245b959b6ed1642e15' \
      'cuda-bindings==12.8.0 --hash=sha256:e0e6a889c87238e6cd55e9b25ce4fd1d90fe2d4169982860fed5f0bc3230795e' \
      'nvidia-cuda-cupti-cu12==12.9.79 --hash=sha256:096bcf334f13e1984ba36685ad4c1d6347db214de03dbb6eebb237b41d9d934f' \
      > /tmp/sampling-trace.lock \
    && uv pip install --python /opt/qsim-venv/bin/python --index-url https://pypi.org/simple \
         --no-deps --only-binary=:all: --require-hashes -r /tmp/sampling-trace.lock \
    && mv /tmp/sampling-trace.lock /opt/qsim/sampling/trace.lock
