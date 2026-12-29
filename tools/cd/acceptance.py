"""Bounded live acceptance hook. Invoke only inside an approved release smoke phase."""
import argparse
import io
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib

import numpy as np

from tools.cd import release


def cases(exported=None, *, include_gpu=True, include_28q=True, include_30q=False):
    from qsim.release_probe import release_cases
    return release_cases(
        exported,
        include_gpu=include_gpu,
        include_28q=include_28q,
        include_30q=include_30q,
    )


_GPU_PUBLIC_SUMMARY_KEYS = frozenset({
    'engine', 'importer', 'input_format', 'operation', 'qubits', 'bitstrings',
    'bit_order', 'probabilities', 'precision', 'compile_seconds',
    'execution_seconds', 'elapsed_seconds',
})
_GPU_SAMPLE_PUBLIC_SUMMARY_KEYS = frozenset({
    'result_schema', 'engine', 'importer', 'input_format', 'operation',
    'shots', 'seed', 'qubits', 'registers', 'counts', 'counts_truncated',
    'preview', 'preview_truncated', 'compile_seconds', 'execution_seconds',
    'elapsed_seconds',
})
_PUBLIC_JOB_KEYS = frozenset({'id', 'name', 'status', 'created', 'updated', 'error', 'summary'})
_FORBIDDEN_PUBLIC_KEYS = frozenset({
    'telemetry', 'gpu_telemetry', 'gpu_telemetry_json', 'profile_json',
    'execution_context', 'worker_profile', 'worker_image', 'cuda_worker_image',
    'native_module', 'native_sha256', 'accelerator_model', 'accelerators',
    'compute_capability', 'vram_total_mib', 'vram_free_before_mib',
    'vram_free_after_mib', 'rss_peak_kib', 'pod_uid', 'hostname', 'cluster',
    'managed_id', 'managed_name', 'managed_scope', 'managed_image',
    'runtime_digest', 'infra', 'node_name', 'gpu_uuid', 'pci_bus',
})
_FORBIDDEN_PUBLIC_VALUE_RE = re.compile(
    r'@sha256:[0-9a-f]{64}|qsim_cuda|(?:MIG-)?GPU-[0-9a-fA-F]{4,}'
    r'|\b(?:V100|RTX3060|RTX5060TI|RTX5080|A100)\b'
    r'|(?:^|[^0-9a-fA-F])(?:[0-9a-fA-F]{4}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7](?:$|[^0-9a-fA-F])',
    re.IGNORECASE,
)


def _verify_public_redaction(state, *, is_gpu=False, operation=None):
    if type(state) is not dict or not set(state) <= _PUBLIC_JOB_KEYS:
        raise ValueError('Public job response leaked unexpected top-level fields')

    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or key in _FORBIDDEN_PUBLIC_KEYS:
                    raise ValueError('Public job response leaked private metadata key')
                if key == 'bitstrings' and isinstance(item, list):
                    continue
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            if _FORBIDDEN_PUBLIC_VALUE_RE.search(value) is not None:
                raise ValueError('Public job response leaked private infrastructure metadata')

    walk(state)
    if is_gpu and state.get('status') == 'SUCCEEDED':
        summary = state.get('summary')
        if type(summary) is not dict:
            raise ValueError('Public GPU job summary did not match allowlisted schema')
        op = operation if operation is not None else summary.get('operation')
        if op == 'basis_probabilities':
            expected_keys = _GPU_PUBLIC_SUMMARY_KEYS
        elif op == 'sample':
            expected_keys = _GPU_SAMPLE_PUBLIC_SUMMARY_KEYS
        else:
            raise ValueError('Public GPU job summary did not match allowlisted schema')
        if summary.get('operation') != op or set(summary) != expected_keys:
            raise ValueError('Public GPU job summary did not match allowlisted schema')


_GPU_MAX_NPZ_BYTES = 9 * 1024**2
_GPU_MAX_UNCOMPRESSED_BYTES = 2 * 1024**2
_GPU_MAX_NPY_HEADER_BYTES = 4096
_TIER_30Q_INFRA_RE = re.compile(r'(?:k8s|runpod)(?:/[A-Za-z0-9_.-]+)?')


def _load_bounded_gpu_npz(artifact, expected_members, validate_header):
    """Verify ZIP streaming decompression bounds and NPY headers before np.load."""
    if len(artifact) > _GPU_MAX_NPZ_BYTES:
        raise ValueError('Oversized GPU smoke artifact')
    try:
        with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
            members = archive.infolist()
            if len(members) != len(expected_members) or {m.filename for m in members} != set(expected_members):
                raise ValueError('Invalid GPU smoke artifact archive')
            if any(
                m.flag_bits & 1
                or m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or m.file_size < 0
                for m in members
            ):
                raise ValueError('Invalid GPU smoke artifact archive')
            if sum(m.file_size for m in members) > _GPU_MAX_UNCOMPRESSED_BYTES:
                raise ValueError('Invalid GPU smoke artifact archive')
            total_decompressed = 0
            member_bytes = {}
            for member in members:
                remaining = _GPU_MAX_UNCOMPRESSED_BYTES - total_decompressed
                member_limit = min(remaining, member.file_size)
                member_read = 0
                chunks = []
                with archive.open(member) as stream:
                    while True:
                        to_read = min(65536, member_limit - member_read + 1)
                        chunk = stream.read(to_read)
                        if not chunk:
                            break
                        member_read += len(chunk)
                        if member_read > member_limit:
                            raise ValueError('GPU smoke artifact exceeded uncompressed limit')
                        chunks.append(chunk)
                if member_read != member.file_size:
                    raise ValueError('GPU smoke artifact member size mismatch')
                total_decompressed += member_read
                member_bytes[member.filename] = b''.join(chunks)
        for filename, payload_bytes in member_bytes.items():
            buf = io.BytesIO(payload_bytes)
            version = np.lib.format.read_magic(buf)
            if version not in ((1, 0), (2, 0)):
                raise ValueError('Unsupported GPU smoke NPY version')
            reader = (
                np.lib.format.read_array_header_1_0
                if version == (1, 0)
                else np.lib.format.read_array_header_2_0
            )
            shape, _, dtype = reader(buf, max_header_size=_GPU_MAX_NPY_HEADER_BYTES)
            if dtype.hasobject or dtype.fields is not None or not dtype.isnative:
                raise ValueError('Invalid GPU smoke NPY dtype')
            validate_header(filename, shape, dtype)
    except (zipfile.BadZipFile, zlib.error, EOFError):
        raise ValueError('Invalid GPU smoke artifact archive') from None
    with np.load(io.BytesIO(artifact), allow_pickle=False) as arrays:
        return {key: arrays[key].copy() for key in arrays.files}


def _load_gpu_prob_artifact(body, summary, artifact, *, width):
    if (not isinstance(summary, dict)
            or not str(summary.get('engine', '')).startswith('qsim ')
            or summary.get('operation') != 'basis_probabilities'
            or summary.get('input_format') != 'qasm3'
            or summary.get('qubits') != width
            or summary.get('bit_order') != body.get('bit_order', 'big')
            or summary.get('bitstrings') != body['bitstrings']
            or summary.get('precision') != 'single'):
        raise ValueError('GPU smoke summary metadata mismatch')

    def _check_header(filename, shape, dtype):
        if filename == 'bitstrings.npy':
            if shape != (64,) or dtype.kind != 'U' or dtype.itemsize > 4 * width:
                raise ValueError('Invalid GPU smoke bitstrings header')
        elif filename == 'probabilities.npy':
            if shape != (64,) or dtype != np.dtype('float64'):
                raise ValueError('Invalid GPU smoke probabilities header')

    arrays = _load_bounded_gpu_npz(artifact, {'bitstrings.npy', 'probabilities.npy'}, _check_header)
    if set(arrays) != {'bitstrings', 'probabilities'}:
        raise ValueError('Unexpected GPU smoke NPZ fields')
    if arrays['bitstrings'].tolist() != body['bitstrings']:
        raise ValueError('GPU smoke bitstrings mismatch')
    probabilities = arrays['probabilities']
    if (probabilities.shape != (64,) or probabilities.dtype != np.dtype('float64')
            or not np.all(np.isfinite(probabilities))
            or np.any(probabilities < 0.0) or np.any(probabilities > 1.001)):
        raise ValueError('Invalid GPU smoke probabilities')
    summary_probs = np.asarray(summary.get('probabilities'), dtype=np.float64)
    if (summary_probs.shape != (64,)
            or not np.allclose(summary_probs, probabilities, rtol=1e-12, atol=1e-15)):
        raise ValueError('GPU smoke summary/artifact probabilities mismatch')
    return probabilities


def _verify_qsim_gpu_reference(body, summary, artifact, *, name='qsim_qasm3_26q_gpu_probability'):
    if name != 'qsim_qasm3_26q_gpu_probability':
        raise ValueError('Unknown GPU acceptance case')
    probabilities = _load_gpu_prob_artifact(body, summary, artifact, width=26)
    ref_path = Path(__file__).resolve().parents[2] / 'qsim' / 'cuda_release_reference.json'
    reference = json.loads(ref_path.read_text())
    ref_scaled = np.asarray(reference['probabilities_scale_2_26'], dtype=np.float64)
    ref_raw = ref_scaled / float(1 << 26)
    if not np.allclose(probabilities * float(1 << 26), ref_scaled, atol=1e-3, rtol=3e-3):
        raise ValueError('GPU smoke scaled probability parity mismatch')
    if not np.all(np.abs(probabilities - ref_raw) <= 2e-6 + 2e-4 * np.abs(ref_raw)):
        raise ValueError('GPU smoke raw probability parity mismatch')
    return {'reference_sha256': reference['source_artifact_sha256']}


def _verify_qsim_28q_gpu_reference(body, summary, artifact):
    probabilities = _load_gpu_prob_artifact(body, summary, artifact, width=28)
    ref_path = Path(__file__).resolve().parents[2] / 'qsim' / 'cuda_28q_release_reference.json'
    reference = json.loads(ref_path.read_text())
    if reference.get('bitstrings') != body['bitstrings']:
        raise ValueError('GPU 28q reference bitstrings mismatch')
    ref_scaled = np.asarray(reference['probabilities_scale_2_28'], dtype=np.float64)
    ref_raw = np.asarray(reference['probabilities'], dtype=np.float64)
    if not np.allclose(probabilities * float(1 << 28), ref_scaled, atol=1e-3, rtol=3e-3):
        raise ValueError('GPU 28q scaled probability parity mismatch')
    if not np.all(np.abs(probabilities - ref_raw) <= 2e-6 + 2e-4 * np.abs(ref_raw)):
        raise ValueError('GPU 28q raw probability parity mismatch')
    return {'reference_sha256': reference['source_artifact_sha256']}


def _verify_qsim_28q_ghz_sample(body, summary, artifact):
    expected_shots = body.get('shots')
    if (expected_shots != 4096
            or not isinstance(summary, dict)
            or set(summary) != _GPU_SAMPLE_PUBLIC_SUMMARY_KEYS
            or summary.get('result_schema') != 'qasm-samples/1'
            or not str(summary.get('engine', '')).startswith('qsim ')
            or summary.get('input_format') != 'qasm3'
            or summary.get('operation') != 'sample'
            or summary.get('shots') != 4096
            or summary.get('seed') != body.get('seed')
            or summary.get('qubits') != 28
            or summary.get('registers') != [{'name': 'c', 'size': 28, 'offset': 0}]):
        raise ValueError('GPU 28q sample summary metadata mismatch')

    def _check_header(filename, shape, dtype):
        if filename != 'classical_memory.npy' or shape != (4096, 28) or dtype != np.dtype('uint8'):
            raise ValueError('Invalid GPU 28q classical_memory header')

    arrays = _load_bounded_gpu_npz(artifact, {'classical_memory.npy'}, _check_header)
    if set(arrays) != {'classical_memory'}:
        raise ValueError('Unexpected GPU 28q sample NPZ fields')
    memory = arrays['classical_memory']
    if (memory.shape != (4096, 28) or memory.dtype != np.dtype('uint8')
            or not np.all((memory == 0) | (memory == 1))):
        raise ValueError('Invalid GPU 28q classical_memory array')
    all_zero = np.all(memory == 0, axis=1)
    all_one = np.all(memory == 1, axis=1)
    if not np.all(all_zero | all_one):
        raise ValueError('GPU 28q GHZ sample support mismatch')
    zeros = int(np.sum(all_zero))
    ones = int(np.sum(all_one))
    p_ones = ones / 4096.0
    radius = math.sqrt(math.log(2.0 / 0.01) / (2.0 * 4096))
    if (p_ones - radius) < 0.45 or (p_ones + radius) > 0.55:
        raise ValueError('GPU 28q GHZ sample Hoeffding CI mismatch')
    expected_counts = {}
    if zeros:
        expected_counts['0' * 28] = zeros
    if ones:
        expected_counts['1' * 28] = ones
    if (summary.get('counts') != expected_counts
            or summary.get('counts_truncated') is not False
            or summary.get('preview') != memory[:20].tolist()
            or summary.get('preview_truncated') is not True):
        raise ValueError('GPU 28q GHZ sample summary mismatch')
    return {
        'shots': 4096,
        'zeros': zeros,
        'ones': ones,
        'p_ones': p_ones,
        'hoeffding_radius_99': radius,
    }


def _verify_qsim_30q_control(body, summary, artifact):
    probabilities = _load_gpu_prob_artifact(body, summary, artifact, width=30)
    target = '1001' + '0' * 26
    if target not in body['bitstrings']:
        raise ValueError('GPU 30q control bitstring missing')
    target_idx = body['bitstrings'].index(target)
    if probabilities[target_idx] <= 0.99999:
        raise ValueError('GPU 30q control target probability mismatch')
    for idx, prob in enumerate(probabilities):
        if idx != target_idx and prob >= 1e-5:
            raise ValueError('GPU 30q control off-target probability mismatch')
    return {'target_bitstring': target, 'target_probability': float(probabilities[target_idx])}


def verify_physics_result(body, summary, artifact, *, name, related):
    """Independent small-fixture math; no native simulator imports on the runner."""
    if len(artifact)>1024**2:raise ValueError('Oversized physics smoke artifact')
    with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
        members=archive.infolist()
        if (not 1<=len(members)<=8 or len({m.filename for m in members})!=len(members)
                or sum(m.file_size for m in members)>1024**2):raise ValueError('Invalid physics smoke archive')
        for item in members:
            if (not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.npy',item.filename)
                    or item.compress_type!=zipfile.ZIP_STORED or item.flag_bits&1):
                raise ValueError('Invalid physics smoke member')
            with archive.open(item) as stream:
                version=np.lib.format.read_magic(stream)
                if version not in ((1,0),(2,0)):raise ValueError('Unsupported smoke NPY version')
                reader=(np.lib.format.read_array_header_1_0 if version==(1,0)
                        else np.lib.format.read_array_header_2_0)
                shape,_,dtype=reader(stream,max_header_size=4096)
                count=1
                for dimension in shape:
                    if type(dimension) is not int or dimension<0 or dimension>65536:raise ValueError('Invalid smoke shape')
                    count*=dimension
                if (len(shape)>3 or count*dtype.itemsize>1024**2 or dtype.hasobject
                        or dtype.fields is not None or not dtype.isnative
                        or (item.filename=='metadata_json.npy' and (shape!=() or dtype.kind!='U' or dtype.itemsize>4*65536))
                        or (item.filename!='metadata_json.npy' and dtype not in (np.dtype('float64'),np.dtype('complex128')))):
                    raise ValueError('Invalid physics smoke dtype/shape')
    with np.load(io.BytesIO(artifact),allow_pickle=False) as archive:
        arrays={key:archive[key] for key in archive.files}
    metadata=json.loads(str(arrays.pop('metadata_json')))
    engine=body['engine'];operation=body['operation'];solver=body.get('solver')
    precision={'lindblad':'complex128','scqubits':'float64/complex128','josim':'float64'}[engine]
    version={'lindblad':'5.4.0','scqubits':'4.3.1','josim':'2.7.02a34ee'}[engine]
    if (any(metadata.get(k)!=v for k,v in {'engine':engine,'operation':operation,'schema_version':1,
            'backend':'cpu','precision':precision,'engine_version':version}.items())
            or any(summary.get(k)!=metadata.get(k) for k in
                   ('engine','operation','schema_version','backend','precision','engine_version','solver'))
            or (solver and metadata.get('solver')!=solver)
            or set(summary.get('arrays',{}))!=set(arrays)):
        raise ValueError('Physics smoke metadata mismatch')
    for key,value in arrays.items():
        if (not np.isfinite(value).all() or summary['arrays'][key]['shape']!=list(value.shape)
                or summary['arrays'][key]['dtype']!=value.dtype.name):raise ValueError('Physics smoke array mismatch')
    if engine=='lindblad':
        if operation in ('evolve','propagator'):
            expected_times=np.asarray(body['times']);np.testing.assert_array_equal(arrays['times'],expected_times)
            if summary['arrays']['times']['units']!='ns':raise ValueError('Lindblad time units mismatch')
        if operation=='evolve':
            expected_keys={'times','expectations','state_times','states'}
            np.testing.assert_array_equal(arrays['state_times'],expected_times)
            if summary['arrays']['state_times']['units']!='ns':raise ValueError('State time units mismatch')
            np.testing.assert_equal(arrays['expectations'].shape,(3,1))
            if solver=='se':
                phase=np.exp(-2j*np.pi*.017*expected_times)
                np.testing.assert_allclose(arrays['states'],np.column_stack((np.zeros(3),phase)),atol=1e-7,rtol=0)
                np.testing.assert_allclose(arrays['expectations'][:,0],1.,atol=1e-7,rtol=0)
            else:
                rho=arrays['states'];np.testing.assert_equal(rho.shape,(3,2,2))
                np.testing.assert_allclose(rho,rho.conj().transpose(0,2,1),atol=1e-9,rtol=0)
                np.testing.assert_allclose(np.trace(rho,axis1=1,axis2=2),1.,atol=1e-7,rtol=0)
                if np.linalg.eigvalsh(rho).min() < -1e-8:raise ValueError('Nonphysical smoke density')
                np.testing.assert_allclose(arrays['expectations'][:,0],rho[:,1,1],atol=1e-7,rtol=0)
                if solver=='me':np.testing.assert_allclose(rho[:,1,1],np.exp(-expected_times/3),atol=1e-7,rtol=0)
                else:
                    if metadata.get('seed')!='42' or metadata['work'].get('trajectories_completed')!='8':
                        raise ValueError('Seeded smoke identity mismatch')
                    np.testing.assert_allclose(rho[0],np.diag([0,1]),atol=1e-10)
                    # Pinned PCG64 jump thresholds; |0> is absorbing and the
                    # no-jump norm squared is exp(-t/T1) for this fixture.
                    seeds=np.random.SeedSequence(42)
                    thresholds=np.asarray([np.random.Generator(np.random.PCG64(seeds.spawn(1)[0])).random()
                                           for _ in range(8)])
                    population=(thresholds[:,None]<np.exp(-expected_times[None,:]/3)).mean(axis=0)
                    expected_rho=np.zeros((3,2,2),dtype=complex)
                    expected_rho[:,0,0]=1-population;expected_rho[:,1,1]=population
                    np.testing.assert_allclose(rho,expected_rho,atol=1e-7,rtol=0)
                    if name=='lindblad_mc_repeat':
                        previous=related['lindblad_evolve_mc']['arrays']
                        for key in arrays:np.testing.assert_array_equal(arrays[key],previous[key])
        elif operation=='propagator':
            expected_keys={'times','propagators'}
            times=arrays['times'];values=arrays['propagators']
            if solver=='se':
                expected=np.asarray([np.diag([1,np.exp(-2j*np.pi*.017*t)]) for t in times])
                representation='hilbert-unitary'
            else:
                expected=[]
                for t in times:
                    decay=np.exp(-t/3);coherence=np.exp(-t/6)*np.exp(2j*np.pi*.017*t)
                    expected.append([[1,0,0,1-decay],[0,coherence.conjugate(),0,0],
                                     [0,0,coherence,0],[0,0,0,decay]])
                representation='liouville-superoperator'
                if metadata.get('vectorization')!='column-stacking':raise ValueError('Vectorization mismatch')
            if metadata.get('representation')!=representation or metadata.get('reference_time')!=0.:
                raise ValueError('Propagator representation mismatch')
            np.testing.assert_allclose(values,expected,atol=1e-7,rtol=0)
        elif operation=='spectrum':
            expected_keys={'eigenvalues','eigenvectors'} if body.get('return_vectors') else {'eigenvalues'}
            expected=related['scqubits_export_for_lindblad']['arrays']['eigenvalues'] if name=='scqubits_export_lindblad' else [0.,.017]
            np.testing.assert_allclose(arrays['eigenvalues'],expected,atol=1e-9,rtol=0)
            if summary['arrays']['eigenvalues']['units']!='GHz':raise ValueError('Spectrum units mismatch')
            if 'eigenvectors' in arrays:
                vectors=arrays['eigenvectors'];np.testing.assert_allclose(vectors.conj().T@vectors,np.eye(2),atol=1e-9)
                np.testing.assert_allclose(np.diag([0.,.017])@vectors,vectors*np.asarray(expected),atol=1e-9)
        else:
            expected_keys={'expectations','steady_state'}
            np.testing.assert_allclose(arrays['steady_state'],[[1,0],[0,0]],atol=1e-9,rtol=0)
            np.testing.assert_allclose(arrays['expectations'],[0],atol=1e-9,rtol=0)
    elif engine=='scqubits':
        charge=np.arange(-30,31)
        h=np.diag(4*.3*charge**2)+np.diag(np.full(60,-15/2),1)+np.diag(np.full(60,-15/2),-1)
        energy,vectors=np.linalg.eigh(h);energy=energy[:4];vectors=vectors[:,:4]
        exported=operation=='export_for_lindblad'
        np.testing.assert_allclose(arrays['eigenvalues'],energy-energy[0] if exported else energy,atol=1e-9,rtol=0)
        if summary['arrays']['eigenvalues']['units']!='GHz':raise ValueError('Scqubits energy units mismatch')
        if operation=='spectrum':
            expected_keys={'eigenvalues','eigenvectors'}
            actual=arrays['eigenvectors'];np.testing.assert_equal(actual.shape,(61,4))
            np.testing.assert_allclose(actual.conj().T@actual,np.eye(4),atol=1e-9)
            np.testing.assert_allclose(h@actual,actual*energy,atol=1e-9)
        else:
            key='n_operator' if exported else 'matrix_elements'
            expected_keys={'eigenvalues','hamiltonian',key} if exported else {'eigenvalues',key}
            actual=arrays[key];np.testing.assert_equal(actual.shape,(4,4))
            np.testing.assert_allclose(actual,actual.conj().T,atol=1e-10)
            np.testing.assert_allclose(np.abs(actual),np.abs(vectors.conj().T@(charge[:,None]*vectors)),atol=1e-9)
            if (summary['arrays'][key]['units'] is not None
                    or metadata['units'][key]!='dimensionless'):
                raise ValueError('Operator units mismatch')
            if exported:
                np.testing.assert_allclose(arrays['hamiltonian'],np.diag(energy-energy[0]),atol=1e-9)
                if metadata.get('energy_reference')!='ground' or metadata['export_basis']['representation']!='selected energy eigenbasis':
                    raise ValueError('Export basis mismatch')
                np.testing.assert_allclose(metadata['removed_ground_energy'],energy[0],atol=1e-9)
                handoff=metadata['lindblad_request'];mode=handoff['model']['modes'][0]
                decode=lambda matrix:np.asarray([[complex(v['re'],v['im']) for v in row] for row in matrix])
                np.testing.assert_array_equal(decode(mode['hamiltonian']),arrays['hamiltonian'])
                np.testing.assert_array_equal(decode(handoff['model']['matrices']['n_operator']),actual)
    else:
        expected_keys={'times','traces'}
        times=arrays['times'];values=arrays['traces']
        np.testing.assert_equal(times.shape,(999,));np.testing.assert_equal(values.shape,(999,5))
        if times[0]<0 or not np.all(np.diff(times)>0):raise ValueError('JoSIM native time order mismatch')
        # Original/candidate exact frozen SFQ oracle, including native row selection.
        packed=np.column_stack((times,values)).astype('>f8').tobytes()
        if hashlib.sha256(packed).hexdigest()!='698addcdc6ff152b94d4d908fd4023738560622fc31ab306a2b0e407fe5beb04':
            raise ValueError('JoSIM frozen native output mismatch')
        if (metadata.get('trace_names')!=['V(B01)','P(B01)','V(B02)','P(B02)','I(ROUT)']
                or metadata.get('trace_units')!=['V','rad','V','rad','A'] or metadata.get('time_units')!='s'
                or summary['arrays']['times']['units']!='s'):
            raise ValueError('JoSIM units/trace identity mismatch')
        window=(times>=50e-12)&(times<=200e-12)
        for column in (0,2):
            if abs(np.trapezoid(values[window,column],times[window])/2.0678338484619295e-15-1)>=.02:
                raise ValueError('SFQ integral mismatch')
    if set(arrays)!=expected_keys:raise ValueError('Unexpected physics smoke arrays')
    return {'arrays':arrays,'metadata':metadata}

def verify_result(body, summary, artifact, *, name=None, related=None):
    if body['engine'] in ('lindblad','scqubits','josim'):
        return verify_physics_result(body,summary,artifact,name=name,related=related or {})
    if name == 'qsim_qasm3_26q_gpu_probability':
        return _verify_qsim_gpu_reference(body, summary, artifact, name=name)
    if name == 'qsim_qasm3_28q_gpu_probability':
        return _verify_qsim_28q_gpu_reference(body, summary, artifact)
    if name == 'qsim_qasm3_28q_gpu_sample':
        return _verify_qsim_28q_ghz_sample(body, summary, artifact)
    if name == 'qsim_qasm3_30q_gpu_probability':
        return _verify_qsim_30q_control(body, summary, artifact)
    if name is None and body.get('engine') == 'qsim' and body.get('input_format') == 'qasm3':
        if (body.get('operation') == 'basis_probabilities'
                and isinstance(body.get('bitstrings'), list) and body['bitstrings']):
            width = len(body['bitstrings'][0])
            if width == 26:
                return _verify_qsim_gpu_reference(body, summary, artifact, name='qsim_qasm3_26q_gpu_probability')
            if width == 28:
                return _verify_qsim_28q_gpu_reference(body, summary, artifact)
            if width == 30:
                return _verify_qsim_30q_control(body, summary, artifact)
        if body.get('operation') == 'sample' and body.get('shots') == 4096:
            return _verify_qsim_28q_ghz_sample(body, summary, artifact)
    if not summary.get('engine', '').startswith(body['engine'] + ' ') or summary.get('operation') != body['operation']:
        raise ValueError('Engine or operation mismatch')
    with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
        members = archive.infolist()
        if (not members or len(members) > 8 or sum(m.file_size for m in members) > 1024 * 1024
                or len({m.filename for m in members}) != len(members)):
            raise ValueError('Invalid smoke artifact')
    with np.load(io.BytesIO(artifact), allow_pickle=False) as arrays:
        if body['operation'] == 'basis_probabilities':
            if (summary.get('bitstrings') != ['0', '1'] or arrays['bitstrings'].tolist() != ['0', '1']
                    or arrays['probabilities'].shape != (2,)
                    or np.asarray(summary.get('probabilities')).shape != (2,)
                    or not np.allclose(arrays['probabilities'], [0, 1], atol=1e-6, rtol=0)
                    or not np.allclose(summary['probabilities'], [0, 1], atol=1e-6, rtol=0)):
                raise ValueError('Probability mismatch')
        else:
            key = 'measurements' if body['input_format'] == 'stim' else 'classical_memory'
            values = arrays[key]
            if (summary.get('shots') != 16 or summary.get('counts') != {'1': 16}
                    or values.shape != (16, 1) or values.dtype.kind not in 'bu'
                    or not np.all(values == 1)):
                raise ValueError('Sample mismatch')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Acceptance:
    def __init__(self, config, sha, *, include_28q=None, include_30q=None):
        release.validate_config(config)
        if not re.fullmatch(r'[0-9a-f]{40}', sha):
            raise ValueError('Full release SHA required')
        self.config, self.sha = config, sha
        self.include_28q = (os.environ.get('WQS_INCLUDE_28Q', '1') == '1') if include_28q is None else bool(include_28q)
        self.include_30q = (os.environ.get('WQS_INCLUDE_30Q', '0') == '1') if include_30q is None else bool(include_30q)
        if self.include_30q and not self.include_28q:
            raise ValueError('28q GPU tier must be enabled when 30q is enabled')
        self.options = config['acceptance']
        self.token = release.acceptance_token(config)
        self.http = urllib.request.build_opener(NoRedirect)
        self.jobs = {}
        self.worker_image = None
        self.cuda_worker_image = None
        self.cuda_native_sha = None
        self.gpu_30q_infra_kind = None
        self.receipt_path = Path(config['state_dir']) / ('acceptance-' + sha + '.json')

    def kube(self, *args, timeout=30):
        return release.run(['kubectl', '-n', self.config['namespace'], *args], timeout=timeout)

    def request(self, path, body=None, key=None, external=False):
        url = path if external else self.options['api_url'].rstrip('/') + path
        headers = {} if external else {'Authorization': 'Bearer ' + self.token}
        if key:
            headers['Idempotency-Key'] = key
        if body is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
        with self.http.open(req, timeout=15) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError('Oversized acceptance response')
        return data

    def probe(self, native=False):
        from qsim.release_probe import OBSERVER_REFRESH_PENDING

        role = self.config['roles']['controller' if native else 'api']
        args = ['exec', 'deployment/' + role['deployment'], '-c', role['container'], '--',
                'python', '-m', 'qsim.release_probe', '--release', self.sha,
                '--owner', self.config['smoke_owner'], '--jobs', json.dumps(self.jobs),
                '--worker-image', self.worker_image]
        if self.cuda_worker_image is not None:
            args += ['--cuda-worker-image', self.cuda_worker_image]
        if self.cuda_native_sha is not None:
            args += ['--cuda-native-sha', self.cuda_native_sha]
        if self.include_28q:
            args.append('--include-28q')
        if self.include_30q:
            args.append('--include-30q')
        if native:
            args.append('--native')
        while True:
            result = json.loads(self.kube(*args, timeout=120 if native else 30))
            if result != {'status': OBSERVER_REFRESH_PENDING}:
                return result
            time.sleep(2)

    def roles(self, expected, *, cuda_native_sha=None, include_28q=None, include_30q=None):
        want_28q = self.include_28q if include_28q is None else bool(include_28q)
        want_30q = self.include_30q if include_30q is None else bool(include_30q)
        if want_30q and not want_28q:
            raise ValueError('28q GPU tier must be enabled when 30q is enabled')
        native_sha = cuda_native_sha if cuda_native_sha is not None else self.cuda_native_sha
        cuda_image = expected.get(release.CUDA_TARGET)
        if (not isinstance(cuda_image, str) or not re.fullmatch(r'.+@sha256:[a-f0-9]{64}', cuda_image)
                or not isinstance(native_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', native_sha)):
            raise ValueError('Immutable CUDA worker image and native SHA required')
        for role, mapping in self.config['roles'].items():
            deployment = json.loads(self.kube('get', 'deployment', mapping['deployment'], '-o', 'json'))
            spec, status = deployment['spec'], deployment.get('status', {})
            image = expected[release.ROLES[role]]
            if not re.fullmatch(r'.+@sha256:[a-f0-9]{64}', image):
                raise ValueError('Immutable expected image required')
            containers = {c['name']: c for c in spec['template']['spec']['containers']}
            if role in ('api', 'controller'):
                environment = {e['name']: e.get('value') for e in containers[mapping['container']].get('env', [])}
                if environment.get('QSIM_WORKER_IMAGE') != expected['worker']:
                    raise ValueError(('API' if role == 'api' else 'Controller') + ' worker image mismatch')
                if environment.get('QSIM_CUDA_WORKER_IMAGE') != cuda_image:
                    raise ValueError(('API' if role == 'api' else 'Controller') + ' CUDA worker image mismatch')
                if environment.get('QSIM_CUDA_NATIVE_SHA256') != native_sha:
                    raise ValueError(('API' if role == 'api' else 'Controller') + ' CUDA native SHA mismatch')
            if role == 'api':
                if environment.get('QSIM_PHYSICS_ENABLED') != '1':
                    raise ValueError('Physics matrix not staged')
                if environment.get('QSIM_GPU_ROUTING_ENABLED') != '1':
                    raise ValueError('GPU routing not enabled on API')
                if want_28q:
                    if environment.get('QSIM_GPU_28Q_ENABLED') != '1':
                        raise ValueError('28q GPU tier not enabled on API')
                elif environment.get('QSIM_GPU_28Q_ENABLED', '0') == '1':
                    raise ValueError('28q GPU tier must remain disabled on API')
                if want_30q:
                    if environment.get('QSIM_GPU_30Q_ENABLED') != '1':
                        raise ValueError('30q GPU tier not enabled on API')
                    raw_30q_infra = (environment.get('QSIM_GPU_30Q_INFRA') or '').strip()
                    if not _TIER_30Q_INFRA_RE.fullmatch(raw_30q_infra):
                        raise ValueError('30q GPU infra not configured on API')
                    self.gpu_30q_infra_kind = 'k8s' if raw_30q_infra.startswith('k8s') else 'cloud'
                elif environment.get('QSIM_GPU_30Q_ENABLED', '0') == '1':
                    raise ValueError('30q GPU tier must remain disabled by default on API')
            if (spec.get('replicas') != 1 or status.get('observedGeneration', 0) < deployment['metadata']['generation']
                    or any(status.get(k) != 1 for k in ('replicas', 'readyReplicas', 'updatedReplicas', 'availableReplicas'))
                    or containers[mapping['container']]['image'] != image):
                raise ValueError('Deployment not at expected image/readiness')
            # Pinning the pod image to the immutable reference also works when
            # the runtime reports its platform manifest rather than an OCI index.
            selector = spec['selector']
            if selector.get('matchExpressions') or not selector.get('matchLabels'):
                raise ValueError('Unsupported deployment selector')
            labels = ','.join(k + '=' + v for k, v in selector['matchLabels'].items())
            pods = json.loads(self.kube('get', 'pods', '-l', labels, '-o', 'json'))['items']
            pods = [p for p in pods if not p['metadata'].get('deletionTimestamp')]
            if len(pods) != 1:
                raise ValueError('Ambiguous deployment pod')
            pod = pods[0]
            actual = next(c for c in pod['spec']['containers'] if c['name'] == mapping['container'])
            running = next(c for c in pod['status'].get('containerStatuses', []) if c['name'] == mapping['container'])
            if actual['image'] != image or not running.get('ready') or not running.get('imageID'):
                raise ValueError('Pod not running expected image')

    def execute(self):
        try:
            return self._execute()
        except BaseException:
            release.write_record(self.receipt_path, {'schema':4,'sha':self.sha,'status':'failed','job_ids':self.jobs})
            raise

    def _verify_capabilities_and_disabled_30q(self):
        expected_max = 30 if self.include_30q else (28 if self.include_28q else 26)
        caps = json.loads(self.request('/api/capabilities'))
        max_qubits = caps.get('engines', {}).get('qsim', {}).get('max_qubits')
        if type(max_qubits) is not int or max_qubits != expected_max:
            raise ValueError('Capabilities max_qubits mismatch')
        disabled_30q_verified = False
        if not self.include_30q:
            probe_30q = {
                'engine': 'qsim',
                'input_format': 'qasm3',
                'operation': 'basis_probabilities',
                'circuit': 'OPENQASM 3.0; include "stdgates.inc"; qubit[30] q; x q[0];',
                'bit_order': 'big',
                'bitstrings': ['0' * 30],
            }
            try:
                self.request('/api/jobs', probe_30q)
            except urllib.error.HTTPError as error:
                code = error.code
                error.close()
                if code != 422:
                    raise ValueError('Disabled 30q probe did not return HTTP 422') from None
                disabled_30q_verified = True
            else:
                raise ValueError('Disabled 30q probe was unexpectedly accepted')
        return max_qubits, disabled_30q_verified

    def _execute(self):
        ledger = json.loads((Path(self.config['state_dir']) / 'deployment.json').read_text())
        if ledger['sha'] != self.sha or ledger['status'] != 'deploying':
            raise ValueError('Matching active deployment ledger required')
        images = ledger.get('images', {})
        artifacts = ledger.get('artifacts', {})
        self.worker_image = images.get('worker')
        self.cuda_worker_image = images.get(release.CUDA_TARGET)
        self.cuda_native_sha = artifacts.get(release.CUDA_TARGET, {}).get('native_sha256')
        if (not isinstance(self.worker_image, str)
                or not isinstance(self.cuda_worker_image, str)
                or not isinstance(self.cuda_native_sha, str)):
            raise ValueError('Complete 4-target deployment ledger required')
        self.roles(images, cuda_native_sha=self.cuda_native_sha)
        if json.loads(self.request('/api/me')).get('id') != self.config['smoke_owner']:
            raise ValueError('Smoke credential owner mismatch')
        if json.loads(self.request('/readyz')).get('status') != 'ready':
            raise ValueError('API readiness failed')
        if json.loads(self.request(self.options['admin_health_url'], external=True)).get('status') != 'ok':
            raise ValueError('Admin health failed')
        capabilities_max_qubits, disabled_30q_verified = self._verify_capabilities_and_disabled_30q()
        before = self.probe()
        nonce = uuid.uuid4().hex
        active_cases = cases(include_gpu=True, include_28q=self.include_28q, include_30q=self.include_30q)
        pending = dict(active_cases)
        related = {};digests = {};timings = {}
        while pending:
            for name in list(pending):
                body=pending[name]
                if body is None:
                    if 'scqubits_export_for_lindblad' not in related:continue
                    body=related['scqubits_export_for_lindblad']['metadata']['lindblad_request']
                    pending[name]=body
                if name not in self.jobs:
                    release.write_record(self.receipt_path, {'schema':4,'sha':self.sha,'status':'submitting',
                        'nonce':nonce,'next_case':name,'jobs':self.jobs})
                    submitted = time.monotonic()
                    job=json.loads(self.request('/api/jobs',body,f'release:{self.sha}:{nonce}:{name}'))['id']
                    timings[name] = {
                        'submitted': submitted,
                        'admission_seconds': time.monotonic() - submitted,
                    }
                    if not re.fullmatch(r'[0-9a-f]{32}',job) or job in self.jobs.values():
                        raise ValueError('Invalid smoke job identity')
                    self.jobs[name]=job
                    release.write_record(self.receipt_path,{'schema':4,'sha':self.sha,'status':'checking','nonce':nonce,'jobs':self.jobs})
                job=self.jobs[name]
                state=json.loads(self.request('/api/jobs/'+job))
                if state.get('id')!=job:raise ValueError('Job identity mismatch')
                _verify_public_redaction(
                    state,
                    is_gpu=(name in release.ALL_GPU_CASES),
                    operation=body['operation'],
                )
                if state['status'] in ('FAILED','CANCELLED'):raise ValueError('Smoke job failed')
                if state['status']=='SUCCEEDED':
                    if name=='lindblad_mc_repeat' and 'lindblad_evolve_mc' not in related:continue
                    artifact=self.request('/api/jobs/'+job+'/result')
                    related[name]=verify_result(body,state['summary'],artifact,name=name,related=related) or {}
                    digests[name]=hashlib.sha256(artifact).hexdigest()
                    timing = timings[name]
                    timing['verified_result_seconds'] = time.monotonic() - timing.pop('submitted')
                    pending.pop(name)
            if pending:time.sleep(2)
        while not self.probe()['cleaned']:
            time.sleep(2)
        after = self.probe(native=True)
        while after.get('native_succeeded') is False:
            time.sleep(2)
            after = self.probe(native=True)
        if after['heartbeat'] <= before['heartbeat'] or after.get('native_succeeded') is not True:
            raise ValueError('No controller/native progress')
        self.roles(images, cuda_native_sha=self.cuda_native_sha)
        records=after.get('jobs',{})
        if set(records)!=set(active_cases):raise ValueError('Missing named native evidence')
        for name,record in records.items():
            if record.get('owner')!=self.config['smoke_owner'] or record.get('result_sha256')!=digests[name]:
                raise ValueError('Native/HTTP result owner or digest mismatch')
            record['mathematics_verified']=True
        gpu_cells = sorted(name for name in active_cases if name in release.ALL_GPU_CASES)
        result={'schema':4,'matrix':'cpu-physics-gpu-v1','gpu_cells':gpu_cells,'sha':self.sha,
                'worker_image':self.worker_image,'cuda_worker_image':self.cuda_worker_image,
                'cuda_native_sha':self.cuda_native_sha,'roles_healthy':sorted(release.ROLES),
                'controller_progress':True,'public_redaction_verified':True,
                'capabilities_max_qubits':capabilities_max_qubits,
                'disabled_30q_verified':disabled_30q_verified,
                'cases':{name:True for name in active_cases},'jobs':records,
                'api_timings':{
                    'method':'POST through polled terminal state and verified NPZ',
                    'cases':timings,
                }}
        if self.include_30q:
            rec_30q_kind = records['qsim_qasm3_30q_gpu_probability'].get('infra_kind')
            if rec_30q_kind not in ('k8s', 'cloud'):
                raise ValueError('30q GPU probe record missing infra_kind')
            if self.gpu_30q_infra_kind is not None and rec_30q_kind != self.gpu_30q_infra_kind:
                raise ValueError('30q GPU infra kind mismatch between deployment and probe')
            result['gpu_30q_infra_kind'] = self.gpu_30q_infra_kind or rec_30q_kind
        release.verify_acceptance(
            result, self.sha,
            include_28q=self.include_28q,
            include_30q=self.include_30q,
            worker_image=self.worker_image,
            cuda_worker_image=self.cuda_worker_image,
            cuda_native_sha=self.cuda_native_sha,
            smoke_owner=self.config['smoke_owner'],
        )
        release.write_record(self.receipt_path,{**result,'job_ids':self.jobs,'status':'verified'})
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--include-28q', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--include-30q', action='store_true', default=None)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        hook = Acceptance(
            json.loads(Path(args.config).read_text()),
            os.environ['WQS_RELEASE_SHA'],
            include_28q=args.include_28q,
            include_30q=args.include_30q,
        )
        print(json.dumps(hook.execute()))
    except Exception:
        # Neither API errors, circuit payloads, token paths nor kubectl stderr
        # belong in CI output. Keep existing jobs and admission for the operator.
        raise SystemExit('Release acceptance failed; inspect private evidence. Admission unchanged.') from None


if __name__ == '__main__':
    main()
