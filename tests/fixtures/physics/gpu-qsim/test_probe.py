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


def test_wide_request_generation_and_scoped_width_guard():
    from qsim import qasm_adapter

    req6, idx6 = probe.wide_request_for(6, 0)
    assert req6['input_format'] == 'qasm2' and req6['operation'] == 'basis_probabilities'
    assert req6['bit_order'] == 'big' and len(req6['bitstrings']) == 64 and len(set(idx6)) == 64
    assert idx6[:3] == [0, (1 << 28) - 1, (1 << 27) | (1 << 24)]
    assert [int(b, 2) for b in req6['bitstrings']] == idx6

    req7, idx7 = probe.wide_request_for(7, 0)
    assert req7['input_format'] == 'qasm3' and req7['operation'] == 'basis_probabilities'
    assert req7['bit_order'] == 'little' and len(req7['bitstrings']) == 64 and len(set(idx7)) == 64
    assert idx7[:3] == [0, (1 << 30) - 1, (1 << 29) | (1 << 26)]
    assert [int(b[::-1], 2) for b in req7['bitstrings']] == idx7

    req10, idx10 = probe.wide_request_for(10, 0)
    assert req10['input_format'] == 'qasm2' and req10['operation'] == 'sample'
    assert req10['shots'] == 4096 and idx10 is None

    # Production qasm_adapter still rejects >26q; private _wide_preflight permits up to 30q and rejects 31q.
    with pytest.raises(ValueError, match='resource_limit'):
        qasm_adapter._preflight(req6['circuit'], 1)
    assert probe._wide_preflight(req6['circuit'], 1) == (28, 0)
    assert probe._wide_preflight(req7['circuit'], 1) == (30, 0)
    assert probe._wide_preflight(req10['circuit'], 4096) == (28, 28)
    with pytest.raises(ValueError, match='resource_limit'):
        probe._wide_preflight('OPENQASM 2.0; include "qelib1.inc"; qreg q[31];', 1)


def test_verify_wide_probabilities_pass_and_fail():
    bits = np.array(['00000000', '11111111', '10010000'])
    amps = np.array([0.0 + 0.0j, 0.0 + 0.0j, 1.0 + 0.0j], dtype=np.complex128)
    probs = np.abs(amps) ** 2
    cpu = {'bitstrings': bits, 'amplitudes': amps, 'probabilities': probs}

    near = {
        'bitstrings': bits,
        'amplitudes': amps + np.array([1e-6, 0.0, -1e-4]),
        'probabilities': probs + np.array([1e-6, 0.0, -1.5e-4]),
    }
    passed_random = probe.verify_wide_probabilities(cpu, near, 8, 'random')
    assert passed_random['passed'] and passed_random['amp_ok'] and passed_random['prob_ok']
    assert probe.verify_wide_probabilities(cpu, near, 8, 'control')['reason'] == 'control_probability'

    near_ctrl = {
        'bitstrings': bits,
        'amplitudes': amps + np.array([1e-6, 0.0, -1e-6]),
        'probabilities': probs + np.array([1e-6, 0.0, -1e-6]),
    }
    passed_ctrl = probe.verify_wide_probabilities(cpu, near_ctrl, 8, 'control')
    assert passed_ctrl['passed'] and passed_ctrl['control_ok']

    bad_amp = {'bitstrings': bits, 'amplitudes': amps + 5e-4, 'probabilities': probs}
    failed_amp = probe.verify_wide_probabilities(cpu, bad_amp, 8, 'random')
    assert not failed_amp['passed'] and failed_amp['reason'] == 'amplitude_tolerance'

    bad_prob = {'bitstrings': bits, 'amplitudes': amps, 'probabilities': probs + 5e-4}
    failed_prob = probe.verify_wide_probabilities(cpu, bad_prob, 8, 'random')
    assert not failed_prob['passed'] and failed_prob['reason'] == 'probability_tolerance'

    bad_bits = {'bitstrings': bits[::-1], 'amplitudes': amps, 'probabilities': probs}
    assert probe.verify_wide_probabilities(cpu, bad_bits, 8, 'random')['reason'] == 'bitstring_mismatch'


def test_verify_wide_sampling_hoeffding_28q():
    rng = np.random.default_rng(42)
    cpu = [rng.integers(0, 2, size=(4096, 28), dtype=np.uint8) for _ in range(5)]
    cuda = [rng.integers(0, 2, size=(4096, 28), dtype=np.uint8) for _ in range(5)]
    ok = probe.verify_wide_sampling(cpu, cuda, 28, 'random')
    assert ok['passed']
    assert ok['metric_count'] == 55
    assert ok['shots_per_arm'] == {'cpu': 20480, 'cuda': 20480}
    assert ok['radius'] == pytest.approx(0.0312517, abs=1e-4)

    biased = [np.ones((4096, 28), dtype=np.uint8) for _ in range(5)]
    bad = probe.verify_wide_sampling(cpu, biased, 28, 'random')
    assert not bad['passed'] and bad['reason'] == 'distribution_failure'

    bad_dtype = [arr.astype(np.int8) for arr in cpu]
    assert probe.verify_wide_sampling(bad_dtype, cuda, 28, 'random')['reason'] == 'invalid_sample_array'


def test_verify_wide_sampling_ghz_validates_support_and_analytic_balance():
    rng = np.random.default_rng(7)
    cpu_ok = [np.repeat(rng.integers(0, 2, size=(4096, 1), dtype=np.uint8), 28, axis=1) for _ in range(5)]
    cuda_ok = [np.repeat(rng.integers(0, 2, size=(4096, 1), dtype=np.uint8), 28, axis=1) for _ in range(5)]
    paired = probe.verify_wide_sampling(cpu_ok, cuda_ok, 28, 'ghz')
    assert paired['passed']
    assert 0.45 <= paired['intervals']['cpu'][0] <= paired['intervals']['cpu'][1] <= 0.55
    assert 0.45 <= paired['intervals']['cuda'][0] <= paired['intervals']['cuda'][1] <= 0.55

    cpu_only = probe.verify_wide_sampling(cpu_ok, None, 28, 'ghz')
    assert cpu_only['passed']

    zeros = [np.zeros((4096, 28), dtype=np.uint8) for _ in range(5)]
    both_zeros = probe.verify_wide_sampling(zeros, zeros, 28, 'ghz')
    assert not both_zeros['passed'] and both_zeros['reason'] == 'distribution_failure'

    cpu_zeros = probe.verify_wide_sampling(zeros, None, 28, 'ghz')
    assert not cpu_zeros['passed'] and cpu_zeros['reason'] == 'distribution_failure'

    bad_support = [np.zeros((4096, 28), dtype=np.uint8)]
    bad_support[0][0, 0] = 1
    assert probe.verify_wide_sampling(bad_support, None, 28, 'ghz')['reason'] == 'ghz_support_mismatch'


def test_paired_speedup_summary_bootstrap_and_criteria():
    fast = probe.paired_speedup_summary([20.0, 21.0, 20.5, 22.0, 20.2], [5.0, 5.1, 5.2, 5.3, 5.0])
    assert fast['median_speedup'] == pytest.approx(20.5 / 5.1)
    assert fast['meets_speed_criterion'] and fast['ci_low_clears_1_5x'] and fast['ci_low_clears_0_5s']
    assert fast['qualified']
    assert fast['speedup_ci95'][0] <= fast['median_speedup'] <= fast['speedup_ci95'][1]

    noisy = probe.paired_speedup_summary([2.0, 4.0, 4.0, 4.0, 4.0], [2.5, 2.5, 2.5, 2.5, 2.5])
    assert noisy['meets_speed_criterion']
    assert not noisy['ci_low_clears_1_5x']
    assert not noisy['qualified']

    slow = probe.paired_speedup_summary([6.0, 6.1, 6.2, 6.3, 6.4], [5.8, 5.9, 6.0, 6.1, 6.2])
    assert not slow['meets_speed_criterion'] and not slow['qualified']


@pytest.mark.parametrize('kernel_trace, expected_status', [
    (None, 'missing_device_proof'),
    ({'kind': 'CUPTI_CONCURRENT_KERNEL', 'status': 'unavailable', 'reason': 'OSError'}, 'missing_device_proof'),
    ({'kind': 'CUPTI_CONCURRENT_KERNEL', 'status': 'observed', 'context_id': 1,
      'dropped_records': 0, 'kernel_count': 0, 'sample_kernels': []}, 'missing_device_proof'),
    ({'kind': 'CUPTI_CONCURRENT_KERNEL', 'status': 'observed', 'context_id': 1,
      'dropped_records': 2, 'kernel_count': 5,
      'sample_kernels': [{'device': 0, 'context': 1, 'name': 'ApplyGateH', 'start': 10, 'end': 20}]},
     'missing_device_proof'),
    ({'kind': 'CUPTI_CONCURRENT_KERNEL', 'status': 'observed', 'context_id': 1,
      'dropped_records': 0, 'kernel_count': 5,
      'sample_kernels': [{'device': 0, 'context': 1, 'name': 'ApplyGateH', 'start': 10, 'end': 20}]},
     'passed'),
])
def test_wide_invoke_validates_cuda_replay_kernel_trace(tmp_path, monkeypatch, kernel_trace, expected_status):
    child = tmp_path / 'fake_wide_child.py'
    child.write_text(f"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import numpy as np

child_dir = Path(sys.argv[sys.argv.index('--child-dir') + 1])
request_bytes = (child_dir / 'request.json').read_bytes()
np.savez_compressed(
    child_dir / 'result.npz',
    bitstrings=np.asarray(['0000']),
    amplitudes=np.asarray([1.0 + 0.0j], dtype=np.complex128),
    probabilities=np.asarray([1.0], dtype=np.float64),
)
now = time.monotonic()
proof = dict(
    pid=os.getpid(),
    arm='cuda',
    request_sha256=hashlib.sha256(request_bytes).hexdigest(),
    status='ok',
    native_module={probe.CUDA_MODULE!r},
    native_sha256='0' * 64,
    synchronized=True,
    device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
    rss_peak_bytes=1024,
    solve_seconds=0.1,
    output_finished=now,
)
trace = {kernel_trace!r}
if trace is not None:
    proof['kernel_trace'] = trace
print(json.dumps(proof), flush=True)
""")
    monkeypatch.setattr(probe, '__file__', str(child))
    args = SimpleNamespace(cpu_threads=2, timeout=30, host_bytes=16 * probe.GIB, vram_lib=None)
    arrays, record = probe.wide_invoke(args, {'operation': 'basis_probabilities'}, tmp_path / 'replay', 'cuda', 6, 0, replay=True)
    assert record['status'] == expected_status
    assert (arrays is not None) == (expected_status == 'passed')


def _fake_prob_arrays(width=28):
    bits = np.array(['0' * width, '1' * width, '1001' + '0' * (width - 4)])
    amps = np.array([0.0 + 0.0j, 0.0 + 0.0j, 1.0 + 0.0j], dtype=np.complex128)
    probs = np.abs(amps) ** 2
    return {'bitstrings': bits, 'amplitudes': amps, 'probabilities': probs}


def _valid_kernel_trace():
    return {
        'kind': 'CUPTI_CONCURRENT_KERNEL',
        'status': 'observed',
        'context_id': 1,
        'dropped_records': 0,
        'kernel_count': 42,
        'sample_kernels': [{'device': 0, 'context': 1, 'name': 'ApplyGateH', 'start': 100, 'end': 250}],
    }


@pytest.mark.parametrize('replay_record, expected_exit, expected_status, expected_disposition', [
    ({'status': 'timeout', 'case': 6, 'trial': 0, 'arm': 'cuda', 'replay': True}, 1, 'failed', 'failed'),
    ({'status': 'missing_device_proof', 'case': 6, 'trial': 0, 'arm': 'cuda', 'replay': True,
      'proof': {'kernel_trace': {'kind': 'CUPTI_CONCURRENT_KERNEL', 'status': 'unavailable'}}},
     1, 'failed', 'failed'),
    ({'status': 'passed', 'case': 6, 'trial': 0, 'arm': 'cuda', 'replay': True,
      'proof': {'kernel_trace': {'kind': 'CUPTI_CONCURRENT_KERNEL', 'status': 'observed',
                                 'context_id': 1, 'dropped_records': 1, 'kernel_count': 10,
                                 'sample_kernels': [{'device': 0, 'context': 1, 'name': 'k', 'start': 1, 'end': 2}]}}},
     1, 'failed', 'failed'),
    ({'status': 'passed', 'case': 6, 'trial': 0, 'arm': 'cuda', 'replay': True,
      'proof': {'kernel_trace': _valid_kernel_trace()}},
     0, 'passed', 'promote_candidate'),
])
def test_run_wide_requires_valid_replay_kernel_proof(
    tmp_path, monkeypatch, replay_record, expected_exit, expected_status, expected_disposition,
):
    arrays = _fake_prob_arrays(28)

    def fake_wide_invoke(args, request, directory, arm, case_id, trial, *, replay=False):
        if replay:
            return (arrays if replay_record['status'] == 'passed' else None), dict(replay_record)
        fresh = 20.0 if arm == 'cpu' else 5.0
        return arrays, dict(
            case=case_id, trial=trial, arm=arm, replay=False, status='passed',
            fresh_seconds=fresh, rss_peak_bytes=1024,
            proof=dict(
                native_module=probe.CUDA_MODULE if arm == 'cuda' else 'qsimcirq.qsim_avx2',
                native_sha256='0' * 64,
                device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
                allocation_trace=dict(status='measured', peak_bytes=1024),
            ),
        )

    monkeypatch.setattr(probe, 'wide_invoke', fake_wide_invoke)
    receipt = tmp_path / 'wide-replay-gate'
    args = probe.build_parser().parse_args([
        '--wide', '--wide-cases', '6', '--trials', '5', '--cpu-threads', '8',
        '--gpu', '--timeout', '60', '--receipt', str(receipt),
    ])
    assert probe.run_wide(args) == expected_exit
    summary = json.loads((receipt / 'summary.json').read_text())
    assert summary['status'] == ('passed' if expected_exit == 0 else 'incomplete')
    cell = summary['cases']['6']
    assert cell['status'] == expected_status
    assert cell['disposition'] == expected_disposition
    assert cell['replay']['passed'] == (expected_exit == 0)


def test_run_wide_marks_uncertain_bootstrap_win_unqualified(tmp_path, monkeypatch):
    arrays = _fake_prob_arrays(28)
    cpu_times = [2.0, 4.0, 4.0, 4.0, 4.0]
    cuda_times = [2.5, 2.5, 2.5, 2.5, 2.5]

    def fake_wide_invoke(args, request, directory, arm, case_id, trial, *, replay=False):
        if replay:
            return arrays, dict(
                case=case_id, trial=trial, arm='cuda', replay=True, status='passed',
                proof=dict(kernel_trace=_valid_kernel_trace()),
            )
        fresh = cpu_times[trial] if arm == 'cpu' else cuda_times[trial]
        return arrays, dict(
            case=case_id, trial=trial, arm=arm, replay=False, status='passed',
            fresh_seconds=fresh, rss_peak_bytes=1024,
            proof=dict(
                native_module=probe.CUDA_MODULE if arm == 'cuda' else 'qsimcirq.qsim_avx2',
                native_sha256='0' * 64,
                device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
                allocation_trace=dict(status='measured', peak_bytes=1024),
            ),
        )

    monkeypatch.setattr(probe, 'wide_invoke', fake_wide_invoke)
    receipt = tmp_path / 'wide-uncertain'
    args = probe.build_parser().parse_args([
        '--wide', '--wide-cases', '6', '--trials', '5', '--cpu-threads', '8',
        '--gpu', '--timeout', '60', '--receipt', str(receipt),
    ])
    assert probe.run_wide(args) == 0
    summary = json.loads((receipt / 'summary.json').read_text())
    cell = summary['cases']['6']
    assert cell['status'] == 'passed'
    assert cell['speedup']['meets_speed_criterion'] is True
    assert cell['speedup']['ci_low_clears_1_5x'] is False
    assert cell['speedup']['qualified'] is False
    assert cell['disposition'] == 'unqualified_uncertain'


def test_run_wide_refuses_nvml_fallback_peak_over_vram_envelope(tmp_path, monkeypatch):
    arrays = _fake_prob_arrays(28)

    def fake_wide_invoke(args, request, directory, arm, case_id, trial, *, replay=False):
        if replay:
            return arrays, dict(
                case=case_id, trial=trial, arm='cuda', replay=True, status='passed',
                nvml_peak_used_bytes=2 * 1024**3,
                proof=dict(
                    device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
                    kernel_trace=_valid_kernel_trace(),
                ),
            )
        fresh = 20.0 if arm == 'cpu' else 5.0
        rec = dict(
            case=case_id, trial=trial, arm=arm, replay=False, status='passed',
            fresh_seconds=fresh, rss_peak_bytes=1024,
            proof=dict(
                native_module=probe.CUDA_MODULE if arm == 'cuda' else 'qsimcirq.qsim_avx2',
                native_sha256='0' * 64,
                device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
                allocation_trace=dict(status='unavailable', reason='missing_vram_lib'),
            ),
        )
        if arm == 'cuda':
            rec['nvml_peak_used_bytes'] = 13 * 1024**3
        return arrays, rec

    monkeypatch.setattr(probe, 'wide_invoke', fake_wide_invoke)
    receipt = tmp_path / 'wide-nvml-over-budget'
    args = probe.build_parser().parse_args([
        '--wide', '--wide-cases', '6', '--trials', '5', '--cpu-threads', '8',
        '--gpu', '--timeout', '60', '--receipt', str(receipt),
    ])
    assert probe.run_wide(args) == 1
    summary = json.loads((receipt / 'summary.json').read_text())
    assert summary['status'] == 'incomplete'
    cell = summary['cases']['6']
    assert cell['peak_vram_bytes']['cupti_allocation_peak'] is None
    assert cell['peak_vram_bytes']['nvml_sampled_peak'] == 13 * 1024**3
    assert cell['peak_vram_bytes']['within_envelope'] is False
    assert cell['status'] == 'resource_refusal'
    assert cell['disposition'] == 'resource_refusal'


def test_wide_invoke_refuses_nvml_fallback_peak_over_vram_envelope(tmp_path, monkeypatch):
    child = tmp_path / 'fake_wide_child_nvml.py'
    child.write_text(f"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import numpy as np

child_dir = Path(sys.argv[sys.argv.index('--child-dir') + 1])
request_bytes = (child_dir / 'request.json').read_bytes()
telemetry_log = child_dir / 'telemetry.csv'
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline and (not telemetry_log.is_file() or telemetry_log.stat().st_size == 0):
    time.sleep(0.01)
np.savez_compressed(
    child_dir / 'result.npz',
    bitstrings=np.asarray(['0000']),
    amplitudes=np.asarray([1.0 + 0.0j], dtype=np.complex128),
    probabilities=np.asarray([1.0], dtype=np.float64),
)
now = time.monotonic()
proof = dict(
    pid=os.getpid(),
    arm='cuda',
    request_sha256=hashlib.sha256(request_bytes).hexdigest(),
    status='ok',
    native_module={probe.CUDA_MODULE!r},
    native_sha256='0' * 64,
    synchronized=True,
    device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
    allocation_trace=dict(status='unavailable'),
    rss_peak_bytes=1024,
    solve_seconds=0.1,
    output_finished=now,
)
print(json.dumps(proof), flush=True)
""")
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    fake_smi = fake_bin / 'nvidia-smi'
    fake_smi.write_text('#!/bin/sh\necho "13312, 95"\n')
    fake_smi.chmod(0o755)
    monkeypatch.setenv('PATH', str(fake_bin), prepend=probe.os.pathsep)
    monkeypatch.setattr(probe, '__file__', str(child))
    args = SimpleNamespace(cpu_threads=2, timeout=30, host_bytes=16 * probe.GIB, vram_lib=None)
    arrays, record = probe.wide_invoke(
        args, {'operation': 'basis_probabilities'}, tmp_path / 'attempt', 'cuda', 6, 0,
    )
    assert arrays is None
    assert record['nvml_peak_used_bytes'] == 13312 * 1024**2
    assert record['status'] == 'resource_refusal'


def test_run_wide_fails_when_timed_cuda_lacks_all_vram_telemetry(tmp_path, monkeypatch):
    arrays = _fake_prob_arrays(28)

    def fake_wide_invoke(args, request, directory, arm, case_id, trial, *, replay=False):
        if replay:
            return arrays, dict(
                case=case_id, trial=trial, arm='cuda', replay=True, status='passed',
                proof=dict(
                    device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
                    kernel_trace=_valid_kernel_trace(),
                ),
            )
        fresh = 20.0 if arm == 'cpu' else 5.0
        return arrays, dict(
            case=case_id, trial=trial, arm=arm, replay=False, status='passed',
            fresh_seconds=fresh, rss_peak_bytes=1024,
            nvml_peak_used_bytes=None,
            proof=dict(
                native_module=probe.CUDA_MODULE if arm == 'cuda' else 'qsimcirq.qsim_avx2',
                native_sha256='0' * 64,
                device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
                allocation_trace=dict(status='unavailable', reason='missing_vram_lib'),
            ),
        )

    monkeypatch.setattr(probe, 'wide_invoke', fake_wide_invoke)
    receipt = tmp_path / 'wide-missing-vram'
    args = probe.build_parser().parse_args([
        '--wide', '--wide-cases', '6', '--trials', '5', '--cpu-threads', '8',
        '--gpu', '--timeout', '60', '--receipt', str(receipt),
    ])
    assert probe.run_wide(args) == 1
    summary = json.loads((receipt / 'summary.json').read_text())
    assert summary['status'] == 'incomplete'
    cell = summary['cases']['6']
    assert cell['peak_vram_bytes']['cupti_allocation_peak'] is None
    assert cell['peak_vram_bytes']['nvml_sampled_peak'] is None
    assert cell['peak_vram_bytes']['measured_pairs'] == 0
    assert cell['peak_vram_bytes']['within_envelope'] is False
    assert cell['status'] == 'failed'
    assert cell['disposition'] == 'failed'


def test_wide_invoke_requires_vram_telemetry_on_timed_cuda(tmp_path, monkeypatch):
    child = tmp_path / 'fake_wide_child_no_vram.py'
    child.write_text(f"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import numpy as np

child_dir = Path(sys.argv[sys.argv.index('--child-dir') + 1])
request_bytes = (child_dir / 'request.json').read_bytes()
np.savez_compressed(
    child_dir / 'result.npz',
    bitstrings=np.asarray(['0000']),
    amplitudes=np.asarray([1.0 + 0.0j], dtype=np.complex128),
    probabilities=np.asarray([1.0], dtype=np.float64),
)
now = time.monotonic()
proof = dict(
    pid=os.getpid(),
    arm='cuda',
    request_sha256=hashlib.sha256(request_bytes).hexdigest(),
    status='ok',
    native_module={probe.CUDA_MODULE!r},
    native_sha256='0' * 64,
    synchronized=True,
    device=dict(name='Fake GPU', ordinal=0, total_bytes=16 * 1024**3),
    allocation_trace=dict(status='unavailable'),
    rss_peak_bytes=1024,
    solve_seconds=0.1,
    output_finished=now,
)
print(json.dumps(proof), flush=True)
""")
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    fake_smi = fake_bin / 'nvidia-smi'
    fake_smi.write_text('#!/bin/sh\nexit 1\n')
    fake_smi.chmod(0o755)
    monkeypatch.setenv('PATH', str(fake_bin), prepend=probe.os.pathsep)
    monkeypatch.setattr(probe, '__file__', str(child))
    args = SimpleNamespace(cpu_threads=2, timeout=30, host_bytes=16 * probe.GIB, vram_lib=None)
    arrays, record = probe.wide_invoke(
        args, {'operation': 'basis_probabilities'}, tmp_path / 'attempt', 'cuda', 6, 0,
    )
    assert arrays is None
    assert record['status'] == 'missing_device_proof'


def test_wide_child_cuda_does_not_set_rlimit_as(tmp_path, monkeypatch, capsys):
    (tmp_path / 'request.json').write_text('{}')
    configure = Mock()
    monkeypatch.setattr(probe.resource, 'setrlimit', configure)
    monkeypatch.setattr(probe.resource, 'getrlimit', Mock(side_effect=lambda limit: {
        probe.resource.RLIMIT_AS: (probe.resource.RLIM_INFINITY,) * 2,
        probe.resource.RLIMIT_FSIZE: (probe.MAX_FILE,) * 2,
    }.get(limit, (0, 0))))
    monkeypatch.setattr(probe, 'cuda_memory_snapshot', Mock(return_value={'status': 'observed', 'free_bytes': 1}))
    monkeypatch.setattr(probe, '_init_wide_cuda', Mock(side_effect=ValueError('unsupported_runtime')))

    probe.wide_child(SimpleNamespace(
        wide_child='cuda', child_dir=tmp_path, case_id=6, trial=0,
        cpu_threads=8, replay=False, vram_lib=None,
    ))
    assert configure.call_args_list == [
        ((probe.resource.RLIMIT_FSIZE, (probe.MAX_FILE,) * 2),),
        ((probe.resource.RLIMIT_CORE, (0, 0)),),
    ]
    proof = json.loads(capsys.readouterr().out)
    assert proof['address_limit_bytes'] is None
    assert proof['failure'] == 'unsupported_runtime'


def test_run_wide_cpu_only_smoke_controls(tmp_path):
    receipt = tmp_path / 'wide-smoke'
    args = probe.build_parser().parse_args([
        '--wide', '--wide-cases', '0,2', '--trials', '1', '--cpu-threads', '2',
        '--cpu-only', '--timeout', '60', '--receipt', str(receipt),
    ])
    assert probe.run_wide(args) == 0
    summary = json.loads((receipt / 'summary.json').read_text())
    assert summary['status'] == 'passed'
    assert summary['cases']['0']['status'] == 'passed'
    assert summary['cases']['0']['disposition'] == 'cpu_only_verified'
    assert summary['cases']['2']['status'] == 'passed'
    assert summary['cases']['2']['sampling_verification']['passed']
    events = [json.loads(line) for line in (receipt / 'receipt.jsonl').read_text().splitlines()]
    attempts = {e['case']: e for e in events if e['kind'] == 'attempt'}
    assert attempts[0]['proof']['options'] == {'f': 4, 't': 2, 'g': False, 'gmode': 0}
    assert attempts[2]['proof']['options'] == {'f': 2, 't': 2, 'g': False, 'gmode': 0}

