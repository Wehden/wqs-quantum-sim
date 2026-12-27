"""Private worker-path qsim sampling screen."""
import argparse
import base64
import ctypes
from collections import Counter
import importlib.metadata
import importlib.util
import io
import hashlib
import json
import math
import os
from pathlib import Path
import random
import resource
import signal
import statistics
import subprocess
import sys
from unittest.mock import patch
import zipfile
import time

FIXTURES = Path(__file__).with_name('cases.json')
GIB = 1024**3


def request_for(index, trial):
    from qsim.models import Submission

    fixtures = json.loads(FIXTURES.read_text())
    fmt, width, depth, operation, shots, kind = fixtures['screen'][index]
    rng = random.Random(fixtures['circuit_seed'] + width + depth)
    if fmt == 'qasm2':
        header = f'OPENQASM 2.0; include "qelib1.inc"; qreg q[{width}];'
        if shots:
            header += f'creg c[{width}];'
    else:
        header = f'OPENQASM 3.0; include "stdgates.inc"; qubit[{width}] q;'
        if shots:
            header += f'bit[{width}] c;'
    if kind == 'control':
        gates = ['x q[0];', 'x q[3];']
    elif kind == 'ghz':
        gates = ['h q[0];', *(f'cx q[{i}],q[{i+1}];' for i in range(width-1))]
    else:
        gates = []
        for layer in range(depth):
            for q in range(width):
                theta = rng.uniform(-2.8, 2.8)
                name = ('rx', 'ry', 'rz')[(layer+q) % 3]
                gates.append(f'{name}({theta:.14g}) q[{q}];')
            for q in range(layer % 2, width-1, 2):
                gates.append(f'cx q[{q}],q[{q+1}];')
    if shots:
        gates.append('measure q -> c;' if fmt == 'qasm2' else 'c = measure q;')
    if operation != 'sample' or width > 26:
        raise ValueError('case outside the sampling screen')
    return Submission(
        engine='qsim', input_format=fmt, operation=operation, shots=shots,
        circuit=header + ''.join(gates), seed=fixtures['measurement_seed'] + 100 * index + trial,
    ).model_dump()


CPU_MODULES = {'qsimcirq.qsim_basic', 'qsimcirq.qsim_sse', 'qsimcirq.qsim_avx2', 'qsimcirq.qsim_avx512'}
CUDA_MODULE = 'qsimcirq.qsim_cuda'
MAX_FILE = 12 * 1024**2


def verify_simulator(simulator, arm):
    gpu = arm == 'cuda'
    expected = {'f': 2, 't': 1 if gpu else 2, 'g': gpu, 'gmode': 0}
    options = {key: simulator.qsim_options.get(key) for key in expected}
    if options != expected:
        raise ValueError('simulator_options')
    native = simulator._sim_module
    if native.__name__ not in ({CUDA_MODULE} if gpu else CPU_MODULES):
        raise ValueError('native_backend')
    return dict(options=options, native_module=native.__name__,
                native_sha256=hashlib.sha256(Path(native.__file__).read_bytes()).hexdigest())


def cuda_call(proof, function, *args):
    record = {'call': function.__name__}
    proof.setdefault('cuda_calls', []).append(record)
    try:
        response = function(*args)
    except Exception as error:
        record['error_type'] = type(error).__name__
        raise
    record['status'] = int(response[0])
    if record['status']:
        proof['cuda_status'] = record['status']
        raise ValueError('unsupported_runtime')
    return response[1:]


def synchronize_device(driver, checked, device):
    active_device, = checked(driver.cuCtxGetDevice)
    # The Python bindings return distinct handle objects for the same device.
    if int(active_device) != int(device):
        raise ValueError('unsupported_runtime')
    checked(driver.cuCtxSynchronize)


def cuda_memory_snapshot():
    """Read the single visible GPU through NVML, even if CUDA setup failed."""
    snapshot = dict(source='nvidia-smi', observed_at=time.time(), status='unavailable')
    try:
        result = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.free,memory.total', '--format=csv,noheader,nounits'],
            capture_output=True, text=True, check=True)
        lines = result.stdout.strip().splitlines()
        if len(lines) != 1:
            snapshot['status'] = 'ambiguous_devices'
            return snapshot
        free, total = (int(value) for value in lines[0].split(','))
        if 0 <= free <= total and total > 0:
            snapshot.update(status='observed', free_bytes=free * 1024**2, total_bytes=total * 1024**2)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return snapshot


def start_kernel_trace(*, sample_only=True):
    from cupti import cupti

    kernels = []
    kind = cupti.ActivityKind.CONCURRENT_KERNEL

    def completed(activities):
        for activity in activities:
            if activity.kind == kind and (not sample_only or 'SampleKernel' in activity.name):
                kernels.append(dict(name=activity.name, device=activity.device_id,
                                    context=activity.context_id, stream=activity.stream_id,
                                    start=activity.start,
                                    end=activity.end))

    cupti.activity_register_callbacks(lambda: (8 * 1024**2, 0), completed)
    cupti.activity_enable(kind)
    return cupti, kind, kernels


def initialize_cuda(proof):
    from cuda.bindings import driver

    def checked(function, *args):
        return cuda_call(proof, function, *args)

    checked(driver.cuInit, 0)
    if checked(driver.cuDeviceGetCount) != (1,):
        raise ValueError('unsupported_runtime')
    device, = checked(driver.cuDeviceGet, 0)
    name, = checked(driver.cuDeviceGetName, 128, device)
    uuid, = checked(driver.cuDeviceGetUuid, device)
    total, = checked(driver.cuDeviceTotalMem, device)
    driver_version, = checked(driver.cuDriverGetVersion)
    major, = checked(driver.cuDeviceGetAttribute,
        driver.CUdevice_attribute.CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR, device)
    minor, = checked(driver.cuDeviceGetAttribute,
        driver.CUdevice_attribute.CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR, device)
    proof['device'] = dict(name=name.rstrip(b'\x00').decode(), ordinal=0,
                           uuid=bytes(uuid.bytes).hex(), total_bytes=total,
                           driver_api_version=driver_version, compute_capability=f'{major}.{minor}')
    return driver, device, checked


def child(args):
    gpu = args.child == 'cuda'
    if not gpu:
        limit = (3 if args.child == 'production' else 12) * GIB
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    source, output = args.child_dir / 'request.json', args.child_dir / 'result.json'
    address_limit = resource.getrlimit(resource.RLIMIT_AS)[0]
    proof = dict(pid=os.getpid(), arm=args.child,
                 address_limit_bytes=None if address_limit == resource.RLIM_INFINITY else address_limit,
                 file_limit_bytes=resource.getrlimit(resource.RLIMIT_FSIZE)[0],
                 request_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    try:
        if gpu:
            proof['memory_rlimits_bytes'] = {
                name: [None if value == resource.RLIM_INFINITY else value
                       for value in resource.getrlimit(getattr(resource, 'RLIMIT_' + name))]
                for name in ('AS', 'DATA', 'RSS', 'MEMLOCK')
            }
            try:
                maximum = Path('/sys/fs/cgroup/memory.max').read_text().strip()
                proof['container_memory_max_bytes'] = None if maximum == 'max' else int(maximum)
            except (OSError, ValueError):
                pass
            if args.replay:
                proof['vram_snapshot_before'] = cuda_memory_snapshot()
        if gpu and args.replay:
            cupti, kind, kernels = start_kernel_trace()
        elif gpu:
            trace = None
            allocation = dict(kind='CUPTI_MEMORY2', status='unavailable', enabled=False,
                              coverage='process CUDA device and array allocations',
                              peak_bytes=None, dropped_records=None)
            proof['allocation_trace'] = allocation
            try:
                from qsim.qsim_cuda_canary import finish_vram_trace, start_vram_trace

                trace = start_vram_trace()
            except (ImportError, OSError, AttributeError, RuntimeError, ValueError) as error:
                allocation.update(reason='start_error', error_type=type(error).__name__)
            else:
                if trace is None:
                    allocation['reason'] = 'start_unavailable'
                else:
                    allocation.update(status='incomplete', enabled=True)

        if gpu:
            driver, device, checked = initialize_cuda(proof)

        from qsim.worker import simulate, simulate_qasm_sample
        imported = time.monotonic()
        if args.child == 'production':
            simulate(source, output)
            finished = time.monotonic()
            import qsimcirq

            native = qsimcirq.qsim
            proof.update(native_module=native.__name__,
                         native_sha256=hashlib.sha256(Path(native.__file__).read_bytes()).hexdigest())
        else:
            import qsimcirq

            constructor = qsimcirq.QSimSimulator
            request = json.loads(source.read_text())

            def make_simulator(*, seed, qsim_options):
                try:
                    expected = {'f': 2, 't': 2, 'g': False, 'gmode': 0}
                    options = qsim_options.as_dict()
                    if seed != request['seed'] or any(options.get(k) != v for k, v in expected.items()):
                        raise ValueError('simulator_options')
                    if gpu:
                        qsim_options.use_gpu = True
                        qsim_options.gpu_mode = 0
                        qsim_options.cpu_threads = 1
                    simulator = constructor(seed=seed, qsim_options=qsim_options)
                    proof.update(verify_simulator(simulator, args.child))
                except Exception as error:
                    proof.update(diagnostic_phase='constructor', diagnostic_type=type(error).__name__)
                    if str(error) in {'simulator_options', 'native_backend'}:
                        proof['failure'] = str(error)
                    raise
                native_run = simulator.run

                def run_sample(*call_args, **kwargs):
                    phase = 'native_run'
                    try:
                        sample = native_run(*call_args, **kwargs)
                        if gpu:
                            phase = 'cuda_synchronize'
                            synchronize_device(driver, checked, device)
                            if args.replay:
                                context, = checked(driver.cuCtxGetCurrent)
                                proof['trace_context'] = int(context)
                            proof['synchronized'] = True
                    except Exception as error:
                        proof.update(diagnostic_phase=phase, diagnostic_type=type(error).__name__)
                        if phase == 'cuda_synchronize':
                            proof['failure'] = 'unsupported_runtime'
                        raise
                    return sample

                simulator.run = run_sample
                return simulator

            with patch.object(qsimcirq, 'QSimSimulator', make_simulator):
                simulate_qasm_sample(request, output)
            finished = time.monotonic()

        proof.update(output_finished=finished, worker_imported=imported,
                     rss_peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
        if gpu and args.replay:
            context = proof.pop('trace_context', None)
            try:
                if json.loads(output.read_bytes()).get('status') == 'SUCCEEDED' and context:
                    context_id = cupti.get_context_id(context)
                    cupti.activity_flush_all(1)
                    dropped = ctypes.c_size_t()
                    cupti.activity_get_num_dropped_records(0, 0, ctypes.addressof(dropped))
                    total_dropped = dropped.value
                    for stream in {k['stream'] for k in kernels if k['context'] == context_id}:
                        dropped.value = 0
                        cupti.activity_get_num_dropped_records(context, stream, ctypes.addressof(dropped))
                        total_dropped += dropped.value
                    proof['kernel_trace'] = dict(kind='CUPTI_CONCURRENT_KERNEL', context_id=context_id,
                                                 dropped_records=total_dropped, sample_kernels=kernels)
            finally:
                cupti.activity_disable(kind)
        elif gpu and trace is not None:
            try:
                peak = finish_vram_trace(trace)
            except (OSError, AttributeError, RuntimeError, ValueError) as error:
                allocation.update(reason='finish_error', error_type=type(error).__name__)
            else:
                if peak is None:
                    allocation['reason'] = 'no_usable_peak'
                else:
                    allocation.update(status='measured', peak_bytes=peak, dropped_records=0)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        proof.setdefault('diagnostic_type', type(error).__name__)
        proof['failure'] = 'unsupported_runtime' if str(error) == 'unsupported_runtime' else (
                'missing_device_proof' if gpu and args.replay else 'unsupported_runtime')
    except Exception as error:
        proof.setdefault('diagnostic_type', type(error).__name__)
        raise
    finally:
        if gpu and (proof.get('failure') or proof.get('diagnostic_type')):
            proof['vram_snapshot_after_failure'] = cuda_memory_snapshot()
        print(json.dumps(proof, sort_keys=True, allow_nan=False), flush=True)


def audit(path, request, case_id, *, failure_only=False):
    import numpy as np

    if not path.is_file() or not 0 < path.stat().st_size <= MAX_FILE:
        raise ValueError('invalid_output')
    payload = json.loads(path.read_bytes())
    if isinstance(payload, dict) and set(payload) == {'status', 'error'} and payload['status'] == 'FAILED':
        category, _, _ = str(payload['error']).partition(':')
        if category in {'invalid_circuit', 'unsupported_feature', 'invalid_binding',
                        'resource_limit', 'execution_failed'}:
            raise ValueError('worker_failed', category)
    if failure_only:
        return None, {}
    if set(payload) != {'status', 'summary', 'artifact'} or payload['status'] != 'SUCCEEDED':
        raise ValueError('invalid_output')
    summary = payload['summary']
    width = json.loads(FIXTURES.read_text())['screen'][case_id][1]
    expected = dict(result_schema='qasm-samples/1', operation='sample',
                    input_format=request['input_format'], shots=request['shots'], seed=request['seed'],
                    qubits=width, registers=[dict(name='c', size=width, offset=0)],
                    engine='qsim ' + importlib.metadata.version('qsimcirq'),
                    importer='cirq ' + importlib.metadata.version('cirq-core'))
    if (len(json.dumps(summary, allow_nan=False).encode()) > 2 * 1024**2
            or any(summary.get(k) != v for k, v in expected.items())):
        raise ValueError('invalid_output')
    artifact = base64.b64decode(payload['artifact'], validate=True)
    with np.load(io.BytesIO(artifact), allow_pickle=False) as archive:
        if archive.files != ['classical_memory']:
            raise ValueError('invalid_output')
        rows = archive['classical_memory']
    if rows.dtype != np.uint8 or rows.shape != (request['shots'], width) or (rows > 1).any():
        raise ValueError('invalid_output')
    keys = Counter(''.join(map(str, row)) for row in rows)
    counts = dict(sorted(keys.items(), key=lambda item: (-item[1], item[0]))[:256])
    actual = dict(counts=counts, counts_truncated=len(keys) > 256, preview=rows[:20].tolist(),
                  preview_truncated=len(rows) > 20)
    if any(summary.get(k) != v for k, v in actual.items()):
        raise ValueError('invalid_output')
    if case_id == 2 and list(keys) != ['10010000']:
        raise ValueError('distribution_failure')
    if case_id == 3 and keys.keys() - {'00000000', '11111111'}:
        raise ValueError('distribution_failure')
    stages = {key: summary.pop(key, None) for key in
              ('compile_seconds', 'execution_seconds', 'elapsed_seconds')}
    if any(type(value) not in (float, int) or not math.isfinite(value) or value < 0
           for value in stages.values()):
        raise ValueError('invalid_output')
    if stages['compile_seconds'] + stages['execution_seconds'] > stages['elapsed_seconds'] + 2e-6:
        raise ValueError('invalid_output')
    stable = json.dumps(summary, sort_keys=True, separators=(',', ':')).encode()
    return rows, dict(summary_sha256=hashlib.sha256(stable).hexdigest(),
                      artifact_sha256=hashlib.sha256(artifact).hexdigest(),
                      output_bytes=path.stat().st_size, stages=stages)


def verify_attempt(proof, arm, host_bytes, *, replay=False):
    if proof.get('failure'):
        raise ValueError(proof['failure'])
    limit = (3 if arm == 'production' else 12) * GIB
    if ((arm != 'cuda' and proof.get('address_limit_bytes') != limit)
            or proof.get('file_limit_bytes') != MAX_FILE):
        raise ValueError('resource_refusal')
    if not 0 < proof.get('rss_peak_bytes', 0) <= host_bytes * .75:
        raise ValueError('resource_refusal')
    if arm != 'cuda':
        if (arm == 'cpu' and proof.get('options') != {'f': 2, 'g': False, 'gmode': 0, 't': 2}
                or proof.get('native_module') not in CPU_MODULES):
            raise ValueError('native_backend')
        return
    if (proof.get('native_module') != CUDA_MODULE or not proof.get('synchronized')
            or proof.get('options') != {'f': 2, 'g': True, 'gmode': 0, 't': 1}):
        raise ValueError('native_backend')
    device = proof.get('device', {})
    if not device.get('uuid') or device.get('total_bytes', 0) <= 0 or device.get('ordinal') != 0:
        raise ValueError('missing_device_proof')
    if replay:
        trace = proof.get('kernel_trace', {})
        kernels = trace.get('sample_kernels', [])
        context_id = trace.get('context_id')
        if (trace.get('kind') != 'CUPTI_CONCURRENT_KERNEL' or trace.get('dropped_records') != 0 or not kernels
                or type(context_id) is not int or context_id <= 0
                or any(k['device'] != device['ordinal'] or k['context'] != context_id
                       or 'SampleKernel' not in k.get('name', '')
                       or not 0 < k['start'] < k['end'] for k in kernels)):
            raise ValueError('missing_device_proof')
    else:
        trace = proof.get('allocation_trace', {})
        peak = trace.get('peak_bytes')
        if (trace.get('kind') == 'CUPTI_MEMORY2' and trace.get('enabled')
                and trace.get('dropped_records') == 0 and type(peak) is int
                and peak > device['total_bytes'] * .75):
            raise ValueError('resource_refusal')


def qualify(case_id, pairs, expected, *, reference=False):
    import numpy as np

    arms = ('cpu',) if reference else ('cpu', 'cuda')
    if len(pairs) != expected or any(set(trial) != set(arms) for trial in pairs):
        return dict(status='incomplete_pairs', complete_pairs=len(pairs), planned_pairs=expected)
    pools = {arm: np.concatenate([pair[arm] for pair in pairs]) for arm in arms}
    planned_shots = expected * json.loads(FIXTURES.read_text())['screen'][case_id][4]
    if any(len(rows) != planned_shots for rows in pools.values()):
        return dict(status='incomplete_pairs', complete_pairs=len(pairs), planned_pairs=expected)
    result = dict(status='passed', complete_pairs=len(pairs),
                  shots_per_arm={arm: len(rows) for arm, rows in pools.items()})
    if case_id == 3:
        radius = math.sqrt(math.log(4 / .01) / (2 * len(pools['cpu'])))
        rates = {arm: float(rows[:, 0].mean()) for arm, rows in pools.items()}
        result.update(rates=rates, radius=radius,
                      intervals={arm: [p-radius, p+radius] for arm, p in rates.items()})
        if any(low < .45 or high > .55 for low, high in result['intervals'].values()):
            result['status'] = 'distribution_failure'
    if case_id == 9 and not reference:
        metrics = [np.concatenate([rows.mean(axis=0), (rows[:, :-1] ^ rows[:, 1:]).mean(axis=0)])
                   for rows in pools.values()]
        delta = float(np.max(np.abs(metrics[0] - metrics[1])))
        radius = math.sqrt(math.log(4 * 51 / .01) / 2) * sum(1/math.sqrt(a.shape[0]) for a in pools.values())
        result.update(cpu_metrics=metrics[0].tolist(), cuda_metrics=metrics[1].tolist(),
                      max_abs_delta=delta, radius=radius)
        if delta + radius > .05:
            result['status'] = 'distribution_failure'
    return result


def invoke(args, request, directory, arm, *, replay=False):
    import numpy as np

    request_data = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
    request_hash = hashlib.sha256(request_data).hexdigest()
    directory.mkdir(mode=0o700, parents=True)
    (directory / 'request.json').write_bytes(request_data)
    record = dict(arm=arm, replay=replay, request_sha256=request_hash)
    rows = None
    env = {key: os.environ[key] for key in ('PATH', 'LD_LIBRARY_PATH', 'PYTHONPATH',
                                             'CUDA_VISIBLE_DEVICES', 'NVIDIA_VISIBLE_DEVICES')
           if key in os.environ}
    env.update(HOME=str(directory), TMPDIR=str(directory), PYTHONHASHSEED='0',
               OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
    command = [sys.executable, __file__, '--child', arm, '--child-dir', str(directory)]
    if replay:
        command.append('--replay')
    try:
        with (directory / 'stdout.jsonl').open('w') as stdout, (directory / 'stderr.log').open('w') as stderr:
            start = time.monotonic()
            with subprocess.Popen(command, env=env, stdout=stdout, stderr=stderr, cwd=Path.cwd()) as process:
                pid = process.pid
                code = process.wait()
        record.update(exit_code=code, process_pid=pid, process_seconds=time.monotonic()-start)
        lines = (directory / 'stdout.jsonl').read_text(errors='replace').splitlines()
        for line in reversed(lines):
            try:
                proof = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(proof, dict) or not {'pid', 'arm', 'request_sha256'} <= proof.keys():
                continue
            if (type(proof.get('pid')) is not int or proof['pid'] != pid
                    or proof.get('arm') != arm or proof.get('request_sha256') != request_hash):
                raise ValueError('process_identity')
            record['proof'] = proof
            break
        if 'proof' in record:
            try:
                rows, details = audit(directory / 'result.json', request, args.case_id,
                                      failure_only=bool(code))
            except ValueError as error:
                if len(error.args) == 2 and error.args[0] == 'worker_failed':
                    record['worker_failure'] = error.args[1]
                    if error.args[1] == 'resource_limit':
                        raise ValueError('resource_refusal') from error
                    if not code:
                        raise ValueError(proof.get('failure', 'worker_failed')) from error
                elif not code:
                    verify_attempt(proof, arm, args.host_bytes, replay=replay)
                    raise
        if code:
            raise ValueError('resource_refusal' if code == -signal.SIGXFSZ else 'child_failed')
        if 'proof' not in record:
            raise ValueError('invalid_output')
        verify_attempt(proof, arm, args.host_bytes, replay=replay)
        if not start <= proof['worker_imported'] <= proof['output_finished'] <= time.monotonic():
            raise ValueError('process_identity')
        record.update(status='passed', **details)
        if not replay:
            record.update(fresh_seconds=proof['output_finished'] - start,
                          worker_imported_seconds=proof['worker_imported'] - start)
        if args.case_id in (2, 3):
            record['all_one_rate'] = float(np.all(rows == 1, axis=1).mean())
        else:
            record['marginals'] = rows.mean(axis=0).tolist()
            record['adjacent_xor'] = (rows[:, :-1] ^ rows[:, 1:]).mean(axis=0).tolist()
    except (OSError, ValueError, IndexError, TypeError, KeyError, EOFError, zipfile.BadZipFile) as error:
        category = str(error)
        record['status'] = category if category in {
            'resource_refusal', 'invalid_output', 'distribution_failure', 'unsupported_runtime',
            'missing_device_proof', 'native_backend', 'simulator_options',
            'process_identity', 'child_failed', 'worker_failed',
        } else 'invalid_output'
    return rows if record['status'] == 'passed' else None, record


def run(args):
    from qsim import models, worker, qasm_adapter

    fixtures = json.loads(FIXTURES.read_text())
    root = args.receipt.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = (root / 'receipt.jsonl').open('x', buffering=1)

    def emit(kind, **record):
        with_record = dict(kind=kind, **record)
        data = json.dumps(with_record, allow_nan=False, sort_keys=True)
        print(data, file=receipt, flush=True)
        # Private files keep process/device identities and complete output hashes.
        print(json.dumps({k: v for k, v in with_record.items()
                          if k in {'kind', 'case', 'trial', 'arm', 'status', 'replay'}}, sort_keys=True), flush=True)

    order_rng = random.Random(fixtures['arm_order_seed'])
    plan = []
    inputs = {}
    references = {}
    for case, trials in fixtures['sampling']:
        for trial in range(trials):
            request = request_for(case, trial)
            inputs[case, trial] = request
            order = ['cpu', 'cuda']
            order_rng.shuffle(order)
            normalized = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
            plan.append(dict(case=case, trial=trial, order=order, seed=request['seed'],
                             circuit_sha256=hashlib.sha256(request['circuit'].encode()).hexdigest(),
                             request_sha256=hashlib.sha256(normalized).hexdigest(),
                             replay=trial == fixtures['replay_trial']))
    sources = [Path(module.__file__) for module in (models, worker, qasm_adapter)]
    sources += [FIXTURES, Path(__file__)]
    lock = Path(worker.__file__).parents[1] / 'uv.lock'
    sources.extend(path for path in (lock, FIXTURES.with_name('trace.lock')) if path.is_file())
    cuda_spec = importlib.util.find_spec(CUDA_MODULE)
    native_sha = hashlib.sha256(Path(cuda_spec.origin).read_bytes()).hexdigest() if cuda_spec else None
    manifest = dict(plan=plan, replay_order=[case for case, _ in fixtures['sampling']],
                    cuda_native_sha256=native_sha, python=sys.version, host_bytes=args.host_bytes,
                    sources={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sources},
                    packages={package: importlib.metadata.version(package) for package in
                              ('numpy', 'cirq-core', 'qsimcirq', 'pydantic')})
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n')

    pools = {case: [] for case, _ in fixtures['sampling']}
    pairs = {case: [] for case, _ in fixtures['sampling']}
    device = None
    halted = False
    for pair in plan:
        args.case_id, trial = pair['case'], pair['trial']
        case = args.case_id
        key = f'{case}-{trial}'
        request = inputs[case, trial]
        directory = root / key
        case_rows, case_records = {}, {}
        arms = [('production', False)]
        if not args.freeze and pair['replay']:
            arms.append(('cuda', True))
        arms.extend((arm, False) for arm in (['cpu'] if args.freeze else pair['order']))
        for arm, replay in arms:
            rows, record = invoke(args, request, directory / ('replay' if replay else arm), arm, replay=replay)
            if record['status'] == 'passed' and arm == 'cuda':
                candidate = record['proof']['device'], record['proof']['native_sha256']
                device = candidate if device is None else device
                if candidate != device or candidate[1] != native_sha:
                    record['status'] = 'process_identity'
            if record['status'] == 'passed' and arm == 'cpu':
                comparison = case_records['production']
                fingerprint = (record['artifact_sha256'], record['summary_sha256'])
                expected = (comparison['artifact_sha256'], comparison['summary_sha256'])
                if any(record['proof'].get(key) != comparison['proof'].get(key)
                       for key in ('native_module', 'native_sha256')):
                    record['status'] = 'process_identity'
                elif fingerprint != expected:
                    record['status'] = 'reference_mismatch'
            emit('attempt', case=case, trial=trial, **record)
            if record['status'] != 'passed':
                halted = True
                break
            if not replay:
                case_rows[arm], case_records[arm] = rows, record
        emit('pair', case=case, trial=trial, status='excluded' if halted else 'passed')
        if halted:
            break
        del case_rows['production']
        if args.freeze:
            references[key] = case_records['cpu']
        pools[case].append(case_rows)
        pairs[case].append(case_records)
        planned = dict(fixtures['sampling'])[case]
        if len(pools[case]) == planned:
            cell = qualify(case, pools[case], planned, reference=args.freeze)
            if not args.freeze and cell['status'] == 'passed':
                traces = [pair['cuda']['proof'].get('allocation_trace', {}) for pair in pairs[case]]
                peaks = [trace['peak_bytes'] for trace in traces if trace.get('status') == 'measured']
                cell['vram_telemetry'] = dict(measured_attempts=len(peaks), total_attempts=len(traces),
                                              peak_bytes=max(peaks, default=None))
                for arm in ('cpu', 'cuda'):
                    times = sorted(pair[arm]['fresh_seconds'] for pair in pairs[case])
                    cell.setdefault('fresh_seconds', {})[arm] = dict(
                        median=statistics.median(times), empirical_p90=times[math.ceil(.9*len(times))-1])
            emit('cell', case=case, **cell)
            if cell['status'] != 'passed':
                halted = True
                break

    for case, planned in fixtures['sampling']:
        if len(pools[case]) < planned:
            emit('cell', case=case, **qualify(case, pools[case], planned, reference=args.freeze))
    status = 'incomplete' if halted else 'passed'
    if args.freeze:
        (root / 'reference.json').write_text(json.dumps(dict(status=status, manifest=manifest,
                reference=references), sort_keys=True, indent=2) + '\n')
    emit('screen', status=status)
    receipt.close()
    return int(halted)


WIDE_MAX_QUBITS = 30
WIDE_BITSTRING_COUNT = 64


class _AllocationEvent(ctypes.Structure):
    _fields_ = [
        ('timestamp', ctypes.c_uint64), ('address', ctypes.c_uint64), ('bytes', ctypes.c_uint64),
        ('context', ctypes.c_uint32), ('is_release', ctypes.c_uint32),
    ]


def _peak_allocated_bytes(events):
    active = {}
    current = peak = 0
    for event in sorted(events, key=lambda item: item.timestamp):
        if not event.timestamp:
            return None
        key = (event.context, event.address)
        if event.is_release:
            if key not in active:
                return None
            current -= active.pop(key)
        else:
            if key in active or not event.bytes:
                return None
            active[key] = event.bytes
            current += event.bytes
            peak = max(peak, current)
    return peak or None


def _start_optional_vram_trace(vram_lib=None):
    allocation = dict(kind='CUPTI_MEMORY2', status='unavailable', enabled=False,
                      coverage='process CUDA device and array allocations',
                      peak_bytes=None, dropped_records=None)
    candidates = [vram_lib, os.environ.get('WQS_VRAM_LIB'), '/opt/qsim/vram/wqs_vram.so']
    chosen = next((Path(c) for c in candidates if c and Path(c).is_file()), None)
    if chosen is None:
        allocation['reason'] = 'library_not_found'
        return None, allocation
    try:
        trace = ctypes.CDLL(str(chosen))
        trace.wqs_vram_start.argtypes = []
        trace.wqs_vram_start.restype = ctypes.c_int
        if not trace.wqs_vram_start():
            allocation['reason'] = 'start_unavailable'
            return None, allocation
    except (OSError, AttributeError, RuntimeError, ValueError) as error:
        allocation.update(reason='start_error', error_type=type(error).__name__)
        return None, allocation
    allocation.update(status='incomplete', enabled=True, library=str(chosen))
    return trace, allocation


def _finish_optional_vram_trace(trace, allocation):
    if trace is None:
        return
    try:
        events = ctypes.POINTER(_AllocationEvent)()
        trace.wqs_vram_finish.argtypes = [ctypes.POINTER(ctypes.POINTER(_AllocationEvent))]
        trace.wqs_vram_finish.restype = ctypes.c_int
        count = trace.wqs_vram_finish(ctypes.byref(events))
        peak = _peak_allocated_bytes(events[:count]) if count > 0 else None
    except (OSError, AttributeError, RuntimeError, ValueError) as error:
        allocation.update(reason='finish_error', error_type=type(error).__name__)
        return
    if peak is None:
        allocation['reason'] = 'no_usable_peak'
    else:
        allocation.update(status='measured', peak_bytes=peak, dropped_records=0)


def wide_request_for(index, trial):
    """Build discovery-only qsim requests (up to 30q probabilities and sampling)."""
    fixtures = json.loads(FIXTURES.read_text())
    fmt, width, depth, operation, shots, kind = fixtures['screen'][index]
    if width > WIDE_MAX_QUBITS:
        raise ValueError(f'width {width} exceeds discovery limit {WIDE_MAX_QUBITS}')
    rng = random.Random(fixtures['circuit_seed'] + width + depth)
    if fmt == 'qasm2':
        header = f'OPENQASM 2.0; include "qelib1.inc"; qreg q[{width}];'
        if shots:
            header += f'creg c[{width}];'
    else:
        header = f'OPENQASM 3.0; include "stdgates.inc"; qubit[{width}] q;'
        if shots:
            header += f'bit[{width}] c;'
    if kind == 'control':
        gates = ['x q[0];', 'x q[3];']
    elif kind == 'ghz':
        gates = ['h q[0];', *(f'cx q[{i}],q[{i + 1}];' for i in range(width - 1))]
    else:
        gates = []
        for layer in range(depth):
            for q in range(width):
                theta = rng.uniform(-2.8, 2.8)
                name = ('rx', 'ry', 'rz')[(layer + q) % 3]
                gates.append(f'{name}({theta:.14g}) q[{q}];')
            for q in range(layer % 2, width - 1, 2):
                gates.append(f'cx q[{q}],q[{q + 1}];')
    if shots:
        gates.append('measure q -> c;' if fmt == 'qasm2' else 'c = measure q;')
    circuit = header + ''.join(gates)
    seed = fixtures['measurement_seed'] + 100 * index + trial
    if operation == 'basis_probabilities':
        count = fixtures.get('bitstring_count', WIDE_BITSTRING_COUNT)
        order = 'little' if fmt == 'qasm3' else 'big'
        indices = [0, (1 << width) - 1, (1 << (width - 1)) | (1 << (width - 4))]
        while len(indices) < count:
            value = rng.randrange(1 << width)
            if value not in indices:
                indices.append(value)
        bitstrings = [format(i, f'0{width}b') for i in indices]
        if order == 'little':
            bitstrings = [bits[::-1] for bits in bitstrings]
        return dict(engine='qsim', input_format=fmt, operation=operation,
                    circuit=circuit, bit_order=order, bitstrings=bitstrings, seed=seed), indices
    if operation == 'sample':
        return dict(engine='qsim', input_format=fmt, operation=operation,
                    shots=shots, circuit=circuit, seed=seed), None
    raise ValueError(f'unsupported operation: {operation}')


def _wide_preflight(source, shots):
    """Private discovery preflight lifting only the qubit cap from 26 to 30."""
    from cirq.contrib.qasm_import._lexer import QasmLexer

    if not isinstance(source, str) or len(source) > 65536:
        raise ValueError('resource_limit: circuit size')
    lexer = QasmLexer()
    lexer.input(source)
    tokens = list(iter(lexer.token, None))
    quantum = classical = 0
    for i, token in enumerate(tokens):
        if token.type in ('IF', '^'):
            raise ValueError('unsupported_feature: conditions or exponent expressions')
        if token.type in ('QELIBINC', 'STDGATESINC'):
            name = token.value.split('"')[1]
            if name not in ('qelib1.inc', 'stdgates.inc'):
                raise ValueError('unsupported_feature: include name')
        if token.type in ('NUMBER', 'NATURAL_NUMBER'):
            if not math.isfinite(token.value) or abs(token.value) > 1e100:
                raise ValueError('invalid_circuit: numeric literal')
        if token.type not in ('QREG', 'CREG', 'QUBIT', 'BIT'):
            continue
        tail = tokens[i + 1:i + 6]
        if token.type in ('QREG', 'CREG'):
            if [t.type for t in tail] != ['ID', '[', 'NATURAL_NUMBER', ']', ';']:
                raise ValueError('invalid_circuit: register declaration')
            size = tail[2].value
        elif len(tail) >= 2 and [t.type for t in tail[:2]] == ['ID', ';']:
            size = 1
        elif [t.type for t in tail] == ['[', 'NATURAL_NUMBER', ']', 'ID', ';']:
            size = tail[1].value
        else:
            raise ValueError('invalid_circuit: register declaration')
        if size < 1:
            raise ValueError('invalid_circuit: empty register')
        if token.type in ('QREG', 'QUBIT'):
            quantum += size
        else:
            classical += size
        if quantum > WIDE_MAX_QUBITS or classical * shots > 1_000_000:
            raise ValueError('resource_limit: register allocation')
    if not 1 <= quantum <= WIDE_MAX_QUBITS:
        raise ValueError('resource_limit: declared qubits')
    return quantum, classical


def _init_wide_cuda(proof):
    try:
        return 'driver', initialize_cuda(proof)
    except ImportError:
        pass
    try:
        import cupy as cp

        if cp.cuda.runtime.getDeviceCount() != 1:
            raise ValueError('unsupported_runtime')
        cp.cuda.runtime.free(0)
        props = cp.cuda.runtime.getDeviceProperties(0)
        free, total = cp.cuda.runtime.memGetInfo()
        raw_name = props.get('name', b'unknown')
        name = raw_name.decode() if isinstance(raw_name, bytes) else str(raw_name)
        raw_uuid = props.get('uuid')
        device_uuid = raw_uuid.hex() if isinstance(raw_uuid, (bytes, bytearray)) else str(raw_uuid or '')
        proof['device'] = dict(
            name=name, ordinal=0, uuid=device_uuid, total_bytes=int(total), free_bytes=int(free),
            compute_capability=f"{props.get('major', 0)}.{props.get('minor', 0)}",
            sync_backend='cupy',
        )
        return 'cupy', cp
    except ImportError:
        pass
    libcuda = ctypes.CDLL('libcuda.so.1')
    if libcuda.cuInit(0) != 0:
        raise ValueError('unsupported_runtime')
    count = ctypes.c_int()
    if libcuda.cuDeviceGetCount(ctypes.byref(count)) != 0 or count.value != 1:
        raise ValueError('unsupported_runtime')
    dev = ctypes.c_int()
    if libcuda.cuDeviceGet(ctypes.byref(dev), 0) != 0:
        raise ValueError('unsupported_runtime')
    name_buf = ctypes.create_string_buffer(128)
    libcuda.cuDeviceGetName(name_buf, 128, dev)
    total = ctypes.c_size_t()
    if libcuda.cuDeviceTotalMem_v2(ctypes.byref(total), dev) != 0:
        raise ValueError('unsupported_runtime')
    proof['device'] = dict(
        name=name_buf.value.decode(errors='replace'), ordinal=0, uuid='',
        total_bytes=int(total.value), sync_backend='libcuda',
    )
    return 'libcuda', libcuda


def _sync_wide_cuda(backend, handle, proof, *, replay=False):
    if backend == 'driver':
        driver, device, checked = handle
        synchronize_device(driver, checked, device)
        if replay:
            context, = checked(driver.cuCtxGetCurrent)
            proof['trace_context'] = int(context)
    elif backend == 'cupy':
        handle.cuda.runtime.deviceSynchronize()
    elif backend == 'libcuda':
        if handle.cuCtxSynchronize() != 0:
            raise ValueError('unsupported_runtime')
    else:
        raise ValueError('unsupported_runtime')
    proof['synchronized'] = True


def wide_child(args):
    """Execute one fresh discovery child for wide probability or sampling cases."""
    start = time.monotonic()
    gpu = args.wide_child == 'cuda'
    # Never set RLIMIT_AS on CUDA children (avoids cuInit CUDA_ERROR_OUT_OF_MEMORY).
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    source, output = args.child_dir / 'request.json', args.child_dir / 'result.npz'
    address_limit = resource.getrlimit(resource.RLIMIT_AS)[0]
    proof = dict(
        pid=os.getpid(), arm=args.wide_child, case=args.case_id, trial=args.trial,
        replay=bool(args.replay),
        address_limit_bytes=None if address_limit == resource.RLIM_INFINITY else address_limit,
        file_limit_bytes=resource.getrlimit(resource.RLIMIT_FSIZE)[0],
        request_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    cupti_state = None
    vram_trace = None
    try:
        if gpu:
            proof['memory_rlimits_bytes'] = {
                name: [None if value == resource.RLIM_INFINITY else value
                       for value in resource.getrlimit(getattr(resource, 'RLIMIT_' + name))]
                for name in ('AS', 'DATA', 'RSS', 'MEMLOCK')
            }
            try:
                maximum = Path('/sys/fs/cgroup/memory.max').read_text().strip()
                proof['container_memory_max_bytes'] = None if maximum == 'max' else int(maximum)
            except (OSError, ValueError):
                pass
            proof['vram_snapshot_before'] = cuda_memory_snapshot()
            if args.replay:
                try:
                    cupti_state = start_kernel_trace(sample_only=False)
                except (ImportError, OSError, RuntimeError, ValueError) as error:
                    proof['kernel_trace'] = dict(
                        kind='CUPTI_CONCURRENT_KERNEL', status='unavailable',
                        reason=type(error).__name__,
                    )
            else:
                vram_trace, proof['allocation_trace'] = _start_optional_vram_trace(args.vram_lib)
            cuda_backend, cuda_handle = _init_wide_cuda(proof)

        if (Path.cwd() / 'qsim').is_dir() and str(Path.cwd()) not in sys.path:
            sys.path.insert(0, str(Path.cwd()))
        import cirq
        import numpy as np
        import qsimcirq
        from qsim import qasm_adapter

        imported = time.monotonic()
        request = json.loads(source.read_text())
        operation = request['operation']
        if operation not in ('basis_probabilities', 'sample'):
            raise ValueError('unsupported_operation')
        with patch.object(qasm_adapter, '_preflight', _wide_preflight):
            circuit, metadata = qasm_adapter.prepare(request)
        fusion = 4 if operation == 'basis_probabilities' else 2
        threads = 1 if gpu else args.cpu_threads
        seed = request['seed']
        native_seed = seed if seed < 2**32 else np.random.RandomState([seed & 0xffffffff, seed >> 32])
        qsim_options = qsimcirq.QSimOptions(
            cpu_threads=threads, use_gpu=gpu, gpu_mode=0, max_fused_gate_size=fusion,
        )
        simulator = qsimcirq.QSimSimulator(seed=native_seed, qsim_options=qsim_options)
        expected_opts = {'f': fusion, 't': threads, 'g': gpu, 'gmode': 0}
        actual_opts = {key: simulator.qsim_options.get(key) for key in expected_opts}
        if actual_opts != expected_opts:
            raise ValueError('simulator_options')
        native = simulator._sim_module
        if native.__name__ not in ({CUDA_MODULE} if gpu else CPU_MODULES):
            raise ValueError('native_backend')
        proof.update(
            operation=operation, width=len(metadata['qubits']), options=actual_opts,
            native_module=native.__name__,
            native_sha256=hashlib.sha256(Path(native.__file__).read_bytes()).hexdigest(),
        )
        prepared = time.monotonic()

        if operation == 'basis_probabilities':
            qubits = metadata['qubits']
            circuit += cirq.Circuit(cirq.I(q) for q in qubits)
            order = request.get('bit_order', 'big')
            indices = [int(bits if order == 'big' else bits[::-1], 2) for bits in request['bitstrings']]
            raw = simulator.compute_amplitudes(circuit, indices, qubit_order=qubits)
            if gpu:
                _sync_wide_cuda(cuda_backend, cuda_handle, proof, replay=args.replay)
            executed = time.monotonic()
            amplitudes = np.asarray(raw, dtype=np.complex128)
            probabilities = np.abs(amplitudes) ** 2
            if amplitudes.shape != (len(indices),) or not np.all(np.isfinite(probabilities)):
                raise ValueError('invalid_output')
            np.savez_compressed(
                output, bitstrings=np.asarray(request['bitstrings']),
                amplitudes=amplitudes, probabilities=probabilities,
            )
        else:
            shots = request['shots']
            raw = simulator.run(circuit, repetitions=shots)
            if gpu:
                _sync_wide_cuda(cuda_backend, cuda_handle, proof, replay=args.replay)
            executed = time.monotonic()
            memory = qasm_adapter.final_memory(raw, metadata, shots)
            width = len(metadata['qubits'])
            if memory.dtype != np.uint8 or memory.shape != (shots, width) or (memory > 1).any():
                raise ValueError('invalid_output')
            np.savez_compressed(output, classical_memory=memory)

        finished = time.monotonic()
        if gpu:
            proof['vram_snapshot_after'] = cuda_memory_snapshot()
        proof.update(
            status='ok',
            worker_imported=imported, prepared=prepared, executed=executed, output_finished=finished,
            import_seconds=imported - start, prepare_seconds=prepared - imported,
            solve_seconds=executed - prepared, output_seconds=finished - executed,
            fresh_seconds=finished - start,
            output_bytes=output.stat().st_size,
            rss_peak_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
        )
        if gpu and cupti_state is not None:
            cupti, kind, kernels = cupti_state
            context = proof.pop('trace_context', None)
            try:
                cupti.activity_flush_all(1)
                context_id = cupti.get_context_id(context) if context else None
                dropped = ctypes.c_size_t()
                cupti.activity_get_num_dropped_records(0, 0, ctypes.addressof(dropped))
                total_dropped = dropped.value
                matched = [
                    k for k in kernels
                    if k['device'] == 0 and (context_id is None or k['context'] == context_id)
                ]
                if context:
                    for stream in {k['stream'] for k in matched}:
                        dropped.value = 0
                        cupti.activity_get_num_dropped_records(context, stream, ctypes.addressof(dropped))
                        total_dropped += dropped.value
                proof['kernel_trace'] = dict(
                    kind='CUPTI_CONCURRENT_KERNEL', status='observed',
                    context_id=context_id, dropped_records=total_dropped,
                    kernel_count=len(matched),
                    total_kernel_ns=sum(k['end'] - k['start'] for k in matched),
                    unique_kernel_names=sorted({k['name'] for k in matched})[:64],
                    sample_kernels=matched[:32],
                )
            finally:
                cupti.activity_disable(kind)
        elif gpu and vram_trace is not None:
            _finish_optional_vram_trace(vram_trace, proof['allocation_trace'])
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        proof.setdefault('diagnostic_type', type(error).__name__)
        proof['status'] = 'failed'
        proof['failure'] = str(error) if str(error) in {
            'unsupported_runtime', 'simulator_options', 'native_backend',
            'invalid_output', 'missing_device_proof',
        } else 'unsupported_runtime'
    finally:
        if gpu and proof.get('failure'):
            proof['vram_snapshot_after_failure'] = cuda_memory_snapshot()
        print(json.dumps(proof, sort_keys=True, allow_nan=False), flush=True)


def verify_wide_probabilities(cpu_data, cuda_data, width, kind='random'):
    """Check |a_cuda - a_cpu| <= 2e-6 + 2e-4*|a_cpu| and |p_cuda - p_cpu| <= 2e-6 + 2e-4*|p_cpu|."""
    import numpy as np

    cpu_bits = np.asarray(cpu_data['bitstrings'])
    cuda_bits = np.asarray(cuda_data['bitstrings'])
    if cpu_bits.shape != cuda_bits.shape or not np.array_equal(cpu_bits, cuda_bits):
        return dict(passed=False, reason='bitstring_mismatch')
    a_cpu = np.asarray(cpu_data['amplitudes'], dtype=np.complex128)
    a_cuda = np.asarray(cuda_data['amplitudes'], dtype=np.complex128)
    p_cpu = np.asarray(cpu_data['probabilities'], dtype=np.float64)
    p_cuda = np.asarray(cuda_data['probabilities'], dtype=np.float64)
    if a_cpu.shape != a_cuda.shape or p_cpu.shape != p_cuda.shape:
        return dict(passed=False, reason='shape_mismatch')
    if not (np.all(np.isfinite(a_cuda)) and np.all(np.isfinite(p_cuda))):
        return dict(passed=False, reason='nonfinite_output')
    amp_diff = np.abs(a_cuda - a_cpu)
    amp_tol = 2e-6 + 2e-4 * np.abs(a_cpu)
    prob_diff = np.abs(p_cuda - p_cpu)
    prob_tol = 2e-6 + 2e-4 * np.abs(p_cpu)
    amp_ok = bool(np.all(amp_diff <= amp_tol))
    prob_ok = bool(np.all(prob_diff <= prob_tol))
    control_ok = True if kind != 'control' else bool(p_cpu[2] > 0.99999 and p_cuda[2] > 0.99999)
    passed = amp_ok and prob_ok and control_ok
    result = dict(
        passed=passed,
        bitstrings_checked=int(len(cpu_bits)),
        amp_ok=amp_ok, prob_ok=prob_ok, control_ok=control_ok,
        max_abs_amp_err=float(np.max(amp_diff)),
        max_abs_prob_err=float(np.max(prob_diff)),
        max_scaled_amp_err=float(np.max(amp_diff) * (2 ** (width / 2))),
    )
    if not passed:
        result['reason'] = 'amplitude_tolerance' if not amp_ok else (
            'probability_tolerance' if not prob_ok else 'control_probability'
        )
    return result


def verify_wide_sampling(cpu_rows_list, cuda_rows_list, width, kind='random'):
    """Evaluate 99% simultaneous Hoeffding bound across 2*width - 1 binary observables."""
    import numpy as np

    if not cpu_rows_list:
        return dict(passed=False, reason='missing_cpu_samples')
    for rows in (*cpu_rows_list, *(cuda_rows_list or [])):
        if rows.dtype != np.uint8 or rows.ndim != 2 or rows.shape[1] != width or (rows > 1).any():
            return dict(passed=False, reason='invalid_sample_array')
    cpu_pool = np.concatenate(cpu_rows_list, axis=0)
    if kind == 'control':
        expected = np.zeros(width, dtype=np.uint8)
        expected[[0, 3]] = 1
        cpu_ok = bool(np.all(cpu_pool == expected))
        cuda_ok = True
        if cuda_rows_list:
            cuda_pool = np.concatenate(cuda_rows_list, axis=0)
            cuda_ok = bool(np.all(cuda_pool == expected))
        return dict(
            passed=cpu_ok and cuda_ok, kind=kind,
            shots_per_arm=dict(cpu=int(len(cpu_pool)),
                               **({'cuda': int(len(cuda_pool))} if cuda_rows_list else {})),
            reason=None if (cpu_ok and cuda_ok) else 'control_support_mismatch',
        )
    ghz_detail = {}
    if kind == 'ghz':
        arms = {'cpu': cpu_pool}
        if cuda_rows_list:
            arms['cuda'] = np.concatenate(cuda_rows_list, axis=0)
        shots_per_arm = {arm: int(len(pool)) for arm, pool in arms.items()}
        if not all(np.all(pool == pool[:, :1]) for pool in arms.values()):
            return dict(passed=False, kind=kind, shots_per_arm=shots_per_arm, reason='ghz_support_mismatch')
        rates = {arm: float(pool[:, 0].mean()) for arm, pool in arms.items()}
        radii = {
            arm: math.sqrt(math.log(2 * len(arms) / 0.01) / (2 * len(pool)))
            for arm, pool in arms.items()
        }
        intervals = {arm: [rates[arm] - radii[arm], rates[arm] + radii[arm]] for arm in arms}
        analytic_ok = all(0.45 <= low and high <= 0.55 for low, high in intervals.values())
        ghz_detail = dict(rates=rates, intervals=intervals)
        if not analytic_ok:
            return dict(
                passed=False, kind=kind, shots_per_arm=shots_per_arm,
                **ghz_detail, reason='distribution_failure',
            )
        if not cuda_rows_list:
            return dict(passed=True, kind=kind, shots_per_arm=shots_per_arm, **ghz_detail)
        cuda_pool = arms['cuda']
    else:
        if not cuda_rows_list:
            return dict(passed=True, kind=kind, shots_per_arm=dict(cpu=int(len(cpu_pool))))
        cuda_pool = np.concatenate(cuda_rows_list, axis=0)
    num_metrics = 2 * width - 1

    def observables(arr):
        return np.concatenate([arr.mean(axis=0), (arr[:, :-1] ^ arr[:, 1:]).mean(axis=0)])

    cpu_m = observables(cpu_pool)
    cuda_m = observables(cuda_pool)
    max_abs_delta = float(np.max(np.abs(cuda_m - cpu_m)))
    radius = math.sqrt(math.log(4 * num_metrics / 0.01) / 2) * (
        1 / math.sqrt(len(cpu_pool)) + 1 / math.sqrt(len(cuda_pool))
    )
    passed = bool(max_abs_delta + radius <= 0.05)
    return dict(
        passed=passed, kind=kind, metric_count=num_metrics,
        shots_per_arm=dict(cpu=int(len(cpu_pool)), cuda=int(len(cuda_pool))),
        max_abs_delta=max_abs_delta, radius=radius, upper_bound=max_abs_delta + radius,
        **ghz_detail,
        reason=None if passed else 'distribution_failure',
    )


def paired_speedup_summary(cpu_times, cuda_times, *, resamples=10000, seed=184):
    """Compute medians, empirical p90s, and paired bootstrap 95% speedup CI."""
    import numpy as np

    if len(cpu_times) != len(cuda_times) or not cpu_times:
        raise ValueError('paired timing lists must be non-empty and equal length')
    cpu_arr = np.asarray(cpu_times, dtype=np.float64)
    cuda_arr = np.asarray(cuda_times, dtype=np.float64)
    cpu_sorted = sorted(float(x) for x in cpu_times)
    cuda_sorted = sorted(float(x) for x in cuda_times)
    p90_idx = math.ceil(0.9 * len(cpu_sorted)) - 1
    cpu_med = float(statistics.median(cpu_sorted))
    cuda_med = float(statistics.median(cuda_sorted))
    cpu_p90 = cpu_sorted[p90_idx]
    cuda_p90 = cuda_sorted[p90_idx]
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(cpu_arr), size=(resamples, len(cpu_arr)))
    boot_cpu = np.median(cpu_arr[idx], axis=1)
    boot_cuda = np.median(cuda_arr[idx], axis=1)
    ratios = boot_cpu / boot_cuda
    saved = boot_cpu - boot_cuda
    ci_ratio = [float(x) for x in np.quantile(ratios, [0.025, 0.975])]
    ci_saved = [float(x) for x in np.quantile(saved, [0.025, 0.975])]
    speedup = cpu_med / cuda_med
    saved_med = cpu_med - cuda_med
    return dict(
        pairs=len(cpu_sorted),
        cpu=dict(median=cpu_med, empirical_p90=cpu_p90),
        cuda=dict(median=cuda_med, empirical_p90=cuda_p90),
        median_speedup=speedup,
        median_saved_seconds=saved_med,
        speedup_ci95=ci_ratio,
        saved_seconds_ci95=ci_saved,
        meets_speed_criterion=bool(speedup >= 1.5 and saved_med >= 0.5 and cuda_p90 <= cpu_p90),
        ci_low_clears_1_5x=bool(ci_ratio[0] >= 1.5),
        ci_low_clears_0_5s=bool(ci_saved[0] >= 0.5),
        qualified=bool(
            speedup >= 1.5 and saved_med >= 0.5 and cuda_p90 <= cpu_p90
            and ci_ratio[0] >= 1.5 and ci_saved[0] >= 0.5
        ),
    )


def _check_vram_envelope(device, alloc_trace=None, nvml_peak=None, *, require_measurement=False):
    """Classify VRAM telemetry as 'ok', 'resource_refusal', or 'missing_telemetry'."""
    device_total = (device or {}).get('total_bytes', 0)
    has_total = type(device_total) is int and device_total > 0
    peaks = []
    if isinstance(alloc_trace, dict) and alloc_trace.get('status') == 'measured':
        peak = alloc_trace.get('peak_bytes')
        if type(peak) is int and peak > 0:
            peaks.append(peak)
    if type(nvml_peak) is int and nvml_peak > 0:
        peaks.append(nvml_peak)
    if has_total and any(peak > device_total * 0.75 for peak in peaks):
        return 'resource_refusal'
    if require_measurement and (not has_total or not peaks):
        return 'missing_telemetry'
    return 'ok'


def _vram_within_envelope(device, alloc_trace=None, nvml_peak=None, *, require_measurement=False):
    """Return True when observed VRAM telemetry satisfies the 75% device envelope."""
    return _check_vram_envelope(
        device, alloc_trace, nvml_peak, require_measurement=require_measurement,
    ) == 'ok'


def _valid_wide_kernel_trace(trace):
    """Return True when a wide CUDA replay recorded complete, non-empty CUPTI kernel proof."""
    if not isinstance(trace, dict):
        return False
    if (trace.get('kind') != 'CUPTI_CONCURRENT_KERNEL'
            or trace.get('status') != 'observed'
            or trace.get('dropped_records') != 0):
        return False
    count = trace.get('kernel_count')
    if type(count) is not int or count <= 0:
        return False
    kernels = trace.get('sample_kernels')
    if not isinstance(kernels, list) or not kernels:
        return False
    context_id = trace.get('context_id')
    if context_id is not None and (type(context_id) is not int or context_id <= 0):
        return False
    return all(
        isinstance(k, dict)
        and k.get('device') == 0
        and (context_id is None or k.get('context') == context_id)
        and isinstance(k.get('name'), str) and bool(k['name'])
        and type(k.get('start')) is int and type(k.get('end')) is int
        and 0 < k['start'] < k['end']
        for k in kernels
    )


def wide_invoke(args, request, directory, arm, case_id, trial, *, replay=False):
    import numpy as np

    request_data = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
    request_hash = hashlib.sha256(request_data).hexdigest()
    directory.mkdir(mode=0o700, parents=True)
    (directory / 'request.json').write_bytes(request_data)
    record = dict(case=case_id, trial=trial, arm=arm, replay=replay, request_sha256=request_hash)
    threads = 1 if arm == 'cuda' else args.cpu_threads
    env = {key: os.environ[key] for key in ('PATH', 'LD_LIBRARY_PATH', 'PYTHONPATH',
                                             'CUDA_VISIBLE_DEVICES', 'NVIDIA_VISIBLE_DEVICES',
                                             'WQS_VRAM_LIB')
           if key in os.environ}
    if 'PYTHONPATH' not in env and (Path.cwd() / 'qsim').is_dir():
        env['PYTHONPATH'] = str(Path.cwd())
    env.update(HOME=str(directory), TMPDIR=str(directory), PYTHONHASHSEED='0',
               OMP_NUM_THREADS=str(threads), OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
    command = [
        sys.executable, __file__, '--wide-child', arm, '--child-dir', str(directory),
        '--case-id', str(case_id), '--trial', str(trial), '--cpu-threads', str(args.cpu_threads),
    ]
    if replay:
        command.append('--replay')
    if getattr(args, 'vram_lib', None):
        command.extend(['--vram-lib', str(args.vram_lib)])
    telemetry = None
    log = directory / 'telemetry.csv'
    arrays = None
    try:
        if arm == 'cuda':
            try:
                with log.open('w') as fd:
                    telemetry = subprocess.Popen(
                        ['nvidia-smi', '--query-gpu=memory.used,utilization.gpu',
                         '--format=csv,noheader,nounits', '--loop-ms=100'],
                        stdout=fd, stderr=subprocess.DEVNULL,
                    )
            except OSError:
                telemetry = None
        with (directory / 'stdout.jsonl').open('w') as stdout, (directory / 'stderr.log').open('w') as stderr:
            start = time.monotonic()
            with subprocess.Popen(command, env=env, stdout=stdout, stderr=stderr, cwd=Path.cwd()) as process:
                pid = process.pid
                try:
                    code = process.wait(timeout=args.timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
                    record.update(status='timeout', process_pid=pid,
                                  process_seconds=time.monotonic() - start)
                    return None, record
        record.update(exit_code=code, process_pid=pid, process_seconds=time.monotonic() - start)
        lines = (directory / 'stdout.jsonl').read_text(errors='replace').splitlines()
        proof = None
        for line in reversed(lines):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and {'pid', 'arm', 'request_sha256'} <= parsed.keys():
                if (parsed.get('pid') != pid or parsed.get('arm') != arm
                        or parsed.get('request_sha256') != request_hash):
                    record['status'] = 'process_identity'
                    return None, record
                proof = parsed
                record['proof'] = proof
                break
        if code:
            record['status'] = 'resource_refusal' if code == -signal.SIGXFSZ else 'child_failed'
            return None, record
        if proof is None or proof.get('status') != 'ok':
            record['status'] = (proof or {}).get('failure', 'invalid_output')
            return None, record
        if not 0 < proof.get('rss_peak_bytes', 0) <= args.host_bytes * 0.75:
            record['status'] = 'resource_refusal'
            return None, record
        if arm == 'cuda':
            if _check_vram_envelope(proof.get('device'), proof.get('allocation_trace')) == 'resource_refusal':
                record['status'] = 'resource_refusal'
                return None, record
            if proof.get('native_module') != CUDA_MODULE or not proof.get('synchronized'):
                record['status'] = 'native_backend'
                return None, record
            if replay and not _valid_wide_kernel_trace(proof.get('kernel_trace')):
                record['status'] = 'missing_device_proof'
                return None, record
        if arm == 'cpu' and proof.get('native_module') not in CPU_MODULES:
            record['status'] = 'native_backend'
            return None, record
        result_path = directory / 'result.npz'
        if not result_path.is_file() or result_path.stat().st_size > MAX_FILE:
            record['status'] = 'invalid_output'
            return None, record
        with np.load(result_path, allow_pickle=False) as data:
            arrays = {key: data[key].copy() for key in data.files}
        record.update(
            status='passed',
            fresh_seconds=proof['output_finished'] - start,
            solve_seconds=proof['solve_seconds'],
            rss_peak_bytes=proof['rss_peak_bytes'],
            output_bytes=result_path.stat().st_size,
        )
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        record['status'] = 'invalid_output'
        record['error'] = str(error)[:400]
    finally:
        if telemetry is not None:
            telemetry.terminate()
            try:
                telemetry.wait(timeout=5)
            except subprocess.TimeoutExpired:
                telemetry.kill()
                telemetry.wait(timeout=5)
            points = [line.split(',') for line in log.read_text(errors='replace').splitlines()]
            parsed_pts = [(int(parts[0]), int(parts[1])) for parts in points
                          if len(parts) == 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit()]
            peak_mib = max((m for m, _ in parsed_pts), default=None)
            record.update(
                nvml_peak_used_bytes=None if peak_mib is None else peak_mib * 1024**2,
                nvml_max_gpu_util_percent=max((u for _, u in parsed_pts), default=None),
            )
    if arm == 'cuda' and record.get('status') == 'passed':
        proof = record.get('proof') or {}
        vram_state = _check_vram_envelope(
            proof.get('device'), proof.get('allocation_trace'),
            record.get('nvml_peak_used_bytes'),
            require_measurement=not replay,
        )
        if vram_state == 'resource_refusal':
            record['status'] = 'resource_refusal'
        elif vram_state == 'missing_telemetry':
            record['status'] = 'missing_device_proof'
    return (arrays if record.get('status') == 'passed' else None), record


def run_wide(args):
    """Run discovery-only wide qsim benchmark (28q/30q probabilities and 28q sampling)."""
    if (Path.cwd() / 'qsim').is_dir() and str(Path.cwd()) not in sys.path:
        sys.path.insert(0, str(Path.cwd()))
    from qsim import qasm_adapter

    fixtures = json.loads(FIXTURES.read_text())
    case_ids = [int(item.strip()) for item in args.wide_cases.split(',') if item.strip()]
    use_gpu = args.gpu and not args.cpu_only
    root = args.receipt.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = (root / 'receipt.jsonl').open('x', buffering=1)

    def emit(kind, **record):
        entry = dict(kind=kind, **record)
        print(json.dumps(entry, allow_nan=False, sort_keys=True), file=receipt, flush=True)
        compact = {k: v for k, v in entry.items()
                   if k in {'kind', 'case', 'trial', 'arm', 'status', 'replay', 'disposition'}}
        print(json.dumps(compact, sort_keys=True), flush=True)

    cuda_spec = importlib.util.find_spec(CUDA_MODULE)
    manifest = dict(
        mode='wide',
        cases=case_ids,
        trials=args.trials,
        cpu_threads=args.cpu_threads,
        use_gpu=use_gpu,
        timeout_seconds=args.timeout,
        host_bytes=args.host_bytes,
        cuda_native_sha256=(
            hashlib.sha256(Path(cuda_spec.origin).read_bytes()).hexdigest() if cuda_spec else None
        ),
        python=sys.version,
        sources={
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (FIXTURES, Path(__file__), Path(qasm_adapter.__file__))
        },
        packages={
            pkg: importlib.metadata.version(pkg) for pkg in ('numpy', 'cirq-core', 'qsimcirq')
        },
    )
    summary = dict(manifest=manifest, cases={}, status='passed')
    all_passed = True

    for case_id in case_ids:
        fmt, width, depth, operation, shots, kind = fixtures['screen'][case_id]
        case_dir = root / f'case-{case_id}'
        order_rng = random.Random(fixtures['arm_order_seed'] + case_id)
        replay_record = None
        if use_gpu:
            replay_req, _ = wide_request_for(case_id, 0)
            _, replay_record = wide_invoke(
                args, replay_req, case_dir / 'replay', 'cuda', case_id, 0, replay=True,
            )
            emit('replay', **replay_record)

        cpu_times, cuda_times = [], []
        cpu_rss, cuda_rss = [], []
        vram_peaks, nvml_peaks = [], []
        vram_measured_pairs = 0
        vram_refused = False
        cpu_samples, cuda_samples = [], []
        prob_checks = []
        valid_pairs = 0
        device_info = None
        native_modules = {}

        for trial in range(args.trials):
            request, _ = wide_request_for(case_id, trial)
            order = ['cpu', 'cuda'] if use_gpu else ['cpu']
            if use_gpu:
                order_rng.shuffle(order)
            trial_arrays, trial_records = {}, {}
            for arm in order:
                arrays, record = wide_invoke(
                    args, request, case_dir / f'trial-{trial}' / arm, arm, case_id, trial,
                )
                emit('attempt', **record)
                trial_records[arm] = record
                if arrays is not None:
                    trial_arrays[arm] = arrays
                    native_modules[arm] = dict(
                        native_module=record['proof']['native_module'],
                        native_sha256=record['proof']['native_sha256'],
                    )
                    if arm == 'cuda' and device_info is None:
                        device_info = record['proof'].get('device')

            pair_ok = all(trial_records[a].get('status') == 'passed' for a in order)
            pair_detail = {}
            if pair_ok:
                if operation == 'basis_probabilities':
                    if use_gpu:
                        check = verify_wide_probabilities(
                            trial_arrays['cpu'], trial_arrays['cuda'], width, kind,
                        )
                        prob_checks.append(check)
                        pair_detail['verification'] = check
                        pair_ok = check['passed']
                    elif kind == 'control':
                        pair_ok = bool(trial_arrays['cpu']['probabilities'][2] > 0.99999)
                        pair_detail['control_passed'] = pair_ok
                else:
                    cpu_samples.append(trial_arrays['cpu']['classical_memory'])
                    if use_gpu:
                        cuda_samples.append(trial_arrays['cuda']['classical_memory'])
            emit('pair', case=case_id, trial=trial, status='passed' if pair_ok else 'failed', **pair_detail)
            if pair_ok:
                valid_pairs += 1
                cpu_times.append(trial_records['cpu']['fresh_seconds'])
                cpu_rss.append(trial_records['cpu']['rss_peak_bytes'])
                if use_gpu:
                    cuda_rec = trial_records['cuda']
                    cuda_proof = cuda_rec['proof']
                    cuda_times.append(cuda_rec['fresh_seconds'])
                    cuda_rss.append(cuda_rec['rss_peak_bytes'])
                    alloc = cuda_proof.get('allocation_trace', {})
                    if alloc.get('status') == 'measured' and type(alloc.get('peak_bytes')) is int and alloc['peak_bytes'] > 0:
                        vram_peaks.append(alloc['peak_bytes'])
                    nvml_val = cuda_rec.get('nvml_peak_used_bytes')
                    if type(nvml_val) is int and nvml_val > 0:
                        nvml_peaks.append(nvml_val)
                    vram_state = _check_vram_envelope(
                        cuda_proof.get('device') or device_info, alloc, nvml_val,
                        require_measurement=True,
                    )
                    if vram_state == 'ok':
                        vram_measured_pairs += 1
                    elif vram_state == 'resource_refusal':
                        vram_refused = True
            elif use_gpu and trial_records.get('cuda', {}).get('status') == 'resource_refusal':
                vram_refused = True

        cell = dict(
            case=case_id,
            spec=dict(input_format=fmt, width=width, depth=depth, operation=operation,
                      shots=shots, kind=kind),
            planned_pairs=args.trials,
            valid_pairs=valid_pairs,
            native_modules=native_modules,
            device=device_info,
            peak_rss_bytes=dict(
                cpu=max(cpu_rss, default=None),
                **({'cuda': max(cuda_rss, default=None)} if use_gpu else {}),
            ),
        )
        replay_ok = True
        vram_ok = True
        if use_gpu:
            cupti_peak = max(vram_peaks, default=None)
            nvml_peak = max(nvml_peaks, default=None)
            replay_proof = (replay_record or {}).get('proof') or {}
            cell_device = device_info or replay_proof.get('device')
            if (replay_record or {}).get('status') == 'resource_refusal' or _check_vram_envelope(
                cell_device, None, (replay_record or {}).get('nvml_peak_used_bytes'),
                require_measurement=False,
            ) == 'resource_refusal':
                vram_refused = True
            vram_ok = (not vram_refused) and (vram_measured_pairs == args.trials)
            cell['peak_vram_bytes'] = dict(
                cupti_allocation_peak=cupti_peak,
                nvml_sampled_peak=nvml_peak,
                measured_pairs=vram_measured_pairs,
                within_envelope=vram_ok,
            )
            replay_trace = replay_proof.get('kernel_trace')
            replay_ok = (
                replay_record is not None
                and replay_record.get('status') == 'passed'
                and _valid_wide_kernel_trace(replay_trace)
            )
            if replay_record is not None:
                cell['replay'] = dict(
                    status=replay_record.get('status'),
                    passed=replay_ok,
                    kernel_trace=replay_trace,
                )
        if cpu_times:
            sorted_cpu = sorted(cpu_times)
            cell['fresh_seconds'] = dict(
                cpu=dict(
                    median=float(statistics.median(sorted_cpu)),
                    empirical_p90=sorted_cpu[math.ceil(0.9 * len(sorted_cpu)) - 1],
                )
            )
        if use_gpu and cuda_times:
            sorted_cuda = sorted(cuda_times)
            cell.setdefault('fresh_seconds', {})['cuda'] = dict(
                median=float(statistics.median(sorted_cuda)),
                empirical_p90=sorted_cuda[math.ceil(0.9 * len(sorted_cuda)) - 1],
            )
        if use_gpu and len(cpu_times) == args.trials and len(cuda_times) == args.trials:
            cell['speedup'] = paired_speedup_summary(cpu_times, cuda_times)

        cell_ok = valid_pairs == args.trials and replay_ok and vram_ok
        if operation == 'sample' and cpu_samples:
            sampling_check = verify_wide_sampling(
                cpu_samples, cuda_samples if use_gpu else None, width, kind,
            )
            cell['sampling_verification'] = sampling_check
            cell_ok = cell_ok and sampling_check['passed']
        elif operation == 'basis_probabilities' and prob_checks:
            cell['probability_verification'] = dict(
                checked_pairs=len(prob_checks),
                passed_pairs=sum(1 for item in prob_checks if item['passed']),
                max_abs_amp_err=max(item['max_abs_amp_err'] for item in prob_checks),
                max_abs_prob_err=max(item['max_abs_prob_err'] for item in prob_checks),
            )

        if not cell_ok:
            cell['status'] = 'resource_refusal' if vram_refused else 'failed'
            cell['disposition'] = 'resource_refusal' if vram_refused else 'failed'
            all_passed = False
        elif not use_gpu:
            cell['status'] = 'passed'
            cell['disposition'] = 'cpu_only_verified'
        else:
            cell['status'] = 'passed'
            speedup = cell.get('speedup', {})
            meets = speedup.get('meets_speed_criterion', False)
            ci_ok = (
                speedup.get('ci_low_clears_1_5x', False)
                and speedup.get('ci_low_clears_0_5s', False)
            )
            if meets and ci_ok:
                cell['disposition'] = 'promote_candidate'
            elif meets:
                cell['disposition'] = 'unqualified_uncertain'
            else:
                cell['disposition'] = 'keep_cpu'

        summary['cases'][str(case_id)] = cell
        emit('cell', **cell)

    summary['status'] = 'passed' if all_passed else 'incomplete'
    (root / 'summary.json').write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n')
    emit('wide_run', status=summary['status'])
    receipt.close()
    return 0 if all_passed else 1


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--child', choices=('production', 'cpu', 'cuda'))
    mode.add_argument('--freeze', action='store_true')
    mode.add_argument('--run', action='store_true')
    mode.add_argument('--wide', action='store_true')
    mode.add_argument('--wide-child', choices=('cpu', 'cuda'))
    parser.add_argument('--child-dir', type=Path)
    parser.add_argument('--replay', action='store_true')
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--host-bytes', type=int, default=16 * 1000**3)
    parser.add_argument('--wide-cases', default='6,10')
    parser.add_argument('--trials', type=int, default=5)
    parser.add_argument('--cpu-threads', type=int, default=8)
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--gpu', action='store_true')
    parser.add_argument('--cpu-only', action='store_true')
    parser.add_argument('--case-id', type=int)
    parser.add_argument('--trial', type=int, default=0)
    parser.add_argument('--vram-lib', type=Path)
    return parser


if __name__ == '__main__':
    parser = build_parser()
    args = parser.parse_args()
    if args.child:
        if args.child_dir is None or (args.replay and args.child != 'cuda'):
            parser.error('--child needs --child-dir and replay needs a CUDA child')
        child(args)
    elif args.wide_child:
        if args.child_dir is None or args.case_id is None or (args.replay and args.wide_child != 'cuda'):
            parser.error('--wide-child needs --child-dir, --case-id, and replay needs cuda')
        if args.cpu_threads < 1:
            parser.error('--cpu-threads must be >= 1')
        wide_child(args)
    elif args.wide:
        if args.receipt is None:
            parser.error('--receipt is required')
        if args.gpu and args.cpu_only:
            parser.error('cannot pass both --gpu and --cpu-only')
        if args.host_bytes <= 0 or args.trials < 1 or args.cpu_threads < 1 or args.timeout < 1:
            parser.error('invalid numeric parameter')
        sys.exit(run_wide(args))
    else:
        if args.receipt is None:
            parser.error('--receipt is required')
        if args.host_bytes <= 0:
            parser.error('invalid host memory')
        sys.exit(run(args))
