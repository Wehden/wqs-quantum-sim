"""CPU fault injection for the bounded worker sampling screen."""
import base64
from collections import Counter
import importlib.metadata
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from pydantic import ValidationError
import pytest

from qsim.models import Submission

spec = importlib.util.spec_from_file_location('sampling_probe', Path(__file__).with_name('probe.py'))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.mark.parametrize('field,value', [('bitstrings', ['00000000']), ('bit_order', 'big')])
def test_frozen_requests_follow_public_sampling_contract(field, value):
    request = probe.request_for(2, 0)
    assert request['seed'] == 2517
    assert probe.request_for(3, 4)['seed'] == 2621
    assert probe.request_for(9, 4)['seed'] == 3221
    public = {key: request[key] for key in ('engine', 'input_format', 'operation', 'circuit', 'shots', 'seed')}
    assert Submission(**public).model_dump() == request
    with pytest.raises(ValidationError, match='bitstrings is only valid|does not accept bitstrings or bit_order'):
        Submission(**public, **{field: value})


@pytest.mark.parametrize('fault,outcome', [
    ('none', None), ('reversed', 'distribution_failure'), ('width', 'invalid_output'),
    ('signed', 'invalid_output'), ('wrong_preview', 'invalid_output'), ('wrong_register', 'invalid_output'),
    ('extra_array', 'invalid_output'),
])
def test_sample_audit_recomputes_worker_contract(tmp_path, fault, outcome):
    request = probe.request_for(2, 0)
    count = request['shots']
    rows = np.tile(np.array([1, 0, 0, 1, 0, 0, 0, 0], dtype=np.uint8), (count, 1))
    if fault == 'reversed':
        rows = rows[:, ::-1]
    if fault == 'width':
        rows = rows[:, :-1]
    if fault == 'signed':
        rows = rows.astype(np.int8)
    artifact = io.BytesIO()
    arrays = {'classical_memory': rows}
    if fault == 'extra_array':
        arrays['unexpected'] = rows
    np.savez_compressed(artifact, **arrays)
    summary = dict(result_schema='qasm-samples/1', operation='sample',
                   input_format='qasm2', shots=count, seed=request['seed'], qubits=8,
                   registers=[dict(name='c', size=8, offset=1 if fault == 'wrong_register' else 0)],
                   engine='qsim ' + importlib.metadata.version('qsimcirq'),
                   importer='cirq ' + importlib.metadata.version('cirq-core'),
                   counts=dict(Counter(''.join(map(str, row)) for row in rows)), counts_truncated=False,
                   preview=[] if fault == 'wrong_preview' else rows[:20].tolist(), preview_truncated=True,
                   compile_seconds=.01, execution_seconds=.02, elapsed_seconds=.03)
    result = tmp_path / 'result.json'
    result.write_text(json.dumps(dict(status='SUCCEEDED', summary=summary,
                                     artifact=base64.b64encode(artifact.getvalue()).decode())))
    if outcome:
        with pytest.raises(ValueError, match=outcome):
            probe.audit(result, request, 2)
    else:
        observed, details = probe.audit(result, request, 2)
        np.testing.assert_array_equal(observed, rows)
        assert details['output_bytes'] == result.stat().st_size


@pytest.mark.parametrize('fusion,module,expected', [
    (4, probe.CUDA_MODULE, 'simulator_options'),
    (2, 'qsimcirq.qsim_basic', 'native_backend'),
])
def test_cuda_rejects_fusion_drift_and_cpu_fallback(fusion, module, expected):
    simulator = SimpleNamespace(qsim_options={'f': fusion, 'g': True, 'gmode': 0, 't': 1},
                                _sim_module=SimpleNamespace(__name__=module, __file__=__file__))
    with pytest.raises(ValueError, match=expected):
        probe.verify_simulator(simulator, 'cuda')


def test_cuda_diagnostics_record_failed_driver_call():
    def cuInit(flags):
        assert flags == 0
        return (0,)

    def cuDeviceGetCount():
        return (2,)

    proof = {}
    assert probe.cuda_call(proof, cuInit, 0) == ()
    with pytest.raises(ValueError, match='unsupported_runtime'):
        probe.cuda_call(proof, cuDeviceGetCount)
    assert proof == {'cuda_calls': [{'call': 'cuInit', 'status': 0},
                                    {'call': 'cuDeviceGetCount', 'status': 2}],
                     'cuda_status': 2}


@pytest.mark.parametrize('active,expected', [(0, True), (1, False)])
def test_cuda_synchronizes_only_the_assigned_device(active, expected):
    class DeviceHandle:
        def __init__(self, ordinal):
            self.ordinal = ordinal

        def __int__(self):
            return self.ordinal

    driver = SimpleNamespace(
        cuCtxGetDevice=lambda: (0, DeviceHandle(active)),
        cuCtxSynchronize=Mock(return_value=(0,)),
    )

    def checked(function, *args):
        response = function(*args)
        assert response[0] == 0
        return response[1:]

    if expected:
        probe.synchronize_device(driver, checked, DeviceHandle(0))
        driver.cuCtxSynchronize.assert_called_once_with()
    else:
        with pytest.raises(ValueError, match='unsupported_runtime'):
            probe.synchronize_device(driver, checked, DeviceHandle(0))
        driver.cuCtxSynchronize.assert_not_called()


@pytest.mark.parametrize('replay,trace,outcome', [
    (True, {}, 'missing_device_proof'),
    (True, {'kind': 'CUPTI_CONCURRENT_KERNEL', 'dropped_records': 1}, 'missing_device_proof'),
    (True, {'kind': 'CUPTI_CONCURRENT_KERNEL', 'dropped_records': 0, 'context_id': 2,
            'sample_kernels': [dict(name='SampleKernel', device=0, context=3, start=1, end=2)]},
     'missing_device_proof'),
    (True, {'kind': 'CUPTI_CONCURRENT_KERNEL', 'dropped_records': 0, 'context_id': 2,
            'sample_kernels': [dict(name='SampleKernel', device=0, context=2, start=1, end=2)]}, None),
    (False, {}, None),
    (False, {'kind': 'CUPTI_MEMORY2', 'status': 'unavailable', 'enabled': False}, None),
    (False, {'kind': 'CUPTI_MEMORY2', 'status': 'incomplete', 'enabled': True,
             'peak_bytes': None, 'dropped_records': None}, None),
    (False, {'kind': 'CUPTI_MEMORY2', 'status': 'measured', 'enabled': True,
             'peak_bytes': 6 * probe.GIB, 'dropped_records': 0}, None),
    (False, {'kind': 'CUPTI_MEMORY2', 'status': 'measured', 'enabled': True,
             'peak_bytes': 6 * probe.GIB + 1, 'dropped_records': 0}, 'resource_refusal'),
    (False, {'kind': 'CUPTI_MEMORY2', 'status': 'incomplete', 'enabled': True,
             'peak_bytes': 8 * probe.GIB, 'dropped_records': 1}, None),
])
def test_cuda_requires_replay_proof_and_accepts_optional_allocation_telemetry(replay, trace, outcome):
    data = dict(native_module=probe.CUDA_MODULE, options={'f': 2, 'g': True, 'gmode': 0, 't': 1},
                synchronized=True, address_limit_bytes=None, container_memory_max_bytes=16 * 1000**3,
                file_limit_bytes=probe.MAX_FILE, rss_peak_bytes=probe.GIB,
                device=dict(total_bytes=8 * probe.GIB, ordinal=0, uuid='fake-device'))
    data['kernel_trace' if replay else 'allocation_trace'] = trace
    if outcome:
        with pytest.raises(ValueError, match=outcome):
            probe.verify_attempt(data, 'cuda', 16 * probe.GIB, replay=replay)
    else:
        probe.verify_attempt(data, 'cuda', 16 * probe.GIB, replay=replay)


def test_cuda_child_inherits_address_space_and_keeps_output_bounds(tmp_path, monkeypatch, capsys):
    (tmp_path / 'request.json').write_text('{}')
    configure = Mock()
    monkeypatch.setattr(probe.resource, 'setrlimit', configure)
    monkeypatch.setattr(probe.resource, 'getrlimit', Mock(side_effect=lambda limit: {
        probe.resource.RLIMIT_AS: (probe.resource.RLIM_INFINITY,) * 2,
        probe.resource.RLIMIT_FSIZE: (probe.MAX_FILE,) * 2,
    }.get(limit, (0, 0))))
    monkeypatch.setattr(probe, 'cuda_memory_snapshot', Mock(return_value={'status': 'observed', 'free_bytes': 0}))
    monkeypatch.setattr(probe, 'start_kernel_trace', Mock(side_effect=ValueError('missing_device_proof')))

    probe.child(SimpleNamespace(child='cuda', replay=True, child_dir=tmp_path))

    assert configure.call_args_list == [
        ((probe.resource.RLIMIT_FSIZE, (probe.MAX_FILE,) * 2),),
        ((probe.resource.RLIMIT_CORE, (0, 0)),),
    ]
    proof = json.loads(capsys.readouterr().out)
    assert proof['memory_rlimits_bytes']['AS'] == [None, None]
    assert proof['vram_snapshot_before']['free_bytes'] == 0


def test_missing_or_failed_pair_cannot_qualify():
    valid = np.zeros((4096, 26), dtype=np.uint8)
    incomplete_arms = [{'cpu': valid, 'cuda': valid}] * 4 + [{'cpu': valid}]
    assert probe.qualify(9, incomplete_arms, 5)['status'] == 'incomplete_pairs'
    assert probe.qualify(9, incomplete_arms[:4], 5)['status'] == 'incomplete_pairs'
    short = {'cpu': valid[1:], 'cuda': valid}
    assert probe.qualify(9, incomplete_arms[:4] + [short], 5)['status'] == 'incomplete_pairs'
    complete = probe.qualify(9, [{'cpu': valid, 'cuda': valid}] * 5, 5)
    assert complete['status'] == 'passed'
    assert complete['radius'] == pytest.approx(.03112991)


@pytest.mark.parametrize('fault,status,complete', [
    ('late_resource', 'incomplete_pairs', 0), ('cpu_identity', 'incomplete_pairs', 0),
    ('distribution', 'distribution_failure', 1), ('missing_vram', 'passed', 1),
])
def test_cell_keeps_timings_only_for_valid_sampling_pairs(tmp_path, monkeypatch, fault, status, complete):
    fixtures = json.loads(probe.FIXTURES.read_text())
    fixtures['sampling'] = [[2, 1]]
    fixture_path = tmp_path / 'cases.json'
    fixture_path.write_text(json.dumps(fixtures))
    monkeypatch.setattr(probe, 'FIXTURES', fixture_path)

    def invoke_fixture(args, request, directory, arm, *, replay=False):
        if fault == 'late_resource' and arm == 'cuda' and not replay:
            return None, {'status': 'resource_refusal', 'arm': arm, 'replay': replay}
        module = 'qsim_avx512' if args.freeze else 'qsim_avx2'
        if fault == 'cpu_identity' and arm == 'cpu' and not args.freeze:
            module = 'qsim_basic'
        return np.zeros((request['shots'], 8), dtype=np.uint8), dict(
            status='passed', arm=arm, replay=replay, artifact_sha256='same', summary_sha256='same',
            proof=dict(native_sha256=None, native_module=module, device=dict(uuid='fake')), fresh_seconds=.1)

    monkeypatch.setattr(probe, 'invoke', invoke_fixture)
    reference = tmp_path / 'reference'
    config = dict(host_bytes=16 * 1000**3)
    assert probe.run(SimpleNamespace(freeze=True, receipt=reference, **config)) == 0
    if fault == 'distribution':
        monkeypatch.setattr(probe, 'qualify',
                            lambda *a, **kw: dict(status='distribution_failure', complete_pairs=1))
    screen = tmp_path / 'screen'
    assert probe.run(SimpleNamespace(freeze=False, receipt=screen, **config)) == int(status != 'passed')
    events = [json.loads(line) for line in (screen / 'receipt.jsonl').read_text().splitlines()]
    attempts = [r for r in events if r['kind'] == 'attempt']
    first = attempts.pop(0)
    assert first['arm'] == 'production'
    assert first['proof']['native_module'] == 'qsim_avx2'
    if fault == 'late_resource':
        assert [r['status'] for r in attempts] == [
            'passed', 'passed', 'resource_refusal',
        ]
    elif fault == 'cpu_identity':
        assert [r['status'] for r in attempts] == ['passed', 'process_identity']
    cell = next(r for r in events if r['kind'] == 'cell')
    assert cell['complete_pairs'] == complete
    assert cell['status'] == status
    if fault == 'missing_vram':
        assert cell['fresh_seconds']['cuda']['median'] == .1
        assert cell['vram_telemetry'] == {'measured_attempts': 0, 'total_attempts': 1, 'peak_bytes': None}
    else:
        assert 'fresh_seconds' not in cell


@pytest.mark.parametrize('fault,status', [
    ('valid', 'child_failed'), ('wrong', 'process_identity'), ('absent', 'child_failed'),
    ('constructor', 'worker_failed'), ('native_run', 'worker_failed'),
    ('constructor_exit', 'child_failed'),
])
def test_child_preserves_only_verified_diagnostics(tmp_path, monkeypatch, fault, status):
    child = tmp_path / 'failed_child.py'
    phase = fault.removesuffix('_exit')
    real_probe = probe.__file__
    monkeypatch.setenv('PYTHONPATH', str(Path(real_probe).resolve().parents[4]))
    child.write_text(f"""
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys

if {phase!r} in ('constructor', 'native_run'):
    import qsimcirq

    def fail(*args, **kwargs):
        raise RuntimeError('private exception text')

    if {phase!r} == 'constructor':
        qsimcirq.QSimSimulator = fail
    else:
        qsimcirq.QSimSimulator.run = fail
    runpy.run_path({real_probe!r}, run_name='__main__')
    sys.exit(int({fault!r}.endswith('_exit')))

if {fault!r} != 'absent':
    request = Path(sys.argv[sys.argv.index('--child-dir') + 1]) / 'request.json'
    print(json.dumps(dict(
        arm='cuda', pid=os.getpid() + ({fault!r} == 'wrong'),
        request_sha256=hashlib.sha256(request.read_bytes()).hexdigest(),
        diagnostic_type='RuntimeError', synchronized=False,
    )))
print('native shutdown message')
sys.exit(1)
""")
    monkeypatch.setattr(probe, '__file__', str(child))
    args = SimpleNamespace(case_id=2, host_bytes=16 * probe.GIB)
    arm = 'cpu' if phase in {'constructor', 'native_run'} else 'cuda'
    rows, attempt = probe.invoke(args, probe.request_for(2, 0), tmp_path / 'attempt', arm, replay=arm == 'cuda')
    assert rows is None
    assert attempt['status'] == status
    assert attempt['exit_code'] == (0 if status == 'worker_failed' else 1)
    if phase in {'valid', 'constructor', 'native_run'}:
        assert attempt['proof']['diagnostic_type'] == 'RuntimeError'
        assert attempt['proof']['pid'] == attempt['process_pid']
    else:
        assert 'proof' not in attempt
    if phase in {'constructor', 'native_run'}:
        assert attempt['worker_failure'] == 'execution_failed'
        assert attempt['proof']['diagnostic_phase'] == phase
        assert 'private exception text' not in json.dumps(attempt)
