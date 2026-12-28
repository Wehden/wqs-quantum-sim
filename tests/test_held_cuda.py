import base64
import hashlib
import io
import json
from pathlib import Path

import numpy as np
import pytest

from qsim import gpu_routing, held_cuda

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
    assert held_cuda.PROFILE['accelerators'] == list(gpu_routing.INTERNAL_26Q_ACCELERATORS)
    assert 'V100' not in held_cuda.PROFILE['accelerators']
    expected = {('RTX3060', 1), ('RTX5060TI', 1), ('RTX5080', 1)}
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


@pytest.mark.parametrize('lost_ack', [False, True])
def test_held_managed_job_reconciles_result_and_retirement(monkeypatch, tmp_path, lost_ack):
    from types import SimpleNamespace

    from qsim import controller, managed_evidence, observability, release_control, settings, store
    from test_observability import managed_pod
    from tools.cd import release

    monkeypatch.setattr(settings, 'DATA', tmp_path)
    store.init()
    sha, owner, catalog = 'c' * 40, 'release-verifier', 'd' * 64
    release_control.control('hold', sha)
    release_control.control('smoke', sha, owner)
    scope = 'e' * 64
    name = controller.managed_job_name(scope, sha, owner)
    cluster = managed_evidence.cluster_name(name, 7)
    listing = []
    launches = []
    monkeypatch.setattr(observability, 'managed_pods', lambda _: listing)
    monkeypatch.setattr(held_cuda.time, 'sleep', lambda _: observability.collect_managed())

    def launch(actual_name, task):
        launches.append(actual_name)
        config = json.loads(task)
        assert config['resources']['labels']['wqs-managed-job'] == name
        assert config['resources']['image_id'] == 'docker:' + IMAGE
        assert 'job' not in config
        if lost_ack:
            raise OSError('interrupted after submission')
        return 7

    states = iter([('other', 'RUNNING'), ('default', 'RUNNING'), ('default', 'SUCCEEDED')])

    def queue():
        workspace, status = next(states)
        if status == 'RUNNING':
            listing[:] = [managed_pod(name, cluster, IMAGE, gpu=True)]
            observability.collect_managed()
        if status == 'SUCCEEDED':
            listing.clear()
        return [dict(job_name=name, job_id=7, workspace=workspace, task_id=0, status=status)]

    def logs(job_id):
        assert job_id == 7
        with store.connect() as db:
            assert db.execute('SELECT retired_at FROM managed_allocations').fetchone()[0] is not None
        return worker_output()

    cli = SimpleNamespace(scope=scope, owner='controller', workspace='default', submit=launch, queue=queue, logs=logs)
    if lost_ack:
        with pytest.raises(OSError):
            held_cuda.execute(cli, sha, owner, IMAGE, NATIVE, catalog)
    receipt = held_cuda.execute(cli, sha, owner, IMAGE, NATIVE, catalog)
    assert receipt['managed_id'] == 7 and receipt['retired']
    assert receipt['allocation']['runtime_digest'] == 'sha256:' + 'a' * 64
    release.verify_cuda_acceptance(receipt, sha, owner, IMAGE, NATIVE)
    assert held_cuda.execute(cli, sha, owner, IMAGE, NATIVE, catalog) == receipt
    assert launches == [name]
    assert release_control.control('status', sha)['release'] == sha


def test_held_verifier_checks_smoke_identity_before_any_sky_operation(monkeypatch, tmp_path):
    from qsim import release_control, settings, store

    monkeypatch.setattr(settings, 'DATA', tmp_path)
    store.init()
    sha = 'c' * 40
    release_control.control('hold', sha)
    release_control.control('smoke', sha, 'release-verifier')
    with pytest.raises(ValueError, match='smoke admission'):
        held_cuda.execute(None, sha, 'another-user', IMAGE, NATIVE, 'd' * 64)
