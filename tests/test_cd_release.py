import copy
import hashlib
import io
import tarfile
import json
from pathlib import Path
import pytest
from tools.cd import release

SHA = 'a' * 40
WORKER_IMAGE = 'registry.example.invalid/worker@sha256:' + 'b' * 64
CUDA_IMAGE = 'registry.example.invalid/worker-qsim-cuda@sha256:' + 'b' * 64
NATIVE_SHA = 'd' * 64


def sample_gpu_telemetry(native_sha=NATIVE_SHA, *, tier_id='qsim-gpu-26q-v1'):
    return {
        'tier_id': tier_id,
        'native_module': 'qsimcirq.qsim_cuda',
        'native_sha256': native_sha,
        'accelerator_model': 'NVIDIA GeForce RTX 5080',
        'compute_capability': 12.0,
        'vram_total_mib': 16303.0,
        'vram_free_before_mib': 15200.0,
        'vram_free_after_mib': 15100.0,
        'rss_peak_kib': 512000,
        'compile_seconds': 0.25,
        'execution_seconds': 0.85,
        'elapsed_seconds': 1.15,
    }


def event(**changes):
    job = {'head_repository': {'full_name': release.REPOSITORY}, 'event': 'push', 'head_branch': 'main',
           'name': 'Merge pull request: tested change', 'path': '.github/workflows/ci.yml', 'conclusion': 'success', 'head_sha': SHA}
    job.update(changes)
    return {'repository': {'full_name': release.REPOSITORY}, 'workflow_run': job}


def config(tmp_path):
    (tmp_path / 'smoke-token').write_text('synthetic-token')
    return {'bootstrap_verified': True, 'namespace': 'test', 'registry': 'registry.example.invalid/wqs',
            'state_dir': str(tmp_path/'state'), 'smoke_owner': 'verifier',
            'roles': {role: {'deployment': role, 'container': role} for role in release.ROLES},
            'backup_command': ['backup'], 'verify_command': ['verify'],
            'acceptance': {'api_url': 'https://api.example.invalid',
                           'admin_health_url': 'http://admin.example.invalid/healthz',
                           'token_file': str(tmp_path / 'smoke-token')},
            'required_secrets': [{'name': 'example-credentials', 'keys': ['token']}]}


def cpu_evidence():
    image = WORKER_IMAGE
    result = {'schema': 2, 'matrix': 'cpu-physics-v1', 'gpu_cells': [], 'sha': SHA, 'worker_image': image,
              'roles_healthy': sorted(release.ROLES), 'controller_progress': True,
              'cases': {name: True for name in release.SMOKE_CASES}, 'jobs': {}}
    from qsim.release_probe import release_cases
    for i, (name, body) in enumerate(release_cases(include_gpu=False).items(), 1):
        body = body or {'engine': 'lindblad', 'operation': 'spectrum'}
        physics = name not in release.CIRCUIT_CASES
        result['jobs'][name] = {'id': f'{i:032x}', 'owner': 'verifier', 'source_sha': SHA,
            'engine': body['engine'], 'operation': body['operation'], 'request_sha256': 'c' * 64,
            'result_sha256': 'd' * 64, 'worker_image': image, 'profile_id': 'physics-cpu-v1' if physics else 'circuit',
            'context_sha256': 'e' * 64 if physics else None, 'cleaned': True, 'mathematics_verified': True,
            'cluster': 'qs-' + '0' * 20, 'native_job_id': i, 'native_status': 'SUCCEEDED',
            'allocation': {'worker_image': image, 'cpus': 2., 'memory_gib': 4., 'backend': 'cpu'}}
    return result


def evidence(scope='f' * 64, managed_cpu=False, *, include_28q=True, include_30q=False, cloud_30q=False):
    from qsim.controller import managed_job_name
    from qsim.release_probe import release_cases

    expected_gpu = set(release.GPU_CASES)
    if include_28q:
        expected_gpu |= release.GPU_28Q_CASES
    if include_30q:
        expected_gpu |= release.GPU_30Q_CASES
    result = {
        'schema': 4,
        'matrix': 'cpu-physics-gpu-v1',
        'gpu_cells': sorted(expected_gpu),
        'sha': SHA,
        'worker_image': WORKER_IMAGE,
        'cuda_worker_image': CUDA_IMAGE,
        'cuda_native_sha': NATIVE_SHA,
        'roles_healthy': sorted(release.ROLES),
        'controller_progress': True,
        'public_redaction_verified': True,
        'cases': {name: True for name in (release.SMOKE_CASES | expected_gpu)},
        'jobs': {},
    }
    if include_30q:
        result['capabilities_max_qubits'] = 30
        result['disabled_30q_verified'] = False
        result['gpu_30q_infra_kind'] = 'cloud' if cloud_30q else 'k8s'
    elif include_28q:
        result['capabilities_max_qubits'] = 28
        result['disabled_30q_verified'] = True
    for i, (name, body) in enumerate(
        release_cases(include_gpu=True, include_28q=include_28q, include_30q=include_30q).items(), 1
    ):
        body = body or {'engine': 'lindblad', 'operation': 'spectrum'}
        gpu_case = name in expected_gpu
        physics = name in release.PHYSICS_CASES
        identifier = f'{i:032x}'
        if gpu_case:
            engine, operation, tier_id, allow_cloud = release._GPU_CASE_META[name]
            is_cloud_case = bool(cloud_30q and allow_cloud)
            if is_cloud_case:
                alloc = {
                    'allocation_kind': 'cloud_managed',
                    'provider': 'runpod',
                    'cluster': f'wqs-runpod-{i}',
                    'worker_image': CUDA_IMAGE,
                    'gpus': 1,
                    'observed_at': 6,
                    'retired_at': 6,
                    'backend': 'cuda',
                }
            else:
                alloc = {
                    'worker_image': CUDA_IMAGE,
                    'runtime_digest': CUDA_IMAGE.rsplit('@', 1)[1],
                    'pod_uid': f'gpu-pod-{i}', 'hostname': 'worker-gpu',
                    'cluster': f'test-owned-cluster-{i}', 'observed_at': 4,
                    'cpus': 2., 'memory_bytes': 16_000_000_000,
                    'storage_bytes': 30_000_000_000, 'gpus': 1, 'backend': 'cuda',
                }
            result['jobs'][name] = {
                'id': identifier, 'owner': 'verifier', 'source_sha': SHA,
                'engine': engine, 'operation': operation,
                'request_sha256': 'c' * 64, 'result_sha256': 'd' * 64,
                'worker_image': CUDA_IMAGE, 'profile_id': tier_id,
                'infra_kind': 'cloud' if is_cloud_case else 'k8s',
                'context_sha256': 'e' * 64, 'cleaned': True, 'mathematics_verified': True,
                'execution_mode': 'managed', 'managed_id': i, 'managed_scope': scope,
                'managed_name': managed_job_name(scope, identifier, 'verifier'),
                'native_status': 'SUCCEEDED', 'intent_at': 3, 'terminal_at': 5, 'retired_at': 6,
                'allocation': alloc,
                'gpu_telemetry': sample_gpu_telemetry(tier_id=tier_id),
            }
        elif managed_cpu:
            result['jobs'][name] = {
                'id': identifier, 'owner': 'verifier', 'source_sha': SHA,
                'engine': body['engine'], 'operation': body['operation'],
                'request_sha256': 'c' * 64, 'result_sha256': 'd' * 64,
                'worker_image': WORKER_IMAGE, 'profile_id': 'physics-cpu-v1' if physics else 'circuit',
                'context_sha256': 'e' * 64 if physics else None, 'cleaned': True, 'mathematics_verified': True,
                'execution_mode': 'managed', 'managed_id': i, 'managed_scope': scope,
                'managed_name': managed_job_name(scope, identifier, 'verifier'),
                'native_status': 'SUCCEEDED', 'terminal_at': 5, 'retired_at': 6,
                'allocation': {
                    'worker_image': WORKER_IMAGE,
                    'runtime_digest': WORKER_IMAGE.rsplit('@', 1)[1],
                    'pod_uid': f'test-{i}', 'hostname': 'worker',
                    'cluster': f'test-owned-cluster-{i}', 'observed_at': 4,
                    'cpus': 2., 'memory_bytes': 4_000_000_000,
                    'storage_bytes': 0, 'gpus': 0, 'backend': 'cpu',
                },
            }
        else:
            result['jobs'][name] = {
                'id': identifier, 'owner': 'verifier', 'source_sha': SHA,
                'engine': body['engine'], 'operation': body['operation'],
                'request_sha256': 'c' * 64, 'result_sha256': 'd' * 64,
                'worker_image': WORKER_IMAGE, 'profile_id': 'physics-cpu-v1' if physics else 'circuit',
                'context_sha256': 'e' * 64 if physics else None, 'cleaned': True, 'mathematics_verified': True,
                'cluster': 'qs-' + '0' * 20, 'native_job_id': i, 'native_status': 'SUCCEEDED',
                'allocation': {'worker_image': WORKER_IMAGE, 'cpus': 2., 'memory_gib': 4., 'backend': 'cpu'},
            }
    return result


def bundle(tmp_path, cuda=True):
    for target in release.ALL_TARGETS if cuda else release.TARGETS:
        image = 'wqs-release-ci:' + target + '-' + SHA
        cfg = {'os': 'linux', 'architecture': 'amd64', 'rootfs': {'type': 'layers', 'diff_ids': ['sha256:'+'c'*64]},
               'config': {'Labels': {'org.opencontainers.image.revision': SHA}, 'Cmd': ['test']}}
        payload = json.dumps(cfg).encode()
        with tarfile.open(tmp_path/(target+'.tar'), 'w') as archive:
            for name, data in [('config.json', payload), ('manifest.json', json.dumps([
                    {'Config': 'config.json', 'RepoTags': [image], 'Layers': []}]).encode())]:
                info = tarfile.TarInfo(name); info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        digest = hashlib.sha256((tmp_path/(target+'.tar')).read_bytes()).hexdigest()
        (tmp_path/(target+'.json')).write_text(json.dumps({'schema': 1, 'source_sha': SHA, 'target': target,
            'platform': 'linux/amd64', 'image_id': 'sha256:'+'b'*64, 'archive': target+'.tar',
            'image_ref': image, 'config_digest': 'sha256:'+hashlib.sha256(payload).hexdigest(),
            'archive_sha256': digest, **({'native_sha256': 'd'*64} if target == release.CUDA_TARGET else {})}))
    return tmp_path


def test_main_gate_rejects_untrusted_and_failed_events(monkeypatch):
    monkeypatch.setattr(release, 'current', lambda sha: True)
    assert release.gate(event()) == SHA
    for change in ({'event': 'pull_request'}, {'head_branch': 'feature'}, {'conclusion': 'failure'},
                   {'head_repository': {'full_name': 'fork/repo'}}, {'head_sha': 'main'}, {'name': 'CI', 'path': '.github/workflows/other.yml'},
                   {'name': 'CI', 'path': None}):
        assert release.gate(event(**change)) == ''
    monkeypatch.setattr(release, 'current', lambda sha: False)
    assert release.gate(event()) == ''


@pytest.mark.parametrize('title', ['CI', 'Merge pull request #33\n\nBackup hook', 'ci-local-attempt'])
def test_main_gate_uses_workflow_path_instead_of_display_title(monkeypatch, title):
    monkeypatch.setattr(release, 'current', lambda sha: True)
    assert release.gate(event(name=title)) == SHA
    # Display-title changes never relax event, repository or branch checks.
    assert release.gate(event(name=title, event='workflow_dispatch')) == ''
    assert release.gate(event(name=title, path='.github/workflows/cd.yml')) == ''


def test_bundle_rejects_changed_archive_and_source(tmp_path):
    root = bundle(tmp_path)
    assert set(release.validate_bundle(root, SHA)) == set(release.ALL_TARGETS)
    with pytest.raises(ValueError):
        release.validate_bundle(root, 'b'*40)
    (root/'api.tar').write_bytes(b'tampered')
    with pytest.raises(ValueError, match='checksum'):
        release.validate_bundle(root, SHA)


def test_acceptance_requires_all_engines_and_exact_sha():
    release.verify_acceptance(evidence(), SHA)
    for modify in (lambda x: x['cases'].pop('aer_qasm3_sample'),
                   lambda x: x['cases'].pop('qsim_qasm3_26q_gpu_probability'),
                   lambda x: x.update(sha='b'*40), lambda x: x.update(controller_progress=False),
                   lambda x: x.update(public_redaction_verified=False),
                   lambda x: x['cases'].update(qsim_qasm2_sample=False)):
        value = evidence(); modify(value)
        with pytest.raises(ValueError):
            release.verify_acceptance(value, SHA)


class Fake(release.Deployer):
    def __init__(self, cfg, failure=None):
        super().__init__(cfg)
        self.calls = []
        self.held = False
        self.failure = failure

    def preflight_backup_tools(self):
        self.calls.append('tools')

    def preflight_secrets(self):
        self.calls.append('secrets')

    def control(self, action, sha):
        self.calls.append(action)
        if action == 'hold': self.held = True
        if action == 'open': self.held = False
        return {'protocol': 1, 'release': sha if self.held else '', 'pending': 0}

    def publish(self, root, records, sha):
        self.calls.append('publish')
        return {t: 'registry.example.invalid/'+t+'@sha256:'+'b'*64 for t in records}

    def capture(self):
        return {role: {'image': 'old'} for role in release.ROLES}

    def apply(self, role, images, sha, *, cuda_native_sha=None, enable_28q=True, enable_30q=False):
        self.calls.append(role)
        if role == self.failure: raise RuntimeError('rollout failed')


@pytest.fixture
def services(monkeypatch):
    monkeypatch.setattr(release, 'current', lambda sha: True)
    monkeypatch.setattr(release, 'github', lambda path: event()['workflow_run'])
    monkeypatch.setattr(release, 'run', lambda args, *a, **kw: json.dumps(
        {'evidence_type': 'creation_result', 'created': True, 'backup_id': kw['env']['WQS_BACKUP_SET_ID']} if args == ['backup'] else evidence()))


def test_success_order_and_rerun_does_not_redeploy(tmp_path, services):
    deploy = Fake(config(tmp_path))
    record = deploy.deploy(bundle(tmp_path), SHA, '123')
    assert record['status'] == 'verified'
    assert deploy.calls == ['secrets', 'tools', 'status', 'publish', 'hold', 'status', 'secrets', 'controller', 'observer', 'admin', 'api', 'smoke', 'status', 'open']
    assert not deploy.held
    count = len(deploy.calls)
    assert deploy.deploy(tmp_path, SHA, '123')['status'] == 'verified'
    assert len(deploy.calls) == count


@pytest.mark.parametrize('failure', ['controller', 'observer', 'admin', 'api'])
def test_partial_rollout_keeps_hold_and_blocks_blind_retry(tmp_path, services, failure):
    deploy = Fake(config(tmp_path), failure)
    with pytest.raises(RuntimeError):
        deploy.deploy(bundle(tmp_path), SHA, '123')
    assert deploy.held and 'open' not in deploy.calls
    assert json.loads((tmp_path/'state/deployment.json').read_text())['status'] == 'failed'
    with pytest.raises(ValueError, match='operator recovery'):
        deploy.deploy(tmp_path, SHA, '123')


def test_failed_smoke_keeps_admission_closed(tmp_path, services, monkeypatch):
    monkeypatch.setattr(release, 'verify_acceptance', lambda *args, **kwargs: (_ for _ in ()).throw(ValueError('bad result')))
    deploy = Fake(config(tmp_path))
    with pytest.raises(ValueError):
        deploy.deploy(bundle(tmp_path), SHA, '123')
    assert deploy.held and 'open' not in deploy.calls


def test_bootstrap_and_ci_fail_before_mutation(tmp_path, services, monkeypatch):
    cfg = config(tmp_path); cfg['bootstrap_verified'] = False
    with pytest.raises(ValueError): Fake(cfg)
    monkeypatch.setattr(release, 'github', lambda path: event(conclusion='failure')['workflow_run'])
    deploy = Fake(config(tmp_path))
    with pytest.raises(ValueError, match='exact-main'):
        deploy.deploy(bundle(tmp_path), SHA, '123')
    assert deploy.calls == []


def test_manual_hosted_validation_preserves_default():
    from tools.ci.route import choose
    assert choose({'inputs': {'hosted_tests': 'true'}}, 'workflow_dispatch', 'test/repo', 'refs/heads/main', '')[0] == 'hosted'
    assert choose({}, 'workflow_dispatch', 'test/repo', 'refs/heads/main', 'true',
                  json.dumps(dict(schema=1, observed_at=1000, capacity=2, online=2, busy=0, idle=2)), now=1000)[0] == 'local'


def test_version_requires_verified_record_and_never_retags(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    Path(cfg['state_dir']).mkdir()
    receipt = {'sha': SHA, 'status': 'verified', 'acceptance': evidence(), 'ci_run': '123'}
    (Path(cfg['state_dir'])/(SHA+'.json')).write_text(json.dumps(receipt))
    calls = []
    def command(args, *a, **kw):
        calls.append(args)
        if 'matching-refs' in args[-1]:
            return json.dumps([{'ref': 'refs/tags/v0.1.0', 'object': {'type': 'commit', 'sha': 'b'*40}}])
        return '[]'
    monkeypatch.setattr(release, 'run', command)
    with pytest.raises(ValueError, match='elsewhere'):
        release.publish_version(cfg, SHA, 'v0.1.0')
    assert not any('POST' in c for c in calls)
    with pytest.raises(ValueError):
        release.publish_version(cfg, SHA, '../bad')


def test_image_identity_mismatch_never_pushes(tmp_path, monkeypatch):
    records = release.validate_bundle(bundle(tmp_path), SHA)
    calls = []
    def command(args, *a, **kw):
        calls.append(args)
        if args[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([{'Id': 'wrong', 'Os': 'windows', 'Architecture': 'amd64'}])
        return ''
    monkeypatch.setattr(release, 'run', command)
    with pytest.raises(ValueError, match='content'):
        release.Deployer(config(tmp_path)).publish(tmp_path, records, SHA)
    assert not any('push' in c for c in calls)


def test_controller_patch_updates_worker_without_replacing_other_config(tmp_path, monkeypatch):
    deploy = release.Deployer(config(tmp_path))
    calls = []
    monkeypatch.setattr(deploy, 'kube', lambda *a, **kw: calls.append(a))
    deploy.apply(
        'controller',
        {'controller': 'controller-digest', 'worker': 'worker-digest', release.CUDA_TARGET: CUDA_IMAGE},
        SHA,
        cuda_native_sha=NATIVE_SHA,
    )
    patch = json.loads(calls[0][-1])
    container = patch['spec']['template']['spec']['containers'][0]
    assert container == {'name': 'controller', 'image': 'controller-digest',
                         'env': [{'name': 'QSIM_WORKER_IMAGE', 'value': 'worker-digest', 'valueFrom': None},
                                 {'name': 'QSIM_CUDA_WORKER_IMAGE', 'value': CUDA_IMAGE, 'valueFrom': None},
                                 {'name': 'QSIM_CUDA_NATIVE_SHA256', 'value': NATIVE_SHA, 'valueFrom': None}]}
    assert 'replicas' not in patch['spec']
    assert calls[1][:2] == ('rollout', 'status')
    with pytest.raises(ValueError, match='CUDA native'):
        deploy.apply('controller', {'controller': 'c', 'worker': 'w', release.CUDA_TARGET: CUDA_IMAGE}, SHA)


def test_loaded_content_uses_portable_config_and_layer_identity(tmp_path):
    root = bundle(tmp_path)
    record = release.validate_bundle(root, SHA)['api']
    _, expected = release.archive_config(root/'api.tar', record['image_ref'])
    actual = {'Id': 'different-backend-id', 'Os': 'linux', 'Architecture': 'amd64',
              'RootFS': {'Type': 'layers', 'Layers': expected['rootfs']['diff_ids']},
              'Config': {**expected['config'], 'LegacyEmpty': ''}}
    release.verify_loaded_content(actual, expected, SHA)
    actual['RootFS']['Layers'] = ['sha256:'+'d'*64]
    with pytest.raises(ValueError, match='content'):
        release.verify_loaded_content(actual, expected, SHA)


@pytest.mark.parametrize('strategy', [{}, {'type': 'RollingUpdate'}, {'type': 'Recreate'}])
def test_controller_strategy_is_checked_in_preflight(tmp_path, monkeypatch, strategy):
    deploy = release.Deployer(config(tmp_path))
    def kube(*args, **kwargs):
        role = args[2]
        return json.dumps({'spec': {'replicas': 1, 'strategy': strategy,
            'template': {'spec': {'containers': [{'name': role, 'image': 'old', 'env': []}]}}}})
    monkeypatch.setattr(deploy, 'kube', kube)
    if strategy.get('type') == 'Recreate':
        assert set(deploy.capture()) == set(release.ROLES)
    else:
        with pytest.raises(ValueError, match='Recreate'):
            deploy.capture()


def test_record_creates_fixed_tag_and_safe_notes_with_installed_gh_flags(tmp_path, monkeypatch):
    cfg = config(tmp_path); Path(cfg['state_dir']).mkdir()
    for schema_label, acc, expected_note in (
        ('schema1', {'sha': SHA, 'roles_healthy': sorted(release.ROLES), 'controller_progress': True,
                     'cases': {name: True for name in release.CIRCUIT_CASES}},
         'Historical circuit-only acceptance'),
        ('schema2', cpu_evidence(), 'Circuit and CPU physics matrices passed live acceptance.'),
        ('schema4-inc1', evidence(include_28q=False), 'Circuit, CPU physics, and GPU routing matrices passed live acceptance.'),
        ('schema4-inc2', evidence(), 'Circuit, CPU physics, and GPU routing matrices passed live acceptance.'),
        ('schema4-30q', evidence(include_30q=True, cloud_30q=True), 'Circuit, CPU physics, and GPU routing matrices passed live acceptance.'),
    ):
        receipt = {'sha': SHA, 'status': 'verified', 'acceptance': acc, 'ci_run': '123',
                   'images': {'api': 'private-inventory-must-not-leak'}}
        (Path(cfg['state_dir'])/(SHA+'.json')).write_text(json.dumps(receipt))
        calls = []
        def command(args, *a, **kw):
            calls.append(args)
            return '[]' if 'matching-refs' in args[-1] else ''
        monkeypatch.setattr(release, 'run', command)
        release.publish_version(cfg, SHA, 'v0.1.0')
        assert any('sha='+SHA in args and 'ref=refs/tags/v0.1.0' in args for args in calls), schema_label
        assert not any('--slurp' in args for args in calls)
        assert 'private-inventory' not in str(calls)
        release_call = next(args for args in calls if 'repos/' + release.REPOSITORY + '/releases' in args and '--method' in args)
        body_arg = next(arg for arg in release_call if arg.startswith('body='))
        assert expected_note in body_arg, schema_label
        if schema_label.startswith('schema4'):
            assert 'Historical circuit-only' not in body_arg


@pytest.mark.parametrize('failure', [None, 'load', 'content', 'tag', 'push', 'digest'])
def test_publication_cleans_only_attempted_release_tags(tmp_path, monkeypatch, failure):
    records = release.validate_bundle(bundle(tmp_path), SHA)
    source = records['api']['image_ref']
    destination = config(tmp_path)['registry'] + '/api:' + SHA
    _, expected = release.archive_config(tmp_path/'api.tar', source)
    actual = {'Os': expected['os'], 'Architecture': expected['architecture'],
              'RootFS': {'Type': 'layers', 'Layers': expected['rootfs']['diff_ids']},
              'Config': expected['config']}
    calls = []
    def command(args, *a, **kw):
        calls.append(args)
        stage = args[1]
        if stage in ('load', 'tag', 'push') and failure == stage:
            raise RuntimeError('original ' + stage + ' failure')
        if args[:3] == ['docker', 'image', 'inspect']:
            if args[-1] == source:
                return json.dumps([{**actual, 'Os': 'windows'} if failure == 'content' else actual])
            return json.dumps([{'RepoDigests': [] if failure == 'digest' else [
                config(tmp_path)['registry']+'/api@sha256:'+'b'*64]}])
        return ''
    monkeypatch.setattr(release, 'run', command)
    deploy = release.Deployer(config(tmp_path))
    if failure:
        with pytest.raises((RuntimeError, ValueError)):
            deploy.publish(tmp_path, {'api': records['api']}, SHA)
    else:
        assert deploy.publish(tmp_path, {'api': records['api']}, SHA)['api'].endswith('@sha256:'+'b'*64)
    removed = [args[-1] for args in calls if args[:3] == ['docker', 'image', 'rm']]
    assert removed == ([source] if failure in ('load', 'content') else [destination, source])
    assert not any('prune' in args or '--force' in args for args in calls)
    if failure is None:
        assert calls.index(['docker', 'image', 'inspect', destination]) < calls.index(['docker', 'image', 'rm', destination])


@pytest.mark.parametrize('publish_fails', [True, False])
def test_cleanup_attempts_both_tags_and_preserves_original_error(tmp_path, monkeypatch, capsys, publish_fails):
    import subprocess
    records = release.validate_bundle(bundle(tmp_path), SHA)
    source = records['api']['image_ref']
    destination = config(tmp_path)['registry'] + '/api:' + SHA
    _, expected = release.archive_config(tmp_path/'api.tar', source)
    removed = []
    def command(args, *a, **kw):
        if args[:3] == ['docker', 'image', 'rm']:
            removed.append(args[-1])
            if args[-1] == destination:
                raise subprocess.CalledProcessError(1, args)
        if args[:2] == ['docker', 'push'] and publish_fails:
            raise ValueError('original push error')
        if args[:3] == ['docker', 'image', 'inspect']:
            if args[-1] == source:
                return json.dumps([{'Os': 'linux', 'Architecture': 'amd64', 'Config': expected['config'],
                    'RootFS': {'Type': 'layers', 'Layers': expected['rootfs']['diff_ids']}}])
            return json.dumps([{'RepoDigests': [config(tmp_path)['registry']+'/api@sha256:'+'b'*64]}])
        return ''
    monkeypatch.setattr(release, 'run', command)
    with pytest.raises(ValueError if publish_fails else RuntimeError,
                       match='original push error' if publish_fails else 'cleanup incomplete'):
        release.Deployer(config(tmp_path)).publish(tmp_path, {'api': records['api']}, SHA)
    assert removed == [destination, source]
    assert 'cleanup failed' in capsys.readouterr().err


@pytest.mark.parametrize('references', [None, [], [{}], [{'name': '-bad', 'keys': ['token']}],
    [{'name': 'good', 'keys': []}], [{'name': 'good', 'keys': ['token', 'token']}],
    [{'name': 'good', 'keys': ['bad/key']}], [{'name': 'good', 'keys': [None]}],
    [{'name': 'a..b', 'keys': ['token']}], [{'name': 'a'*64, 'keys': ['token']}],
    [{'name': 'good', 'keys': ['token'], 'namespace': 'other'}],
    [{'name': 'good', 'keys': ['token']}] * 2,
    [{'name': f'secret-{i}', 'keys': ['token']} for i in range(17)]])
def test_secret_inventory_is_required_bounded_and_validated(tmp_path, references):
    cfg = config(tmp_path); cfg['required_secrets'] = references
    with pytest.raises(ValueError): release.Deployer(cfg)


def test_secret_check_only_gets_named_resource_and_nonempty_key_names(tmp_path, monkeypatch):
    calls = []
    def command(args, timeout=120, **kwargs):
        calls.append((args, timeout))
        return 'token\nextra-key'
    monkeypatch.setattr(release, 'run', command)
    release.Deployer(config(tmp_path)).preflight_secrets()
    args, timeout = calls[0]
    assert args[:6] == ['kubectl', '-n', 'test', 'get', 'secret', 'example-credentials']
    assert '--request-timeout=8s' in args and timeout == 10
    assert '{{if $value}}{{$key}}' in args[-1] and '{{$value}}' not in args[-1]
    assert len(calls) == 1


@pytest.mark.parametrize('keys', ['', 'unrelated\n'])
def test_secret_check_rejects_missing_or_empty_keys(tmp_path, monkeypatch, keys):
    deploy = release.Deployer(config(tmp_path))
    monkeypatch.setattr(deploy, 'kube', lambda *a, **kw: keys)
    with pytest.raises(ValueError, match='missing or empty'): deploy.preflight_secrets()


@pytest.mark.parametrize('kind', ['denied', 'timeout', 'missing-binary'])
def test_secret_read_errors_are_bounded_and_sanitized(tmp_path, monkeypatch, capsys, kind):
    import subprocess
    deploy = release.Deployer(config(tmp_path)); calls = []
    canary = 'synthetic-credential-DO-NOT-LOG'
    def kube(*args, **kwargs):
        calls.append(args)
        if kind == 'denied': raise subprocess.CalledProcessError(1, args, output=canary, stderr=canary)
        if kind == 'timeout': raise subprocess.TimeoutExpired(args, 10, output=canary, stderr=canary)
        raise FileNotFoundError(canary)
    monkeypatch.setattr(deploy, 'kube', kube)
    monkeypatch.setattr(release.time, 'sleep', lambda _: None)
    with pytest.raises(RuntimeError) as error: deploy.preflight_secrets()
    import traceback
    assert canary not in ''.join(traceback.format_exception(error.type, error.value, error.tb))
    assert capsys.readouterr() == ('', '')
    assert len(calls) == 2


def test_secret_check_recovers_from_one_transient_failure(tmp_path, monkeypatch):
    import subprocess
    deploy = release.Deployer(config(tmp_path)); calls = []
    def kube(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1: raise subprocess.TimeoutExpired(args, 10)
        return 'token'
    monkeypatch.setattr(deploy, 'kube', kube)
    monkeypatch.setattr(release.time, 'sleep', lambda _: None)
    deploy.preflight_secrets()
    assert len(calls) == 2


@pytest.mark.parametrize('failure_at', [1, 2])
def test_missing_secrets_block_before_side_effects_or_rollout(tmp_path, services, monkeypatch, failure_at):
    deploy = Fake(config(tmp_path)); checks = []
    def preflight():
        checks.append(True)
        if len(checks) == failure_at: raise ValueError('Required secret missing')
    monkeypatch.setattr(deploy, 'preflight_secrets', preflight)
    with pytest.raises(ValueError, match='Required secret'): deploy.deploy(bundle(tmp_path), SHA, '123')
    assert not any(role in deploy.calls for role in release.ROLES)
    if failure_at == 1:
        assert deploy.calls == []
        assert not (tmp_path/'state/deployment.json').exists()
    else:
        assert deploy.held and 'open' not in deploy.calls
        assert json.loads((tmp_path/'state/deployment.json').read_text())['status'] == 'failed'


@pytest.mark.parametrize('case', ['missing', 'url', 'port', 'path', 'unreadable', 'empty', 'newline'])
def test_acceptance_preflight_before_side_effects(tmp_path, monkeypatch, case):
    cfg = config(tmp_path)
    if case == 'missing':
        del cfg['acceptance']
    elif case == 'url':
        cfg['acceptance']['api_url'] = 'file:///tmp/api'
    elif case == 'port':
        cfg['acceptance']['admin_health_url'] = 'https://admin.example.invalid:bad'
    elif case == 'path':
        cfg['acceptance']['token_file'] = 'relative'
    elif case == 'unreadable':
        (tmp_path / 'smoke-token').unlink()
    else:
        (tmp_path / 'smoke-token').write_text('' if case == 'empty' else 'one\ntwo')
    calls = []
    monkeypatch.setattr(release, 'run', lambda *a, **kw: calls.append(a))
    with pytest.raises(ValueError):
        release.Deployer(cfg)
    assert not calls
    assert not (tmp_path / 'state').exists()


@pytest.mark.parametrize('raw', [
    '{}', '[]', '{"evidence_type":"final_result","verified":true,"backup_id":"expected"}',
    '{"evidence_type":"creation_result","created":1,"backup_id":"expected"}',
    '{"evidence_type":"creation_result","created":true,"backup_id":"other"}',
    '{"evidence_type":"creation_result","created":false,"backup_id":null,"failure":"load_failed"}',
    '{"evidence_type":"creation_result","created":true,"backup_id":"expected","extra":true}',
    '{"evidence_type":"creation_result","created":false,"created":true,"backup_id":"expected"}',
])
def test_creation_result_rejects_ambiguous_or_wrong_receipts(raw):
    with pytest.raises(ValueError):
        release.verify_creation(raw, 'expected')


def test_creation_result_matches_exact_invocation():
    assert release.verify_creation('{"evidence_type":"creation_result","created":true,"backup_id":"expected"}', 'expected')['created'] is True


@pytest.mark.parametrize('failure', ['nonzero', 'wrong-set', 'restore'])
def test_failed_creation_never_applies_images(tmp_path, services, monkeypatch, failure):
    import subprocess
    def backup(*args, **kwargs):
        if failure == 'nonzero':
            raise subprocess.CalledProcessError(1, ['backup'])
        return json.dumps({'evidence_type': 'final_result', 'verified': True, 'backup_id': 'wrong'} if failure == 'restore' else
                          {'evidence_type': 'creation_result', 'created': True, 'backup_id': 'wrong'})
    monkeypatch.setattr(release, 'run', backup)
    deploy = Fake(config(tmp_path))
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        deploy.deploy(bundle(tmp_path), SHA, '123')
    assert deploy.held
    assert not set(release.ROLES).intersection(deploy.calls)
    assert 'open' not in deploy.calls


@pytest.mark.parametrize('bootstrap', [False, None])
def test_cli_names_bootstrap_blocker_without_exposing_private_values(tmp_path, monkeypatch, bootstrap):
    cfg = config(tmp_path)
    cfg['bootstrap_verified'] = bootstrap
    cfg['registry'] = 'private-registry-sentinel.example.invalid/wqs'
    cfg['smoke_owner'] = 'private-identity-sentinel'
    path = tmp_path / 'private-config.json'
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr('sys.argv', ['release.py', 'deploy', '--config', str(path),
                                    '--sha', SHA, '--run-id', '123', '--version', 'v0.1.0'])
    monkeypatch.setattr(release, 'run', lambda *a, **k: pytest.fail('subprocess started before bootstrap approval'))
    monkeypatch.setattr(release, 'github', lambda *a: pytest.fail('network started before bootstrap approval'))
    monkeypatch.setattr(release, 'write_record', lambda *a: pytest.fail('state changed before bootstrap approval'))
    with pytest.raises(SystemExit) as blocked:
        release.main()
    assert str(blocked.value) == ('Release blocked [bootstrap_required]: bootstrap verification required; '
                                  'complete and record bootstrap acceptance before promotion')
    assert path.read_text() == json.dumps(cfg)
    assert not Path(cfg['state_dir']).exists()


def test_cli_keeps_unclassified_private_exception_redacted(tmp_path, monkeypatch):
    path = tmp_path / 'private-config.json'
    path.write_text(json.dumps(config(tmp_path)))
    monkeypatch.setattr('sys.argv', ['release.py', 'deploy', '--config', str(path)])
    def fail(config):
        raise ValueError('private-token-and-host-sentinel')
    monkeypatch.setattr(release, 'validate_config', fail)
    with pytest.raises(SystemExit) as failed:
        release.main()
    assert str(failed.value) == 'Release failed: ValueError; inspect private state'


def test_physics_promotion_rejects_historical_circuit_receipt():
    historical={'sha':SHA,'roles_healthy':sorted(release.ROLES),'controller_progress':True,
                'cases':{name:True for name in release.CIRCUIT_CASES}}
    with pytest.raises(ValueError):release.verify_acceptance(historical,SHA)
    release.verify_acceptance(historical,SHA,require_physics=False,require_gpu=False)
    with pytest.raises(ValueError):release.verify_acceptance(cpu_evidence(),SHA)
    release.verify_acceptance(cpu_evidence(),SHA,require_gpu=False)


def test_physics_contract_inventory_has_all_operation_families():
    from qsim.release_probe import release_cases
    cpu_inventory=release_cases(include_gpu=False)
    assert len(cpu_inventory)==21
    assert release.CIRCUIT_CASES < set(cpu_inventory)
    assert set(cpu_inventory)==release.SMOKE_CASES
    inc1_inventory=release_cases(include_28q=False)
    assert len(inc1_inventory)==22
    assert set(inc1_inventory)==release.SMOKE_CASES | release.GPU_CASES
    inventory=release_cases()
    assert len(inventory)==24
    assert set(inventory)==release.SMOKE_CASES | release.GPU_CASES | release.GPU_28Q_CASES
    full_inventory=release_cases(include_30q=True)
    assert len(full_inventory)==25
    assert set(full_inventory)==release.SMOKE_CASES | release.ALL_GPU_CASES
    assert inventory['scqubits_export_lindblad'] is None
    assert len({(b['operation'],b.get('solver')) for b in inventory.values()
                if b and b['engine']=='lindblad'})==7


@pytest.mark.parametrize('member',sorted(release.SMOKE_CASES | release.GPU_CASES | release.GPU_28Q_CASES))
def test_missing_or_false_matrix_member_cannot_promote(member):
    for section in ('cases','jobs'):
        value=evidence();value[section].pop(member)
        with pytest.raises(ValueError):release.verify_acceptance(value,SHA)
    value=evidence();value['cases'][member]=1
    with pytest.raises(ValueError):release.verify_acceptance(value,SHA)


@pytest.mark.parametrize('field,value',[
    ('source_sha','b'*40),('worker_image','registry.example.invalid/old@sha256:'+'f'*64),
    ('owner','different'),('profile_id','gpu'),('context_sha256',None),('request_sha256',''),
    ('result_sha256',''),('native_status','RUNNING'),('native_status','FAILED_SETUP'),
    ('native_job_id',True),('cleaned',False),('mathematics_verified',False),
    ('allocation',{'worker_image':'wrong','cpus':2,'memory_gib':4,'backend':'cpu'})])
def test_wrong_physics_evidence_retains_promotion_gate(field,value):
    receipt=evidence();receipt['jobs']['lindblad_spectrum'][field]=value
    with pytest.raises(ValueError):release.verify_acceptance(receipt,SHA)


def test_unknown_receipt_matrix_gpu_and_duplicate_native_identity_fail():
    for mutate in (lambda r:r.update(schema=3),lambda r:r.update(schema=True),
                   lambda r:r.update(matrix='other'),lambda r:r.update(gpu_cells=['unproven']),
                   lambda r:r.update(gpu_cells=[]),
                   lambda r:r['cases'].update(extra=True),
                   lambda r:r['jobs']['lindblad_spectrum'].update(id=r['jobs']['josim_sfq']['id']),
                   lambda r:r['jobs']['lindblad_spectrum'].update(native_job_id=r['jobs']['josim_sfq']['native_job_id'])):
        receipt=copy.deepcopy(evidence());mutate(receipt)
        with pytest.raises(ValueError):release.verify_acceptance(receipt,SHA)


def test_standalone_stdlib_release_gate_has_no_application_import_dependency(tmp_path):
    import subprocess,sys
    result=subprocess.run([sys.executable,'-I','tools/cd/release.py','--help'],capture_output=True,text=True)
    assert result.returncode==0,result.stderr


@pytest.mark.parametrize('failure',['final-receipt','version-receipt','unknown-open-ack'])
def test_post_acceptance_failure_reestablishes_owned_hold(tmp_path,services,monkeypatch,failure):
    deploy=Fake(config(tmp_path));original_write=release.write_record;original_control=deploy.control
    triggered=False
    def write(path,record):
        nonlocal triggered
        if (not triggered and record.get('status')=='verified' and
                ((failure=='final-receipt' and path.name=='deployment.json') or
                 (failure=='version-receipt' and path.name==SHA+'.json'))):
            triggered=True;raise OSError('synthetic fsync failure')
        return original_write(path,record)
    def control(action,sha):
        value=original_control(action,sha)
        if failure=='unknown-open-ack' and action=='open':raise TimeoutError('synthetic acknowledgement loss')
        return value
    monkeypatch.setattr(release,'write_record',write);monkeypatch.setattr(deploy,'control',control)
    with pytest.raises((OSError,TimeoutError)):deploy.deploy(bundle(tmp_path),SHA,'123')
    record=json.loads((tmp_path/'state/deployment.json').read_text())
    assert deploy.held and deploy.calls[-1]=='hold'
    assert record['status']=='failed' and record['hold_recovery']=='verified'
    assert json.loads((tmp_path/'state'/ (SHA+'.json')).read_text())['status']=='failed'


def test_consistently_wrong_receipt_owner_is_rejected_at_deployment_boundary():
    receipt=evidence()
    for record in receipt['jobs'].values():record['owner']='different'
    with pytest.raises(ValueError,match='owner'):
        release.verify_acceptance(receipt,SHA,smoke_owner='verifier')


def test_api_candidate_patch_stages_physics_without_replacing_other_configuration(tmp_path,monkeypatch):
    deploy=release.Deployer(config(tmp_path));calls=[]
    monkeypatch.setattr(deploy,'kube',lambda *a,**kw:calls.append(a))
    deploy.apply('api',{'api':'candidate-digest','worker':'candidate-worker-digest',
                        release.CUDA_TARGET:CUDA_IMAGE},SHA,cuda_native_sha=NATIVE_SHA)
    patch=json.loads(calls[0][-1]);container=patch['spec']['template']['spec']['containers'][0]
    assert container=={'name':'api','image':'candidate-digest',
        'env':[{'name':'QSIM_PHYSICS_ENABLED','value':'1','valueFrom':None},
               {'name':'QSIM_WORKER_IMAGE','value':'candidate-worker-digest','valueFrom':None},
               {'name':'QSIM_CUDA_WORKER_IMAGE','value':CUDA_IMAGE,'valueFrom':None},
               {'name':'QSIM_CUDA_NATIVE_SHA256','value':NATIVE_SHA,'valueFrom':None},
               {'name':'QSIM_GPU_ROUTING_ENABLED','value':'1','valueFrom':None},
               {'name':'QSIM_GPU_28Q_ENABLED','value':'1','valueFrom':None},
               {'name':'QSIM_GPU_30Q_ENABLED','value':'0','valueFrom':None}]}
    assert 'replicas' not in patch['spec'] and 'volumes' not in patch['spec']['template']['spec']
    with pytest.raises(ValueError, match='28q'):
        deploy.apply('api',{'api':'candidate-digest','worker':'candidate-worker-digest',
                            release.CUDA_TARGET:CUDA_IMAGE},SHA,cuda_native_sha=NATIVE_SHA,
                     enable_28q=False,enable_30q=True)
    calls.clear()
    deploy.apply('api',{'api':'candidate-digest','worker':'candidate-worker-digest',
                        release.CUDA_TARGET:CUDA_IMAGE},SHA,cuda_native_sha=NATIVE_SHA,
                 enable_28q=False,enable_30q=False)
    backout_env = {e['name']: e['value'] for e in json.loads(calls[0][-1])['spec']['template']['spec']['containers'][0]['env']}
    assert backout_env['QSIM_GPU_ROUTING_ENABLED'] == '1'
    assert backout_env['QSIM_GPU_28Q_ENABLED'] == '0'
    assert backout_env['QSIM_GPU_30Q_ENABLED'] == '0'
    calls.clear()
    deploy.apply('api',{'api':'candidate-digest','worker':'candidate-worker-digest',
                        release.CUDA_TARGET:CUDA_IMAGE},SHA,cuda_native_sha=NATIVE_SHA,
                 enable_28q=True,enable_30q=True)
    optin_env = {e['name']: e['value'] for e in json.loads(calls[0][-1])['spec']['template']['spec']['containers'][0]['env']}
    assert optin_env['QSIM_GPU_28Q_ENABLED'] == '1'
    assert optin_env['QSIM_GPU_30Q_ENABLED'] == '1'


@pytest.mark.parametrize('previous_image',[None,'registry.example.invalid/old@sha256:'+'c'*64])
def test_fresh_api_process_admits_all_physics_with_patched_candidate_image(tmp_path,monkeypatch,previous_image):
    import os,subprocess,sys
    deploy=release.Deployer(config(tmp_path));calls=[]
    monkeypatch.setattr(deploy,'kube',lambda *args,**kw:calls.append(args))
    image='registry.example.invalid/candidate@sha256:'+'b'*64
    deploy.apply('api',{'api':'candidate-api','worker':image,release.CUDA_TARGET:CUDA_IMAGE},
                 SHA,cuda_native_sha=NATIVE_SHA)
    container=json.loads(calls[0][-1])['spec']['template']['spec']['containers'][0]
    env={'PATH':os.environ['PATH'],'QSIM_DATA':str(tmp_path/'api-data'),
         'QSIM_TOKEN_FILE':str(tmp_path/'api-data/users.json'),
         'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1'}
    if previous_image is not None:env['QSIM_WORKER_IMAGE']=previous_image
    env.update({item['name']:item['value'] for item in container['env']})
    code='''
import json,sys
from fastapi.testclient import TestClient
from qsim import settings,store
from qsim.api import app
from qsim.auth import digest
from qsim.release_probe import release_cases
expected,expected_cuda,expected_sha=sys.argv[1:4]
settings.DATA.mkdir()
settings.TOKEN_FILE.write_text(json.dumps([{'id':'smoke','active':True,'sha256':digest('synthetic-api-key')}]))
with TestClient(app) as client:
    for name in ('lindblad_spectrum','scqubits_spectrum','josim_sfq'):
        body=release_cases()[name]
        response=client.post('/api/jobs/'+body['engine'],json=body,
            headers={'Authorization':'Bearer synthetic-api-key','Idempotency-Key':name})
        assert response.status_code==202,response.text
        with store.connect() as db:
            context=json.loads(db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?',
                (response.json()['id'],)).fetchone()[0])
        assert context['worker_profile']['image']==expected
    caps=client.get('/api/capabilities',headers={'Authorization':'Bearer synthetic-api-key'})
    assert caps.status_code==200 and caps.json()['engines']['qsim']['max_qubits']==28
    for case_name,expected_tier in (
        ('qsim_qasm3_26q_gpu_probability','qsim-gpu-26q-v1'),
        ('qsim_qasm3_28q_gpu_probability','qsim-gpu-28q-v1'),
        ('qsim_qasm3_28q_gpu_sample','qsim-gpu-28q-v1'),
    ):
        gpu_body=release_cases()[case_name]
        response=client.post('/api/jobs',json=gpu_body,
            headers={'Authorization':'Bearer synthetic-api-key','Idempotency-Key':case_name})
        assert response.status_code==202,response.text
        with store.connect() as db:
            context=json.loads(db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?',
                (response.json()['id'],)).fetchone()[0])
        assert context['kind']=='qsim-gpu'
        assert context['tier_id']==expected_tier
        assert context['worker_profile']['image']==expected_cuda
        assert context['worker_profile']['native_sha256']==expected_sha
    body_30q=release_cases(include_30q=True)['qsim_qasm3_30q_gpu_probability']
    refused=client.post('/api/jobs',json=body_30q,
        headers={'Authorization':'Bearer synthetic-api-key','Idempotency-Key':'refused-30q'})
    assert refused.status_code==422,refused.text
'''
    completed=subprocess.run([sys.executable,'-c',code,image,CUDA_IMAGE,NATIVE_SHA],
                             env=env,capture_output=True,text=True,timeout=30)
    assert completed.returncode==0,completed.stderr


def test_capture_preserves_api_worker_image_for_recovery(tmp_path,monkeypatch):
    deploy=release.Deployer(config(tmp_path))
    image='registry.example.invalid/prior@sha256:'+'c'*64
    prior_cuda='registry.example.invalid/prior-cuda@sha256:'+'e'*64
    prior_sha='f'*64
    def kube(*args,**kwargs):
        role=args[2]
        env=[{'name':'QSIM_WORKER_IMAGE','value':image},
             {'name':'QSIM_CUDA_WORKER_IMAGE','value':prior_cuda},
             {'name':'QSIM_CUDA_NATIVE_SHA256','value':prior_sha}]
        if role=='api':
            env += [{'name':'QSIM_PHYSICS_ENABLED','value':'0'},
                    {'name':'QSIM_GPU_ROUTING_ENABLED','value':'1'},
                    {'name':'QSIM_GPU_28Q_ENABLED','value':'1'},
                    {'name':'QSIM_GPU_30Q_ENABLED','value':'0'},
                    {'name':'QSIM_GPU_30Q_SPEND_CAP_CENTS','value':'5000'}]
        return json.dumps({'spec':{'replicas':1,'strategy':{'type':'Recreate'},'template':{'spec':{'containers':[
            {'name':role,'image':'prior-role','env':env}]}}}})
    monkeypatch.setattr(deploy,'kube',kube)
    captured=deploy.capture()
    assert captured['api']=={
        'image':'prior-role',
        'physics_enabled':'0',
        'gpu_routing_enabled':'1',
        'gpu_28q_enabled':'1',
        'gpu_30q_enabled':'0',
        'worker_image':image,
        'cuda_worker_image':prior_cuda,
        'cuda_native_sha256':prior_sha,
        'gpu_env':{
            'QSIM_CUDA_NATIVE_SHA256':prior_sha,
            'QSIM_CUDA_WORKER_IMAGE':prior_cuda,
            'QSIM_GPU_28Q_ENABLED':'1',
            'QSIM_GPU_30Q_ENABLED':'0',
            'QSIM_GPU_30Q_SPEND_CAP_CENTS':'5000',
            'QSIM_GPU_ROUTING_ENABLED':'1',
        },
    }
    assert captured['controller']['gpu_env']=={
        'QSIM_CUDA_NATIVE_SHA256':prior_sha,
        'QSIM_CUDA_WORKER_IMAGE':prior_cuda,
    }


def test_held_cuda_acceptance_requires_opt_in_artifact_identity(tmp_path):
    root = bundle(tmp_path, cuda=False)
    with pytest.raises(ValueError, match='release mode'):
        release.validate_bundle(root, SHA)
    bundle(root, cuda=True)
    with pytest.raises(ValueError, match='release mode'):
        release.validate_bundle(root, SHA, cuda_canary=False)
    assert release.validate_bundle(root, SHA)[release.CUDA_TARGET]['native_sha256'] == NATIVE_SHA


@pytest.mark.parametrize('failure', [None, 'backup', 'cuda'])
def test_held_cuda_respects_backup_smoke_and_open_order(tmp_path, services, monkeypatch, failure):
    deploy = Fake(config(tmp_path))
    calls = deploy.calls

    def run(args, *a, **kw):
        if args == ['backup']:
            calls.append('backup')
            if failure == 'backup':
                raise RuntimeError('backup failed')
            return json.dumps({'evidence_type': 'creation_result', 'created': True,
                               'backup_id': kw['env']['WQS_BACKUP_SET_ID']})
        calls.append('cpu-acceptance')
        return json.dumps(evidence())

    def canary(*args):
        assert deploy.held
        calls.append('cuda-acceptance')
        if failure == 'cuda':
            raise RuntimeError('cuda failed')
        return {'status': 'verified'}

    monkeypatch.setattr(release, 'run', run)
    preflight = f"{int(release.time.time())}:{'a'*64}:{'b'*40}"
    monkeypatch.setattr(deploy, 'cuda_canary', canary)
    root = bundle(tmp_path, cuda=True)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            deploy.deploy(root, SHA, '123', cuda_preflight=preflight)
        assert deploy.held and 'open' not in calls and 'cpu-acceptance' not in calls
        assert ('cuda-acceptance' in calls) == (failure == 'cuda')
    else:
        receipt = deploy.deploy(root, SHA, '123', cuda_preflight=preflight)
        assert receipt['cuda_canary']['status'] == 'verified'
        assert [call for call in calls if call in ('backup', 'smoke', 'cuda-acceptance', 'cpu-acceptance', 'open')] == [
            'backup', 'smoke', 'cuda-acceptance', 'cpu-acceptance', 'open']


def test_one_shot_cuda_mode_selects_only_designated_head_and_its_merge(monkeypatch):
    candidate = 'a'*40
    other = 'b'*40
    monkeypatch.setattr(release, 'run', lambda *args: f'tree header\nparent {other}\nparent {candidate}\n\nmessage')
    assert release.cuda_requested(candidate, candidate)
    assert release.cuda_requested(SHA, candidate)
    assert not release.cuda_requested(SHA, other)
    assert not release.cuda_requested(SHA, '')
    with pytest.raises(ValueError):
        release.cuda_requested(SHA, 'true')


def test_stale_cuda_preflight_cannot_open_a_release_hold(tmp_path, services):
    deploy = Fake(config(tmp_path))
    old = f"{int(release.time.time() - 7201)}:{'a'*64}:{'b'*40}"
    with pytest.raises(ValueError, match='placement catalog'):
        deploy.deploy(bundle(tmp_path, cuda=True), SHA, '123', cuda_preflight=old)
    assert not deploy.held and 'publish' not in deploy.calls


def test_managed_versioned_receipt_checks_image_allocation_and_unique_pod():
    from qsim.controller import managed_job_name

    receipt = cpu_evidence()
    receipt['schema'] = 3
    scope = 'a' * 64
    for i, case in enumerate(('clifft_stim', 'qsim_qasm2_sample'), 1):
        job = receipt['jobs'][case]
        job.pop('cluster')
        job.pop('native_job_id')
        job.update(execution_mode='managed', managed_id=i, managed_scope=scope,
                   managed_name=managed_job_name(scope, job['id'], job['owner']), terminal_at=5, retired_at=6)
        job['allocation'].update(pod_uid=f'test-{i}', hostname='worker', cluster=f'test-owned-cluster-{i}',
                                 observed_at=4, memory_bytes=4_000_000_000, storage_bytes=0, gpus=0,
                                 runtime_digest=receipt['worker_image'].rsplit('@', 1)[1])
    release.verify_acceptance(receipt, SHA, require_gpu=False)
    for field, value in (('runtime_digest', None), ('memory_bytes', 3_999_999_999), ('pod_uid', 'test-2')):
        changed = copy.deepcopy(receipt)
        changed['jobs']['clifft_stim']['allocation'][field] = value
        with pytest.raises(ValueError):
            release.verify_acceptance(changed, SHA, require_gpu=False)
    changed = copy.deepcopy(receipt)
    changed['jobs']['clifft_stim']['retired_at'] = 5
    with pytest.raises(ValueError):
        release.verify_acceptance(changed, SHA, require_gpu=False)


def managed_evidence(scope='f' * 64):
    return evidence(scope=scope, managed_cpu=True)


@pytest.mark.parametrize('mutation', [
    'wrong-cuda-image', 'wrong-runtime-digest', 'wrong-native-sha', 'gpu-0', 'gpu-2', 'gpu-bool',
    'cpu-gpu-1', 'low-memory', 'low-storage', 'unretired-pod', 'missing-telemetry', 'v100-model',
    'uuid-model', 'pci-model', 'sm-7', 'bool-cc', 'wrong-native-module', 'legacy-gpu',
    'cpu-telemetry', 'redaction-false', 'cloud-disallowed',
])
def test_schema4_gpu_acceptance_negative_checks(mutation):
    receipt = evidence(managed_cpu=True)
    gpu_job = receipt['jobs']['qsim_qasm3_26q_gpu_probability']
    cpu_job = receipt['jobs']['qsim_qasm3_probability']
    if mutation == 'wrong-cuda-image':
        wrong = 'registry.example.invalid/wrong-cuda@sha256:' + '9' * 64
        gpu_job['worker_image'] = wrong
        gpu_job['allocation']['worker_image'] = wrong
    elif mutation == 'wrong-runtime-digest':
        gpu_job['allocation']['runtime_digest'] = 'sha256:' + '9' * 64
    elif mutation == 'wrong-native-sha':
        gpu_job['gpu_telemetry']['native_sha256'] = '9' * 64
    elif mutation == 'gpu-0':
        gpu_job['allocation']['gpus'] = 0
    elif mutation == 'gpu-2':
        gpu_job['allocation']['gpus'] = 2
    elif mutation == 'gpu-bool':
        gpu_job['allocation']['gpus'] = True
    elif mutation == 'cpu-gpu-1':
        cpu_job['allocation']['gpus'] = 1
    elif mutation == 'low-memory':
        gpu_job['allocation']['memory_bytes'] = 15_999_999_999
    elif mutation == 'low-storage':
        gpu_job['allocation']['storage_bytes'] = 29_999_999_999
    elif mutation == 'unretired-pod':
        gpu_job['retired_at'] = gpu_job['terminal_at']
    elif mutation == 'missing-telemetry':
        gpu_job.pop('gpu_telemetry')
    elif mutation == 'v100-model':
        gpu_job['gpu_telemetry']['accelerator_model'] = 'Tesla V100-SXM2-16GB'
    elif mutation == 'uuid-model':
        gpu_job['gpu_telemetry']['accelerator_model'] = 'RTX 5080 GPU-deadbeef'
    elif mutation == 'pci-model':
        gpu_job['gpu_telemetry']['accelerator_model'] = 'RTX 5080 0000:01:00.0'
    elif mutation == 'sm-7':
        gpu_job['gpu_telemetry']['compute_capability'] = 7.0
    elif mutation == 'bool-cc':
        gpu_job['gpu_telemetry']['compute_capability'] = True
    elif mutation == 'wrong-native-module':
        gpu_job['gpu_telemetry']['native_module'] = 'qsimcirq.qsim_avx2'
    elif mutation == 'legacy-gpu':
        gpu_job['execution_mode'] = 'legacy'
    elif mutation == 'cpu-telemetry':
        cpu_job['gpu_telemetry'] = sample_gpu_telemetry()
    elif mutation == 'redaction-false':
        receipt['public_redaction_verified'] = False
    elif mutation == 'cloud-disallowed':
        gpu_job['allocation'] = {
            'allocation_kind': 'cloud_managed', 'provider': 'runpod',
            'cluster': gpu_job['allocation']['cluster'], 'worker_image': CUDA_IMAGE,
            'gpus': 1, 'observed_at': 4, 'backend': 'cuda',
        }
    with pytest.raises(ValueError):
        release.verify_acceptance(receipt, SHA, worker_image=WORKER_IMAGE,
                                  cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA)


def test_verify_managed_receipt_cloud_branch():
    from qsim.controller import managed_job_name
    scope = 'a' * 64
    job_id = '1' * 32
    record = {
        'managed_scope': scope,
        'managed_name': managed_job_name(scope, job_id, 'verifier'),
        'managed_id': 7,
        'intent_at': 3,
        'terminal_at': 5,
        'retired_at': 6,
        'allocation': {
            'allocation_kind': 'cloud_managed', 'provider': 'runpod',
            'cluster': 'wqs-runpod-7', 'worker_image': CUDA_IMAGE,
            'gpus': 1, 'observed_at': 4, 'retired_at': 6,
        },
    }
    with pytest.raises(ValueError):
        release.verify_managed_receipt(record, CUDA_IMAGE, job_id, 'verifier', gpus=1, memory=16, storage=30)
    assert release.verify_managed_receipt(
        record, CUDA_IMAGE, job_id, 'verifier', gpus=1, memory=16, storage=30, allow_cloud=True
    ) == (scope, 7)
    # Single post-terminal observation (observed_at == retired_at) is valid for cloud_managed.
    post_only = copy.deepcopy(record)
    post_only['allocation']['observed_at'] = 6
    assert release.verify_managed_receipt(
        post_only, CUDA_IMAGE, job_id, 'verifier', gpus=1, memory=16, storage=30, allow_cloud=True
    ) == (scope, 7)
    # Cloud negative checks: unallowlisted provider, missing/wrong retired_at, bad intent_at, gpus=0.
    for mutate in (
        lambda r: r['allocation'].update(provider='aws'),
        lambda r: r['allocation'].pop('retired_at'),
        lambda r: r['allocation'].update(retired_at=7),
        lambda r: r.update(intent_at=6),
        lambda r: r['allocation'].update(gpus=0),
    ):
        bad = copy.deepcopy(record)
        mutate(bad)
        with pytest.raises(ValueError):
            release.verify_managed_receipt(
                bad, CUDA_IMAGE, job_id, 'verifier', gpus=1, memory=16, storage=30, allow_cloud=True
            )


def test_schema4_increment2_disabled_30q_and_historical_inc1_compat():
    inc1 = evidence(include_28q=False)
    with pytest.raises(ValueError):
        release.verify_acceptance(inc1, SHA)
    release.verify_acceptance(inc1, SHA, include_28q=False)

    inc2 = evidence(managed_cpu=True)
    release.verify_acceptance(inc2, SHA, worker_image=WORKER_IMAGE,
                              cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA)
    for mutate in (
        lambda r: r.update(disabled_30q_verified=False),
        lambda r: r.pop('disabled_30q_verified'),
        lambda r: r.update(capabilities_max_qubits=26),
        lambda r: r.update(capabilities_max_qubits=30),
        lambda r: r.update(capabilities_max_qubits=True),
        lambda r: r['jobs']['qsim_qasm3_28q_gpu_sample'].update(profile_id='qsim-gpu-26q-v1'),
        lambda r: r['jobs']['qsim_qasm3_28q_gpu_probability']['allocation'].update(
            allocation_kind='cloud_managed', provider='runpod', retired_at=6,
        ),
        lambda r: r['jobs']['qsim_qasm3_28q_gpu_sample']['allocation'].update(
            allocation_kind='cloud_managed', provider='runpod', retired_at=6,
        ),
    ):
        bad = copy.deepcopy(inc2)
        mutate(bad)
        with pytest.raises(ValueError):
            release.verify_acceptance(bad, SHA, worker_image=WORKER_IMAGE,
                                      cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA)


def test_schema4_optional_30q_cloud_and_k8s_acceptance():
    cloud_receipt = evidence(managed_cpu=True, include_28q=True, include_30q=True, cloud_30q=True)
    release.verify_acceptance(
        cloud_receipt, SHA, include_28q=True, include_30q=True,
        worker_image=WORKER_IMAGE, cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
    )
    k8s_receipt = evidence(managed_cpu=True, include_28q=True, include_30q=True, cloud_30q=False)
    release.verify_acceptance(
        k8s_receipt, SHA, include_28q=True, include_30q=True,
        worker_image=WORKER_IMAGE, cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
    )
    # 30q receipt must not satisfy default (include_30q=False) acceptance.
    with pytest.raises(ValueError):
        release.verify_acceptance(cloud_receipt, SHA)
    # Cloud allocation on 26q or 28q MUST be rejected even when include_30q=True!
    for forbidden_case in ('qsim_qasm3_26q_gpu_probability', 'qsim_qasm3_28q_gpu_probability', 'qsim_qasm3_28q_gpu_sample'):
        bad = copy.deepcopy(cloud_receipt)
        bad['jobs'][forbidden_case]['allocation'] = {
            'allocation_kind': 'cloud_managed', 'provider': 'runpod',
            'cluster': bad['jobs'][forbidden_case]['allocation']['cluster'],
            'worker_image': CUDA_IMAGE, 'gpus': 1, 'observed_at': 6, 'retired_at': 6, 'backend': 'cuda',
        }
        with pytest.raises(ValueError):
            release.verify_acceptance(
                bad, SHA, include_28q=True, include_30q=True,
                worker_image=WORKER_IMAGE, cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
            )
    # Wrong max_qubits, infra_kind mismatch, or unallowlisted cloud provider on 30q fails.
    for mutate in (
        lambda r: r.update(capabilities_max_qubits=28),
        lambda r: r.update(gpu_30q_infra_kind='k8s'),
        lambda r: r.update(gpu_30q_infra_kind='other'),
        lambda r: r['jobs']['qsim_qasm3_30q_gpu_probability'].pop('infra_kind'),
        lambda r: r['jobs']['qsim_qasm3_28q_gpu_probability'].update(infra_kind='cloud'),
        lambda r: r['jobs']['qsim_qasm3_30q_gpu_probability']['allocation'].update(provider='other'),
        lambda r: r['jobs']['qsim_qasm3_30q_gpu_probability']['allocation'].pop('retired_at'),
    ):
        bad = copy.deepcopy(cloud_receipt)
        mutate(bad)
        with pytest.raises(ValueError):
            release.verify_acceptance(
                bad, SHA, include_28q=True, include_30q=True,
                worker_image=WORKER_IMAGE, cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
            )
    # k8s-backed 30q release MUST reject cloud_managed allocation!
    spoofed_k8s_30q = copy.deepcopy(k8s_receipt)
    spoofed_k8s_30q['jobs']['qsim_qasm3_30q_gpu_probability']['allocation'] = {
        'allocation_kind': 'cloud_managed', 'provider': 'runpod',
        'cluster': spoofed_k8s_30q['jobs']['qsim_qasm3_30q_gpu_probability']['allocation']['cluster'],
        'worker_image': CUDA_IMAGE, 'gpus': 1, 'observed_at': 6, 'retired_at': 6, 'backend': 'cuda',
    }
    with pytest.raises(ValueError, match='cloud job allocation'):
        release.verify_acceptance(
            spoofed_k8s_30q, SHA, include_28q=True, include_30q=True,
            worker_image=WORKER_IMAGE, cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
        )
    # cloud-backed 30q release MUST reject non-cloud allocation!
    spoofed_cloud_30q = copy.deepcopy(cloud_receipt)
    spoofed_cloud_30q['jobs']['qsim_qasm3_30q_gpu_probability']['allocation'] = copy.deepcopy(
        k8s_receipt['jobs']['qsim_qasm3_30q_gpu_probability']['allocation']
    )
    with pytest.raises(ValueError, match='cloud_managed'):
        release.verify_acceptance(
            spoofed_cloud_30q, SHA, include_28q=True, include_30q=True,
            worker_image=WORKER_IMAGE, cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
        )


def test_same_sha_replay_verifies_schema4_cuda_identity(tmp_path, services):
    deploy = Fake(config(tmp_path))
    root = bundle(tmp_path, cuda=True)
    receipt = deploy.deploy(root, SHA, '123')
    assert receipt['status'] == 'verified'
    assert set(receipt['images']) == set(release.ALL_TARGETS)
    # Tampering stored schema or cuda_native_sha fails same-SHA replay.
    ledger = Path(deploy.config['state_dir']) / 'deployment.json'
    bad = copy.deepcopy(receipt)
    bad['acceptance'] = cpu_evidence()
    ledger.write_text(json.dumps(bad))
    with pytest.raises(ValueError, match='Schema 4'):
        deploy.deploy(root, SHA, '123')
    bad = copy.deepcopy(receipt)
    bad['images'][release.CUDA_TARGET] = 'registry.example.invalid/other-cuda@sha256:' + '1' * 64
    ledger.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        deploy.deploy(root, SHA, '123')


def test_rehearse_dispatch_backout_forwards_cuda_native_sha(tmp_path, monkeypatch):
    deploy = release.Deployer(config(tmp_path))
    deploy.managed_instance = 'wqs-test'
    scope = 'f' * 64
    monkeypatch.setattr(deploy, 'control', lambda action, sha: {
        'protocol': 1, 'release': sha, 'pending': 0, 'smoke_owner': '',
    })
    monkeypatch.setattr(deploy, 'verify_dispatch', lambda: scope)
    patched = []
    def fake_kube(*args, **kwargs):
        if args and args[0] == 'patch':
            patched.append(json.loads(args[-1]))
        return ''
    monkeypatch.setattr(deploy, 'kube', fake_kube)
    images = {'controller': 'ctrl-digest', 'worker': WORKER_IMAGE, release.CUDA_TARGET: CUDA_IMAGE}
    result = deploy.rehearse_dispatch_backout(SHA, images, scope, cuda_native_sha=NATIVE_SHA)
    assert result == {'legacy_route_verified': True, 'managed_route_restored': True, 'scope': scope}
    assert len(patched) == 2
    for patch, expected_mode in zip(patched, ('legacy', 'managed')):
        env = {item['name']: item['value'] for item in patch['spec']['template']['spec']['containers'][0]['env']}
        assert env['QSIM_DISPATCH_MODE'] == expected_mode
        assert env['QSIM_CUDA_WORKER_IMAGE'] == CUDA_IMAGE
        assert env['QSIM_CUDA_NATIVE_SHA256'] == NATIVE_SHA


@pytest.mark.parametrize('scenario', ['success', 'legacy', 'foreign-scope', 'backout-failure'])
def test_managed_cutover_keeps_hold_until_managed_acceptance_and_backout(
    tmp_path, services, monkeypatch, scenario,
):
    deploy = Fake(config(tmp_path))
    scope = 'f' * 64

    def verify_dispatch():
        deploy.calls.append('probe-' + deploy.dispatch_mode)
        return scope if scenario != 'backout-failure' or deploy.dispatch_mode != 'legacy' else 'e' * 64

    def control(action, sha):
        result = Fake.control(deploy, action, sha)
        result['smoke_owner'] = 'verifier' if action == 'smoke' else ''
        return result

    def run(args, *a, **kw):
        if args == ['backup']:
            deploy.calls.append('backup')
            assert deploy.held
            return json.dumps({'evidence_type': 'creation_result', 'created': True,
                               'backup_id': kw['env']['WQS_BACKUP_SET_ID']})
        deploy.calls.append('verify')
        assert deploy.held
        if scenario == 'legacy':
            return json.dumps(evidence())
        return json.dumps(managed_evidence(scope if scenario != 'foreign-scope' else 'e' * 64))

    monkeypatch.setattr(deploy, 'verify_dispatch', verify_dispatch)
    monkeypatch.setattr(deploy, 'control', control)
    monkeypatch.setattr(release, 'run', run)
    root = bundle(tmp_path)
    if scenario != 'success':
        with pytest.raises(ValueError):
            deploy.deploy(root, SHA, '123', managed_dispatch=True)
        assert deploy.held and 'open' not in deploy.calls
        return
    receipt = deploy.deploy(root, SHA, '123', managed_dispatch=True)
    assert not deploy.held
    assert receipt['dispatch_mode'] == 'managed'
    assert receipt['dispatch_backout'] == {
        'legacy_route_verified': True, 'managed_route_restored': True, 'scope': scope,
    }
    assert [step for step in deploy.calls if step.startswith('probe-') or step in
            ('hold', 'backup', 'verify', 'seal-smoke', 'open')] == [
        'hold', 'backup', 'probe-managed', 'verify', 'seal-smoke', 'probe-legacy', 'probe-managed', 'open',
    ]


@pytest.mark.parametrize('previous', [True, False])
@pytest.mark.parametrize('response', [None, '', 'private-sentinel'])
def test_backup_tools_block_before_ledger_publish_or_hold(tmp_path, services, monkeypatch, previous, response):
    cfg = config(tmp_path)
    ledger = Path(cfg['state_dir']) / 'deployment.json'
    if previous:
        ledger.parent.mkdir()
        ledger.write_text(json.dumps({'status': 'verified', 'sha': 'b' * 40}))
        original = ledger.read_bytes()
    path = tmp_path / 'release.json'
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr('sys.argv', ['release.py', 'deploy', '--config', str(path), '--sha', SHA,
                                    '--run-id', '123', '--artifacts', str(bundle(tmp_path))])
    monkeypatch.delenv('WQS_HELD_GPU_CANARY', raising=False)
    monkeypatch.setattr(release.Deployer, 'preflight_secrets', lambda self: None)
    calls = []

    def check_tools(args):
        calls.append(args)
        if response is None:
            raise OSError('private-sentinel')
        return response

    monkeypatch.setattr(release, 'run', check_tools)
    monkeypatch.setattr(release, 'write_record', lambda *a: pytest.fail('ledger mutation'))
    monkeypatch.setattr(release.Deployer, 'control', lambda *a: pytest.fail('admission control'))
    monkeypatch.setattr(release.Deployer, 'publish', lambda *a: pytest.fail('published'))
    with pytest.raises(SystemExit) as blocked:
        release.main()
    assert str(blocked.value) == 'Release blocked [backup_tools]: verify the runner binaries and approved backup pins'
    assert calls == [[release.sys.executable, '-m', 'tools.backup.live', '--check-tools',
                      '--config', '/private/backup/config.json']]
    if previous:
        assert ledger.read_bytes() == original
    else:
        assert not ledger.exists()
