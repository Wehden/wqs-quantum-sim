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


def start_kernel_trace():
    from cupti import cupti

    kernels = []
    kind = cupti.ActivityKind.CONCURRENT_KERNEL

    def completed(activities):
        for activity in activities:
            if activity.kind == kind and 'SampleKernel' in activity.name:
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


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--child', choices=('production', 'cpu', 'cuda'))
    mode.add_argument('--freeze', action='store_true')
    mode.add_argument('--run', action='store_true')
    parser.add_argument('--child-dir', type=Path)
    parser.add_argument('--replay', action='store_true')
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--host-bytes', type=int, default=16 * 1000**3)
    args = parser.parse_args()
    if args.child:
        if args.child_dir is None or (args.replay and args.child != 'cuda'):
            parser.error('--child needs --child-dir and replay needs a CUDA child')
        child(args)
    else:
        if args.receipt is None:
            parser.error('--receipt is required')
        if args.host_bytes <= 0:
            parser.error('invalid host memory')
        sys.exit(run(args))
