import io
import hashlib
import json
from pathlib import Path
import urllib.error

import numpy as np
import pytest

from test_cd_acceptance import hook
from test_cd_release import CUDA_IMAGE, NATIVE_SHA, SHA, WORKER_IMAGE, config, evidence
from tools.cd import acceptance, release


def _make_28q_ghz_memory(ones=2048, *, corrupt_row=False):
    mem = np.zeros((4096, 28), dtype=np.uint8)
    mem[4096 - ones:, :] = 1
    if corrupt_row:
        mem[0, 0] = 1
    counts = {}
    for row in mem.tolist():
        key = ''.join(map(str, row))
        counts[key] = counts.get(key, 0) + 1
    summary = {
        'result_schema': 'qasm-samples/1',
        'engine': 'qsim 0.22.1',
        'importer': 'cirq 1.7.0',
        'input_format': 'qasm3',
        'operation': 'sample',
        'shots': 4096,
        'seed': 3317,
        'qubits': 28,
        'registers': [{'name': 'c', 'size': 28, 'offset': 0}],
        'counts': counts,
        'counts_truncated': False,
        'preview': mem[:20].tolist(),
        'preview_truncated': True,
        'compile_seconds': 0.2,
        'execution_seconds': 2.0,
        'elapsed_seconds': 2.3,
    }
    return mem, summary


@pytest.mark.parametrize('failure', [
    None, 'failed-job', 'wrong-owner', 'lost-hold', 'timeout', 'wrong-physics',
    'wrong-native-digest', 'leaked-public-field', 'wrong-gpu-reference',
    'wrong-28q-reference', 'wrong-28q-sample-support', 'wrong-28q-sample-bias',
    'wrong-gpu-digest', 'missing-cuda-ledger', 'wrong-capabilities-max-qubits',
    '30q-not-refused', '30q-wrong-status',
])
def test_live_flow_evidence_and_failures(tmp_path, monkeypatch, failure):
    verifier = hook(tmp_path)
    state_dir = Path(verifier.config['state_dir'])
    ledger = {
        'sha': SHA,
        'status': 'deploying',
        'images': {'worker': WORKER_IMAGE, release.CUDA_TARGET: CUDA_IMAGE},
        'artifacts': {release.CUDA_TARGET: {'native_sha256': NATIVE_SHA}},
    }
    if failure == 'missing-cuda-ledger':
        ledger['images'].pop(release.CUDA_TARGET)
    (state_dir / 'deployment.json').write_text(json.dumps(ledger))
    monkeypatch.setattr(verifier, 'roles', lambda expected, *, cuda_native_sha=None: None)
    probes = []

    def probe(native=False):
        probes.append(native)
        if failure == 'lost-hold':
            raise ValueError('hold lost')
        records = evidence()['jobs'] if native else {}
        for name, record in records.items():
            identifier = verifier.jobs[name]
            record['id'] = identifier
            if record.get('execution_mode') == 'managed':
                from qsim.controller import managed_job_name
                record['managed_name'] = managed_job_name(record['managed_scope'], identifier, record['owner'])
            record['result_sha256'] = hashlib.sha256(artifacts[identifier]).hexdigest()
        if native and failure == 'wrong-native-digest':
            records['lindblad_spectrum']['result_sha256'] = '0' * 64
        if native and failure == 'wrong-gpu-digest':
            wrong = 'registry.example.invalid/wrong-cuda@sha256:' + '9' * 64
            records['qsim_qasm3_26q_gpu_probability']['worker_image'] = wrong
            records['qsim_qasm3_26q_gpu_probability']['allocation']['worker_image'] = wrong
        return {'cleaned': True, 'heartbeat': len(probes), 'native_succeeded': native, 'jobs': records}

    monkeypatch.setattr(verifier, 'probe', probe)
    submitted = {}
    artifacts = {}
    ref26 = json.loads((Path(__file__).resolve().parents[1] / 'qsim' / 'cuda_release_reference.json').read_text())
    ref26_probs = np.asarray(ref26['probabilities_scale_2_26'], dtype=np.float64) / float(1 << 26)
    ref28 = json.loads((Path(__file__).resolve().parents[1] / 'qsim' / 'cuda_28q_release_reference.json').read_text())
    ref28_probs = np.asarray(ref28['probabilities'], dtype=np.float64)
    real_verifier = acceptance.verify_result

    def simulated_math(body, summary, artifact, *, name=None, related=None):
        # Control-flow test only. Packaged tests below execute actual math.
        if body['engine'] not in ('lindblad', 'scqubits', 'josim'):
            return real_verifier(body, summary, artifact, name=name)
        if failure == 'wrong-physics':
            raise ValueError('synthetic physics failure')
        return {'metadata': {'lindblad_request': acceptance.cases()['lindblad_spectrum']}, 'arrays': {}}

    monkeypatch.setattr(acceptance, 'verify_result', simulated_math)

    def _classify_body(body):
        if body.get('engine') == 'qsim' and body.get('input_format') == 'qasm3':
            if body.get('operation') == 'basis_probabilities' and body.get('bitstrings'):
                width = len(body['bitstrings'][0])
                if width in (26, 28, 30):
                    return f'gpu_{width}q_prob'
            if body.get('operation') == 'sample' and body.get('shots') == 4096:
                return 'gpu_28q_sample'
        return 'cpu'

    def request(path, body=None, key=None, external=False):
        if failure == 'timeout':
            raise TimeoutError()
        if path == '/api/me':
            return json.dumps({'id': 'wrong' if failure == 'wrong-owner' else 'verifier'}).encode()
        if path == '/api/capabilities':
            cap_max = 26 if failure == 'wrong-capabilities-max-qubits' else 28
            return json.dumps({'engines': {'qsim': {'max_qubits': cap_max}}}).encode()
        if external:
            return b'{"status":"ok"}'
        if path == '/readyz':
            return b'{"status":"ready"}'
        if body is not None:
            if key is None:
                # Disabled 30q refusal probe.
                assert len(body['bitstrings'][0]) == 30
                if failure == '30q-not-refused':
                    return json.dumps({'id': '9' * 32}).encode()
                code = 503 if failure == '30q-wrong-status' else 422
                raise urllib.error.HTTPError(path, code, 'Refused', {}, io.BytesIO(b'{"detail":"disabled"}'))
            assert key.startswith('release:' + SHA + ':')
            intention = json.loads(verifier.receipt_path.read_text())
            assert intention['status'] == 'submitting' and intention['next_case']
            job = f'{len(submitted)+1:032x}'
            submitted[job] = body
            return json.dumps({'id': job}).encode()
        job = path.split('/')[3]
        body = submitted[job]
        kind = _classify_body(body)
        probability = body['operation'] == 'basis_probabilities'
        if path.endswith('/result'):
            buffer = io.BytesIO()
            if kind == 'gpu_26q_prob':
                probs = ref26_probs.copy()
                if failure == 'wrong-gpu-reference':
                    probs[0] += 0.05 / float(1 << 26)
                arrays = {'bitstrings': np.asarray(body['bitstrings']), 'probabilities': probs}
            elif kind == 'gpu_28q_prob':
                probs = ref28_probs.copy()
                if failure == 'wrong-28q-reference':
                    probs[0] += 0.05 / float(1 << 28)
                arrays = {'bitstrings': np.asarray(body['bitstrings']), 'probabilities': probs}
            elif kind == 'gpu_28q_sample':
                ones = 2171 if failure == 'wrong-28q-sample-bias' else 2048
                mem, _ = _make_28q_ghz_memory(ones=ones, corrupt_row=(failure == 'wrong-28q-sample-support'))
                arrays = {'classical_memory': mem}
            elif probability:
                arrays = {'bitstrings': np.asarray(['0', '1']), 'probabilities': np.asarray([0., 1.])}
            else:
                arrays = {'measurements' if body['input_format'] == 'stim' else 'classical_memory':
                          np.ones((16, 1), dtype=np.uint8)}
            np.savez_compressed(buffer, **arrays)
            artifacts[job] = buffer.getvalue()
            return artifacts[job]
        if kind in ('gpu_26q_prob', 'gpu_28q_prob'):
            width = 26 if kind == 'gpu_26q_prob' else 28
            probs = (ref26_probs if width == 26 else ref28_probs).copy()
            if width == 26 and failure == 'wrong-gpu-reference':
                probs[0] += 0.05 / float(1 << 26)
            if width == 28 and failure == 'wrong-28q-reference':
                probs[0] += 0.05 / float(1 << 28)
            summary = {
                'engine': 'qsim 0.22.1', 'importer': 'cirq 1.7.0', 'input_format': 'qasm3',
                'operation': 'basis_probabilities', 'qubits': width,
                'bitstrings': body['bitstrings'], 'bit_order': 'big',
                'probabilities': probs.tolist(), 'precision': 'single',
                'compile_seconds': 0.2, 'execution_seconds': 0.8, 'elapsed_seconds': 1.0,
            }
            payload = {
                'id': job, 'status': 'FAILED' if failure == 'failed-job' else 'SUCCEEDED',
                'summary': summary,
            }
            if failure == 'leaked-public-field':
                payload['gpu_telemetry'] = {'accelerator_model': 'RTX 5080'}
            return json.dumps(payload).encode()
        if kind == 'gpu_28q_sample':
            ones = 2171 if failure == 'wrong-28q-sample-bias' else 2048
            _, summary = _make_28q_ghz_memory(ones=ones, corrupt_row=(failure == 'wrong-28q-sample-support'))
            payload = {
                'id': job, 'status': 'FAILED' if failure == 'failed-job' else 'SUCCEEDED',
                'summary': summary,
            }
            return json.dumps(payload).encode()
        return json.dumps({
            'id': job, 'status': 'FAILED' if failure == 'failed-job' else 'SUCCEEDED',
            'summary': {'engine': body['engine'] + ' test', 'operation': body['operation'],
                        'shots': 16, 'counts': {'1': 16}, 'bitstrings': ['0', '1'], 'probabilities': [0, 1]},
        }).encode()

    monkeypatch.setattr(verifier, 'request', request)
    if failure:
        with pytest.raises((ValueError, TimeoutError)):
            verifier.execute()
        if verifier.receipt_path.exists():
            assert json.loads(verifier.receipt_path.read_text())['status'] != 'verified'
    else:
        result = verifier.execute()
        assert result['schema'] == 4
        assert result['gpu_cells'] == sorted(release.GPU_CASES | release.GPU_28Q_CASES)
        assert result['public_redaction_verified'] is True
        assert result['capabilities_max_qubits'] == 28
        assert result['disabled_30q_verified'] is True
        assert set(result['cases']) == set(acceptance.cases())
        assert len(submitted) == 24 and probes[-1] is True
        assert json.loads(verifier.receipt_path.read_text())['status'] == 'verified'
    # This hook never edits the parent's deployment ledger, admission or jobs.
    assert json.loads((state_dir / 'deployment.json').read_text()) == ledger


@pytest.mark.parametrize('scenario', ['ok', 'bad-30q-prob', 'infra-kind-mismatch'])
def test_live_flow_optional_30q_cloud_acceptance(tmp_path, monkeypatch, scenario):
    bad_30q = scenario == 'bad-30q-prob'
    conf = config(tmp_path)
    Path(conf['state_dir']).mkdir()
    conf['acceptance'] = {
        'api_url': 'https://api.example.invalid',
        'admin_health_url': 'http://admin.example.invalid/healthz',
        'token_file': str(tmp_path / 'token'),
    }
    (tmp_path / 'token').write_text('synthetic')
    verifier = acceptance.Acceptance(conf, SHA, include_28q=True, include_30q=True)
    state_dir = Path(verifier.config['state_dir'])
    ledger = {
        'sha': SHA,
        'status': 'deploying',
        'images': {'worker': WORKER_IMAGE, release.CUDA_TARGET: CUDA_IMAGE},
        'artifacts': {release.CUDA_TARGET: {'native_sha256': NATIVE_SHA}},
    }
    (state_dir / 'deployment.json').write_text(json.dumps(ledger))

    def fake_roles(expected, *, cuda_native_sha=None):
        verifier.gpu_30q_infra_kind = 'k8s' if scenario == 'infra-kind-mismatch' else 'cloud'

    monkeypatch.setattr(verifier, 'roles', fake_roles)

    submitted = {}
    artifacts = {}
    probes = []

    def probe(native=False):
        probes.append(native)
        records = evidence(include_28q=True, include_30q=True, cloud_30q=True)['jobs'] if native else {}
        for name, record in records.items():
            identifier = verifier.jobs[name]
            record['id'] = identifier
            if record.get('execution_mode') == 'managed':
                from qsim.controller import managed_job_name
                record['managed_name'] = managed_job_name(record['managed_scope'], identifier, record['owner'])
            record['result_sha256'] = hashlib.sha256(artifacts[identifier]).hexdigest()
        return {'cleaned': True, 'heartbeat': len(probes), 'native_succeeded': native, 'jobs': records}

    monkeypatch.setattr(verifier, 'probe', probe)
    ref26 = json.loads((Path(__file__).resolve().parents[1] / 'qsim' / 'cuda_release_reference.json').read_text())
    ref26_probs = np.asarray(ref26['probabilities_scale_2_26'], dtype=np.float64) / float(1 << 26)
    ref28 = json.loads((Path(__file__).resolve().parents[1] / 'qsim' / 'cuda_28q_release_reference.json').read_text())
    ref28_probs = np.asarray(ref28['probabilities'], dtype=np.float64)
    real_verifier = acceptance.verify_result

    def simulated_math(body, summary, artifact, *, name=None, related=None):
        if body['engine'] not in ('lindblad', 'scqubits', 'josim'):
            return real_verifier(body, summary, artifact, name=name)
        return {'metadata': {'lindblad_request': acceptance.cases()['lindblad_spectrum']}, 'arrays': {}}

    monkeypatch.setattr(acceptance, 'verify_result', simulated_math)

    def request(path, body=None, key=None, external=False):
        if path == '/api/me':
            return json.dumps({'id': 'verifier'}).encode()
        if path == '/api/capabilities':
            return json.dumps({'engines': {'qsim': {'max_qubits': 30}}}).encode()
        if external:
            return b'{"status":"ok"}'
        if path == '/readyz':
            return b'{"status":"ready"}'
        if body is not None:
            assert key is not None, '30q enabled mode must not send disabled-30q probe'
            job = f'{len(submitted)+1:032x}'
            submitted[job] = body
            return json.dumps({'id': job}).encode()
        job = path.split('/')[3]
        body = submitted[job]
        is_prob = body['operation'] == 'basis_probabilities'
        width = len(body['bitstrings'][0]) if is_prob and body.get('bitstrings') else None
        is_28q_sample = body.get('engine') == 'qsim' and body['operation'] == 'sample' and body.get('shots') == 4096
        if path.endswith('/result'):
            buffer = io.BytesIO()
            if width == 26:
                arrays = {'bitstrings': np.asarray(body['bitstrings']), 'probabilities': ref26_probs}
            elif width == 28:
                arrays = {'bitstrings': np.asarray(body['bitstrings']), 'probabilities': ref28_probs}
            elif width == 30:
                probs = np.zeros(64, dtype=np.float64)
                probs[body['bitstrings'].index('1001' + '0' * 26)] = 0.5 if bad_30q else 1.0
                arrays = {'bitstrings': np.asarray(body['bitstrings']), 'probabilities': probs}
            elif is_28q_sample:
                mem, _ = _make_28q_ghz_memory()
                arrays = {'classical_memory': mem}
            elif is_prob:
                arrays = {'bitstrings': np.asarray(['0', '1']), 'probabilities': np.asarray([0., 1.])}
            else:
                arrays = {'measurements' if body['input_format'] == 'stim' else 'classical_memory':
                          np.ones((16, 1), dtype=np.uint8)}
            np.savez_compressed(buffer, **arrays)
            artifacts[job] = buffer.getvalue()
            return artifacts[job]
        if width in (26, 28, 30):
            if width == 26:
                probs = ref26_probs
            elif width == 28:
                probs = ref28_probs
            else:
                probs = np.zeros(64, dtype=np.float64)
                probs[body['bitstrings'].index('1001' + '0' * 26)] = 0.5 if bad_30q else 1.0
            return json.dumps({
                'id': job, 'status': 'SUCCEEDED',
                'summary': {
                    'engine': 'qsim 0.22.1', 'importer': 'cirq 1.7.0', 'input_format': 'qasm3',
                    'operation': 'basis_probabilities', 'qubits': width,
                    'bitstrings': body['bitstrings'], 'bit_order': 'big',
                    'probabilities': probs.tolist(), 'precision': 'single',
                    'compile_seconds': 0.2, 'execution_seconds': 1.0, 'elapsed_seconds': 1.3,
                },
            }).encode()
        if is_28q_sample:
            _, summary = _make_28q_ghz_memory()
            return json.dumps({'id': job, 'status': 'SUCCEEDED', 'summary': summary}).encode()
        return json.dumps({
            'id': job, 'status': 'SUCCEEDED',
            'summary': {'engine': body['engine'] + ' test', 'operation': body['operation'],
                        'shots': 16, 'counts': {'1': 16}, 'bitstrings': ['0', '1'], 'probabilities': [0, 1]},
        }).encode()

    monkeypatch.setattr(verifier, 'request', request)
    if bad_30q:
        with pytest.raises(ValueError, match='target probability'):
            verifier.execute()
    elif scenario == 'infra-kind-mismatch':
        with pytest.raises(ValueError, match='infra kind mismatch'):
            verifier.execute()
    else:
        result = verifier.execute()
        assert result['schema'] == 4
        assert result['capabilities_max_qubits'] == 30
        assert result['disabled_30q_verified'] is False
        assert result['gpu_30q_infra_kind'] == 'cloud'
        assert result['gpu_cells'] == sorted(release.ALL_GPU_CASES)
        assert len(submitted) == 25
        assert result['jobs']['qsim_qasm3_30q_gpu_probability']['allocation']['allocation_kind'] == 'cloud_managed'
