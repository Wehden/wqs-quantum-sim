import io
import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from test_cd_acceptance import hook
from test_cd_release import CUDA_IMAGE, NATIVE_SHA, SHA, WORKER_IMAGE, evidence
from tools.cd import acceptance, release


@pytest.mark.parametrize('failure', [
    None, 'failed-job', 'wrong-owner', 'lost-hold', 'timeout', 'wrong-physics',
    'wrong-native-digest', 'leaked-public-field', 'wrong-gpu-reference',
    'wrong-gpu-digest', 'missing-cuda-ledger',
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
    ref = json.loads((Path(__file__).resolve().parents[1] / 'qsim' / 'cuda_release_reference.json').read_text())
    ref_probs = np.asarray(ref['probabilities_scale_2_26'], dtype=np.float64) / float(1 << 26)
    real_verifier = acceptance.verify_result

    def simulated_math(body, summary, artifact, *, name=None, related=None):
        # Control-flow test only. Packaged tests below execute actual math.
        if body['engine'] not in ('lindblad', 'scqubits', 'josim'):
            return real_verifier(body, summary, artifact, name=name)
        if failure == 'wrong-physics':
            raise ValueError('synthetic physics failure')
        return {'metadata': {'lindblad_request': acceptance.cases()['lindblad_spectrum']}, 'arrays': {}}

    monkeypatch.setattr(acceptance, 'verify_result', simulated_math)

    def request(path, body=None, key=None, external=False):
        if failure == 'timeout':
            raise TimeoutError()
        if path == '/api/me':
            return json.dumps({'id': 'wrong' if failure == 'wrong-owner' else 'verifier'}).encode()
        if external:
            return b'{"status":"ok"}'
        if path == '/readyz':
            return b'{"status":"ready"}'
        if body is not None:
            assert key.startswith('release:' + SHA + ':')
            intention = json.loads(verifier.receipt_path.read_text())
            assert intention['status'] == 'submitting' and intention['next_case']
            job = f'{len(submitted)+1:032x}'
            submitted[job] = body
            return json.dumps({'id': job}).encode()
        job = path.split('/')[3]
        body = submitted[job]
        is_gpu = (
            body.get('engine') == 'qsim' and body.get('input_format') == 'qasm3'
            and body.get('operation') == 'basis_probabilities'
            and len(body.get('bitstrings', [''])[0]) == 26
        )
        probability = body['operation'] == 'basis_probabilities'
        if path.endswith('/result'):
            buffer = io.BytesIO()
            if is_gpu:
                probs = ref_probs.copy()
                if failure == 'wrong-gpu-reference':
                    probs[0] += 0.05 / float(1 << 26)
                arrays = {'bitstrings': np.asarray(body['bitstrings']), 'probabilities': probs}
            elif probability:
                arrays = {'bitstrings': np.asarray(['0', '1']), 'probabilities': np.asarray([0., 1.])}
            else:
                arrays = {'measurements' if body['input_format'] == 'stim' else 'classical_memory':
                          np.ones((16, 1), dtype=np.uint8)}
            np.savez_compressed(buffer, **arrays)
            artifacts[job] = buffer.getvalue()
            return artifacts[job]
        if is_gpu:
            probs = ref_probs.copy()
            if failure == 'wrong-gpu-reference':
                probs[0] += 0.05 / float(1 << 26)
            summary = {
                'engine': 'qsim 0.22.1', 'importer': 'cirq 1.6.1', 'input_format': 'qasm3',
                'operation': 'basis_probabilities', 'qubits': 26,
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
        assert result['gpu_cells'] == ['qsim_qasm3_26q_gpu_probability']
        assert result['public_redaction_verified'] is True
        assert set(result['cases']) == set(acceptance.cases())
        assert len(submitted) == len(acceptance.cases()) and probes[-1] is True
        assert json.loads(verifier.receipt_path.read_text())['status'] == 'verified'
    # This hook never edits the parent's deployment ledger, admission or jobs.
    assert json.loads((state_dir / 'deployment.json').read_text()) == ledger
