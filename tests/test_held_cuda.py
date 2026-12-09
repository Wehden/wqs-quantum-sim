import base64
import hashlib
import io
import json
from pathlib import Path

import numpy as np
import pytest

from qsim import held_cuda

IMAGE = 'registry.example.invalid/worker@sha256:' + 'a' * 64
NATIVE = 'b' * 64


def worker_output(*, change=None, all_zero=False):
    bits = held_cuda.fixture('26q')['bitstrings']
    reference = json.loads(Path(held_cuda.__file__).with_name('cuda_release_reference.json').read_text())
    p = np.asarray(reference['probabilities_scale_2_26']) / 2**26
    artifact = io.BytesIO()
    np.savez_compressed(artifact, bitstrings=bits, probabilities=np.zeros_like(p) if all_zero else p)
    raw = artifact.getvalue()
    value = {
        'arm': 'cuda', 'case': '26q', 'fixture_sha256': held_cuda.fixed_request_sha(),
        'native_module': 'qsimcirq.qsim_cuda', 'native_sha256': NATIVE,
        'peak_vram_mib': 627, 'fresh_s': 7.65,
        'artifact': base64.b64encode(raw).decode(), 'artifact_sha256': hashlib.sha256(raw).hexdigest(),
    }
    return 'WQS_CUDA_RELEASE ' + json.dumps({**value, **(change or {})})


def test_worker_receipt_requires_correct_cuda_and_probabilities():
    result = held_cuda.verify_result(worker_output(), NATIVE)
    assert result['mathematics_verified'] and 'artifact' not in result
    for peak in (0, 10000):
        assert held_cuda.verify_result(
            worker_output(change={'peak_vram_mib': peak}), NATIVE
        )['mathematics_verified']
    with pytest.raises(AssertionError):
        held_cuda.verify_result(worker_output(all_zero=True), NATIVE)
    for change in ({'arm': 'cpu'}, {'native_sha256': 'c' * 64}, {'fixture_sha256': 'd' * 64},
                   {'artifact_sha256': 'e' * 64}):
        with pytest.raises(ValueError):
            held_cuda.verify_result(worker_output(change=change), NATIVE)


def test_both_cuda_paths_submit_unordered_compatible_accelerators():
    from copy import deepcopy
    from types import SimpleNamespace

    import sky

    from tools.canary.qsim_api_timings import StageSky

    config = held_cuda.task_config(IMAGE, 'k8s/context')
    resources = config['resources']
    assert {key: value for key, value in resources.items() if key != 'any_of'} == {
        'infra': 'k8s/context', 'cpus': 2, 'memory': 16, 'use_spot': False,
        'image_id': 'docker:' + IMAGE,
    }
    expected = {('V100', 1), ('RTX3060', 1), ('RTX5060TI', 1), ('RTX5080', 1)}
    task = sky.Task.from_yaml_config(deepcopy(config))
    assert isinstance(task.resources, set)
    assert {next(iter(resource.accelerators.items())) for resource in task.resources} == expected
    spec = config['config']['kubernetes']['pod_config']['spec']
    assert spec['automountServiceAccountToken'] is False
    assert spec['containers'][0]['resources']['requests'] == {'ephemeral-storage': '30G'}
    assert 'nodeSelector' not in spec and '--held-release' in config['run']
    assert 'timeout' not in config['run']
    assert 'provision_timeout' not in config['config']['kubernetes']

    passthrough = SimpleNamespace(Task=SimpleNamespace(from_yaml_config=lambda payload: payload))
    staging = StageSky(passthrough, 'cuda').from_yaml_config(
        {'resources': {'infra': 'k8s/context', 'cpus': 2, 'memory': 4, 'image_id': 'docker:' + IMAGE}}
    )
    assert staging['resources'] == resources
    assert 'timeout' not in staging['run']
    assert 'provision_timeout' not in staging['config']['kubernetes']
    assert staging['config']['kubernetes']['pod_config']['spec']['containers'][0]['resources'] == (
        spec['containers'][0]['resources']
    )
    with pytest.raises(ValueError):
        held_cuda.task_config(IMAGE, 'runpod')


@pytest.mark.parametrize('ending', ['SUCCEEDED', 'FAILED_SETUP', 'CANCELLED'])
def test_native_result_waits_for_terminal_sky_status(monkeypatch, ending):
    from types import SimpleNamespace

    states = iter(['INIT', 'PENDING', 'SETTING_UP', 'RUNNING', ending])
    pauses = []
    monkeypatch.setattr(held_cuda, 'wait_request', lambda *_: 'SUCCEEDED')
    monkeypatch.setattr(held_cuda.time, 'sleep', pauses.append)
    sky = SimpleNamespace(queue=lambda *_, **__: 'read',
                          get=lambda _: [{'job_id': 7, 'status': next(states)}])

    assert held_cuda.native_result(sky, 'worker', 7)['status'] == ending
    assert len(pauses) == 4


def test_held_verifier_checks_smoke_identity_before_any_sky_operation(monkeypatch, tmp_path):
    from qsim import release_control, settings, store

    monkeypatch.setattr(settings, 'DATA', tmp_path)
    store.init()
    sha = 'c' * 40
    release_control.control('hold', sha)
    release_control.control('smoke', sha, 'release-verifier')
    with pytest.raises(ValueError, match='smoke admission'):
        held_cuda.execute(None, sha, 'another-user', IMAGE, NATIVE, 'd' * 64)
