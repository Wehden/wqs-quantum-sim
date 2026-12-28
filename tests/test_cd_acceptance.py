import base64
import copy
import io
import json
from pathlib import Path
import time
from types import SimpleNamespace

import numpy as np
import pytest

from qsim import release_control, release_probe, settings, store
from qsim.models import Submission
from test_aer_worker import run_worker
from test_cd_release import CUDA_IMAGE, NATIVE_SHA, SHA, WORKER_IMAGE, config, sample_gpu_telemetry
from test_service import client, auth
from tools.cd import acceptance, release


@pytest.mark.parametrize('name,body', [(n,b) for n,b in acceptance.cases().items() if n in release.CIRCUIT_CASES])
def test_all_smoke_cases_pass_real_workers(tmp_path, name, body, request):
    import os
    if os.environ.get('WQS_JOINED_WORKER_IMAGE'):
        # The mandatory image lane proves circuits in the same packaged image.
        packaged=request.getfixturevalue('joined')
        identifier=complete(packaged,None,body)
        terminal=packaged.client.get('/api/jobs/'+identifier).json()
        raw=packaged.client.get('/api/jobs/'+identifier+'/result').content
        result={'status':terminal['status'],'summary':terminal['summary'],
                'artifact':base64.b64encode(raw).decode()}
    else:
        result = run_worker(tmp_path, Submission(**body).model_dump())
    assert result['status'] == 'SUCCEEDED', result
    artifact = base64.b64decode(result['artifact'])
    acceptance.verify_result(body, result['summary'], artifact)
    broken = copy.deepcopy(result['summary'])
    broken['engine'] = 'unexpected 1.0'
    with pytest.raises(ValueError):
        acceptance.verify_result(body, broken, artifact)
    with pytest.raises(Exception):
        acceptance.verify_result(body, result['summary'], b'not an NPZ')
    if body['operation'] == 'basis_probabilities':
        broken = {**result['summary'], 'probabilities': [1, 0]}
    else:
        broken = {**result['summary'], 'counts': {'0': 16}}
    with pytest.raises(ValueError):
        acceptance.verify_result(body, broken, artifact)


def test_cases_cover_release_contract_without_probability_shots():
    assert set(acceptance.cases()) == release.SMOKE_CASES | release.GPU_CASES
    assert set(acceptance.cases(include_gpu=False)) == release.SMOKE_CASES
    for body in acceptance.cases().values():
        if body and body['operation'] == 'basis_probabilities':
            assert 'shots' not in body and 'seed' not in body


def healthy_files():
    now = time.time()
    (settings.DATA / 'controller-heartbeat').write_text(str(now))
    (settings.DATA / 'skypilot-observation.json').write_text(json.dumps({
        'observed_at': now, 'queues_observed_at': now, 'queues_complete': True, 'queue_errors': []}))


def test_probe_requires_smoke_owner_fresh_observer_and_does_not_change_hold(client):
    healthy_files()
    release_control.control('hold', SHA)
    with pytest.raises(ValueError):
        release_probe.probe(SHA, 'alice', [])
    release_control.control('smoke', SHA, 'alice')
    assert release_probe.probe(SHA, 'alice', [])['cleaned']
    with pytest.raises(ValueError):
        release_probe.probe(SHA, 'bob', [])
    (settings.DATA / 'controller-heartbeat').write_text(str(time.time()-181))
    with pytest.raises(ValueError):
        release_probe.probe(SHA, 'alice', [])
    assert release_control.control('status', SHA)['release'] == SHA


@pytest.mark.parametrize('failure', [None, 'stale', 'queue_error', 'observer_error', 'incomplete'])
def test_probe_reports_only_a_fresh_queue_refresh_as_pending(client, failure):
    healthy_files()
    release_control.control('hold', SHA)
    release_control.control('smoke', SHA, 'alice')
    observation = {'observed_at': time.time(), 'queues_complete': False, 'queue_errors': []}
    if failure == 'stale':
        observation['observed_at'] -= 181
    elif failure == 'queue_error':
        observation['queue_errors'] = [{'error': 'RuntimeError'}]
    elif failure == 'observer_error':
        observation['last_error'] = 'RuntimeError'
    elif failure == 'incomplete':
        observation.pop('queue_errors')
    (settings.DATA / 'skypilot-observation.json').write_text(json.dumps(observation))
    expected = ValueError if failure else release_probe.ObserverRefreshPending
    with pytest.raises(expected):
        release_probe.probe(SHA, 'alice', [])
    assert release_control.control('status', SHA)['release'] == SHA


def test_probe_native_identity_matches_exact_job_not_other_success(client):
    healthy_files()
    release_control.control('hold', SHA)
    release_control.control('smoke', SHA, 'alice')
    job = client.post('/api/jobs', headers=auth(), json={'circuit': 'M 0'}).json()['id']
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='SUCCEEDED',cleaned=1 WHERE id=?", (job,))
        db.execute("INSERT INTO job_dispatch(job_id,cluster,launch_id) VALUES(?,'qs-test','request')", (job,))
    rows = [{'job_id': 2, 'status': 'SUCCEEDED'}]
    sky = SimpleNamespace(get=lambda value: (1, None) if value == 'request' else rows,
                          queue=lambda cluster, **kwargs: 'queue')
    with pytest.raises(ValueError):
        release_probe.probe(SHA, 'alice', [job], native=True, sky=sky)
    rows.append({'job_id': 1, 'status': 'RUNNING'})
    assert release_probe.probe(SHA, 'alice', [job], native=True, sky=sky)['native_succeeded'] is False
    rows[-1]['status'] = 'SUCCEEDED'
    assert release_probe.probe(SHA, 'alice', [job], native=True, sky=sky)['native_succeeded'] is True


def hook(tmp_path):
    conf = config(tmp_path)
    Path(conf['state_dir']).mkdir()
    conf['acceptance'] = {'api_url': 'https://api.example.invalid',
                          'admin_health_url': 'http://admin.example.invalid/healthz',
                          'token_file': str(tmp_path / 'token')}
    (tmp_path / 'token').write_text('synthetic')
    return acceptance.Acceptance(conf, SHA)


def test_hook_rejects_wrong_ledger_before_any_network(tmp_path, monkeypatch):
    verifier = hook(tmp_path)
    (Path(verifier.config['state_dir']) / 'deployment.json').write_text(json.dumps({'sha': SHA, 'status': 'failed'}))
    monkeypatch.setattr(verifier, 'request', lambda *args, **kwargs: pytest.fail('network called'))
    with pytest.raises(ValueError, match='ledger'):
        verifier.execute()


@pytest.mark.parametrize('native', [False, True])
def test_hook_rechecks_after_observer_refresh(tmp_path, monkeypatch, native):
    verifier = hook(tmp_path)
    verifier.worker_image = WORKER_IMAGE
    verifier.cuda_worker_image = CUDA_IMAGE
    verifier.cuda_native_sha = NATIVE_SHA
    evidence = {'cleaned': True, 'heartbeat': 25}
    responses = iter([{'status': release_probe.OBSERVER_REFRESH_PENDING}, evidence])
    requests = []
    pauses = []

    def kube(*args, timeout):
        requests.append((args, timeout))
        return json.dumps(next(responses))

    monkeypatch.setattr(verifier, 'kube', kube)
    monkeypatch.setattr(acceptance.time, 'sleep', pauses.append)
    assert verifier.probe(native=native) == evidence
    assert requests[0] == requests[1]
    assert ('--native' in requests[0][0]) is native
    assert '--cuda-worker-image' in requests[0][0] and CUDA_IMAGE in requests[0][0]
    assert '--cuda-native-sha' in requests[0][0] and NATIVE_SHA in requests[0][0]
    assert pauses == [2]


def test_redirects_do_not_forward_credentials():
    assert acceptance.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other.invalid') is None


def test_artifact_mismatch_fails_closed():
    artifact = io.BytesIO()
    np.savez_compressed(artifact, measurements=np.zeros((16, 1), dtype=np.uint8))
    with pytest.raises(ValueError):
        acceptance.verify_result(acceptance.cases()['clifft_stim'],
                                 {'engine': 'clifft test', 'operation': 'sample', 'shots': 16, 'counts': {'1': 16}},
                                 artifact.getvalue())


def test_deployment_generation_and_pod_readiness_are_checked(tmp_path, monkeypatch):
    verifier = hook(tmp_path)
    image = WORKER_IMAGE
    expected = {target: image for target in release.TARGETS}
    expected[release.CUDA_TARGET] = CUDA_IMAGE
    full_api_env = [
        {'name': 'QSIM_WORKER_IMAGE', 'value': image},
        {'name': 'QSIM_PHYSICS_ENABLED', 'value': '1'},
        {'name': 'QSIM_CUDA_WORKER_IMAGE', 'value': CUDA_IMAGE},
        {'name': 'QSIM_CUDA_NATIVE_SHA256', 'value': NATIVE_SHA},
        {'name': 'QSIM_GPU_ROUTING_ENABLED', 'value': '1'},
    ]
    deployment = {'metadata': {'generation': 2}, 'spec': {'replicas': 1,
        'selector': {'matchLabels': {'app': 'example'}},
        'template': {'spec': {'containers': [{'name': role, 'image': image,
            'env': list(full_api_env)} for role in release.ROLES]}}},
        'status': {'observedGeneration': 2, 'replicas': 1, 'readyReplicas': 1, 'updatedReplicas': 1, 'availableReplicas': 1}}
    pod = {'metadata': {}, 'spec': {'containers': [{'name': role, 'image': image} for role in release.ROLES]},
           'status': {'containerStatuses': [{'name': role, 'ready': True, 'imageID': image} for role in release.ROLES]}}
    monkeypatch.setattr(verifier, 'kube', lambda *args: json.dumps(deployment if args[1] == 'deployment' else {'items': [pod]}))
    verifier.roles(expected, cuda_native_sha=NATIVE_SHA)
    api = next(c for c in deployment['spec']['template']['spec']['containers'] if c['name'] == 'api')
    for previous in (None, 'worker:local', 'registry.example.invalid/old@sha256:' + 'c' * 64):
        api['env'] = [item for item in full_api_env if item['name'] != 'QSIM_WORKER_IMAGE']
        if previous is not None:
            api['env'].append({'name': 'QSIM_WORKER_IMAGE', 'value': previous})
        with pytest.raises(ValueError, match='API worker image'):
            verifier.roles(expected, cuda_native_sha=NATIVE_SHA)
    for bad_key, bad_val, match in (
        ('QSIM_CUDA_WORKER_IMAGE', 'registry.example.invalid/wrong@sha256:' + 'c' * 64, 'CUDA worker image'),
        ('QSIM_CUDA_NATIVE_SHA256', '9' * 64, 'CUDA native SHA'),
        ('QSIM_GPU_ROUTING_ENABLED', '0', 'GPU routing not enabled'),
        ('QSIM_GPU_28Q_ENABLED', '1', 'Increment 2 GPU tiers'),
        ('QSIM_GPU_30Q_ENABLED', '1', 'Increment 2 GPU tiers'),
    ):
        api['env'] = [item for item in full_api_env if item['name'] != bad_key] + [{'name': bad_key, 'value': bad_val}]
        with pytest.raises(ValueError, match=match):
            verifier.roles(expected, cuda_native_sha=NATIVE_SHA)
    api['env'] = list(full_api_env)
    deployment['status']['observedGeneration'] = 1
    with pytest.raises(ValueError):
        verifier.roles(expected, cuda_native_sha=NATIVE_SHA)
    deployment['status']['observedGeneration'] = 2
    pod['status']['containerStatuses'][0]['ready'] = False
    with pytest.raises(ValueError):
        verifier.roles(expected, cuda_native_sha=NATIVE_SHA)


from test_physics_lifecycle import joined, complete


@pytest.mark.parametrize('name',[name for name in acceptance.cases() if name in release.PHYSICS_CASES])
def test_packaged_release_physics_cases(joined,name):
    """Actual HTTP/packaged-native proof; only SkyPilot placement is synthetic."""
    inventory=acceptance.cases();related={}
    def execute(case,body):
        identifier=complete(joined,body['engine'],body)
        summary=joined.client.get('/api/jobs/'+identifier).json()['summary']
        artifact=joined.client.get('/api/jobs/'+identifier+'/result').content
        result=acceptance.verify_result(body,summary,artifact,name=case,related=related)
        related[case]=result
        return body,summary,artifact,result
    if name=='scqubits_export_lindblad':
        parent=execute('scqubits_export_for_lindblad',inventory['scqubits_export_for_lindblad'])[-1]
        body=parent['metadata']['lindblad_request']
    else:body=inventory[name]
    if name=='lindblad_mc_repeat':execute('lindblad_evolve_mc',inventory['lindblad_evolve_mc'])
    body,summary,artifact,result=execute(name,body)
    for key in ('backend','precision','engine_version'):
        altered=copy.deepcopy(summary);altered[key]='wrong'
        with pytest.raises(ValueError):acceptance.verify_result(body,altered,artifact,name=name,related=related)
    with pytest.raises(Exception):acceptance.verify_result(body,summary,b'not NPZ',name=name,related=related)
    # Mutate actual native output while retaining its exact shapes/dtypes/header.
    arrays={**result['arrays'],'metadata_json':np.asarray(json.dumps(result['metadata']))}
    numeric=next(iter(result['arrays']))
    broken={k:v.copy() for k,v in arrays.items()};broken[numeric].flat[0]=np.nan
    bad=io.BytesIO();np.savez(bad,**broken)
    with pytest.raises((ValueError,AssertionError)):
        acceptance.verify_result(body,summary,bad.getvalue(),name=name,related=related)
    broken={k:v.copy() for k,v in arrays.items()};broken[numeric].flat[0]+=1
    bad=io.BytesIO();np.savez(bad,**broken)
    with pytest.raises((ValueError,AssertionError)):
        acceptance.verify_result(body,summary,bad.getvalue(),name=name,related=related)
    if name in ('lindblad_evolve_mc','lindblad_mc_repeat'):
        # Finite, normalized, repeatable but dynamically wrong must also fail.
        broken={k:v.copy() for k,v in arrays.items()}
        broken['states'][:]=np.diag([0,1]);broken['expectations'][:]=1
        bad=io.BytesIO();np.savez(bad,**broken)
        wrong_related={**related,'lindblad_evolve_mc':{'arrays':{k:broken[k] for k in result['arrays']}}}
        with pytest.raises(AssertionError):
            acceptance.verify_result(body,summary,bad.getvalue(),name=name,related=wrong_related)


@pytest.fixture
def named_probe_jobs(client,monkeypatch):
    """Synthetic result records test probe identity only; not native math proof."""
    from qsim.physics_submission import normalize_physics_submission
    from qsim.physics_results import PhysicsExecutionResult,serialize_physics_result
    monkeypatch.setenv('QSIM_PHYSICS_ENABLED','1')
    image='registry.example.invalid/worker@sha256:'+'b'*64
    monkeypatch.setattr(settings,'WORKER_IMAGE',image)
    healthy_files();release_control.control('hold',SHA);release_control.control('smoke',SHA,'alice')
    selected={};inventory=acceptance.cases(include_gpu=False)
    handoff=inventory['lindblad_spectrum']
    for i,(name,body) in enumerate(inventory.items(),1):
        body=handoff if body is None else body
        response=client.post('/api/jobs',headers={**auth(),'Idempotency-Key':'probe-'+name},json=body)
        assert response.status_code==202,response.text
        job=response.json()['id'];selected[name]=job
        with store.connect() as db:
            context=db.execute('SELECT profile_json FROM job_dispatch WHERE job_id=?',(job,)).fetchone()
        physics=body['engine'] in ('lindblad','scqubits','josim')
        if physics:
            plan=normalize_physics_submission(body).request.admission_plan();ctx=json.loads(context[0])
            arrays={spec.name:np.zeros(spec.shape,dtype=spec.dtype) for spec in plan.result.arrays}
            metadata={k:body[k] for k in ('engine','operation','schema_version')}
            metadata.update(backend='cpu',precision={'lindblad':'complex128','scqubits':'float64/complex128','josim':'float64'}[body['engine']],
                policy_revision=plan.policy_revision,algorithm=plan.algorithm,**ctx['native_identity'])
            if 'solver' in body:metadata['solver']=body['solver']
            if name=='scqubits_export_for_lindblad':metadata['lindblad_request']=handoff
            if body['engine']=='josim':
                metadata.update(trace_names=['V(B01)','P(B01)','V(B02)','P(B02)','I(ROUT)'],
                    trace_units=['V','rad','V','rad','A'],time_units='s')
            summary,encoded=serialize_physics_result(PhysicsExecutionResult(arrays,metadata,{}),plan.result)
            artifact=base64.b64decode(encoded)
        else:summary={};artifact=b'synthetic-circuit-artifact'
        directory=settings.DATA/job;directory.mkdir(exist_ok=True);(directory/'result.npz').write_bytes(artifact)
        with store.connect() as db:
            db.execute("UPDATE jobs SET status='SUCCEEDED',cleaned=1,summary=? WHERE id=?",(json.dumps(summary),job))
            if not physics:db.execute('INSERT INTO job_dispatch(job_id) VALUES(?)',(job,))
            db.execute("UPDATE job_dispatch SET cluster=?,launch_id=?,native_job_id=? WHERE job_id=?",
                ('qs-'+'0'*20,'launch-'+str(i),i,job))
    rows=[{'job_id':i,'status':'SUCCEEDED'} for i in range(1,22)]
    resources=SimpleNamespace(cpus='2',memory='4',accelerators=None,extract_docker_image=lambda:image)
    handle=SimpleNamespace(launched_resources=resources,launched_nodes=1)
    status={'name':'qs-'+'0'*20,'status':'UP','handle':handle}
    def get(value):
        if value=='queue':return rows
        if value=='status':return [status]
        return int(value.split('-')[1]),None
    sky=SimpleNamespace(get=get,queue=lambda *a,**kw:'queue',status=lambda **kw:'status')
    return selected,image,sky,rows,status


def test_named_probe_binds_requests_profiles_artifacts_and_actual_allocations(named_probe_jobs):
    selected,image,sky,rows,status=named_probe_jobs
    result=release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)
    assert result['native_succeeded'] is True and set(result['jobs'])==set(acceptance.cases(include_gpu=False))
    row=result['jobs']['lindblad_spectrum']
    assert row['worker_image']==image and row['allocation']['backend']=='cpu'
    assert len(row['context_sha256'])==len(row['result_sha256'])==64
    status['handle'].launched_resources.extract_docker_image=lambda:'registry.example.invalid/old@sha256:'+'e'*64
    with pytest.raises(ValueError,match='profile/image'):
        release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)


@pytest.fixture
def distributed_probe_jobs(named_probe_jobs):
    selected,image,sky,rows,status=named_probe_jobs
    allocations={};events=[]
    for index,job in enumerate(selected.values(),1):
        cluster='qs-'+format(index,'020x')
        with store.connect() as db:
            db.execute('UPDATE job_dispatch SET cluster=?,native_job_id=1 WHERE job_id=?',(cluster,job))
        allocations[cluster]={**status,'name':cluster,'handle':copy.deepcopy(status['handle'])}
    queues={cluster:[{'job_id':1,'status':'SUCCEEDED'}] for cluster in allocations}
    def queue(cluster,**kwargs):
        assert kwargs=={'skip_finished':False,'all_users':True}
        events.append(('queue',cluster));return ('queue',cluster)
    def refresh(**kwargs):
        assert kwargs['all_users'] is True and kwargs['refresh'].name=='FORCE'
        events.append(('refresh',kwargs['cluster_names']));return ('refresh',)
    def get(request):
        events.append(('get',request))
        return list(reversed(list(allocations.values()))) if request[0]=='refresh' else queues[request[1]]
    sky=SimpleNamespace(queue=queue,status=refresh,get=get)
    return selected,image,sky,allocations,queues,events


def test_named_probe_checks_21_allocations_with_one_refresh(distributed_probe_jobs):
    selected,image,sky,allocations,queues,events=distributed_probe_jobs
    result=release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)
    assert result['native_succeeded'] is True and len(result['jobs'])==21
    assert {record['cluster'] for record in result['jobs'].values()}==set(allocations)
    assert all(record['native_job_id']==1 and record['native_status']=='SUCCEEDED' for record in result['jobs'].values())
    assert [event for event in events if event[0]=='refresh']==[('refresh',sorted(allocations))]
    first_read=next(index for index,event in enumerate(events) if event[0]=='get')
    assert {event[1] for event in events[:first_read] if event[0]=='queue'}==set(allocations)
    assert len([event for event in events if event[0]=='queue'])==21


@pytest.mark.parametrize('mutation',['missing','duplicate','down','image','cpu','memory','gpu','nodes','wrong-job','pending'])
def test_distributed_probe_keeps_each_allocation_and_native_job_gate(distributed_probe_jobs,mutation):
    selected,image,sky,allocations,queues,events=distributed_probe_jobs
    cluster=next(reversed(allocations));allocation=allocations[cluster];resources=allocation['handle'].launched_resources
    if mutation=='missing':allocations.pop(cluster)
    if mutation=='duplicate':allocations['duplicate']={**allocation}
    if mutation=='down':allocation['status']='STOPPED'
    if mutation=='image':resources.extract_docker_image=lambda:'registry.example.invalid/wrong@sha256:'+'e'*64
    if mutation=='cpu':resources.cpus='1'
    if mutation=='memory':resources.memory='3'
    if mutation=='gpu':resources.accelerators={'T4':1}
    if mutation=='nodes':allocation['handle'].launched_nodes=2
    if mutation=='wrong-job':queues[cluster]=[{'job_id':2,'status':'SUCCEEDED'}]
    if mutation=='pending':
        queues[cluster][0]['status']='RUNNING'
        assert release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)['native_succeeded'] is False
        return
    with pytest.raises(ValueError):
        release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)


@pytest.mark.parametrize('mutation',['request','context','owner','native-failed','native-pending','missing-cluster','unclean','duplicate-selection','extra-case','partial-selection'])
def test_named_probe_rejects_wrong_or_incomplete_evidence(named_probe_jobs,mutation):
    selected,image,sky,rows,status=named_probe_jobs
    job=selected['lindblad_spectrum']
    with store.connect() as db:
        if mutation=='request':db.execute("UPDATE jobs SET request='{}' WHERE id=?",(job,))
        if mutation=='context':db.execute("UPDATE job_dispatch SET profile_json='{}' WHERE job_id=?",(job,))
        if mutation=='owner':db.execute("UPDATE jobs SET owner='bob' WHERE id=?",(job,))
        if mutation=='unclean':db.execute('UPDATE jobs SET cleaned=0 WHERE id=?',(job,))
    if mutation=='native-failed':rows[0]['status']='FAILED_DRIVER'
    if mutation=='native-pending':
        rows[0]['status']='RUNNING'
        assert release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)['native_succeeded'] is False
        return
    if mutation=='missing-cluster':status['name']='qs-'+'f'*20
    if mutation=='duplicate-selection':selected['lindblad_spectrum']=selected['josim_sfq']
    if mutation=='extra-case':selected['arbitrary']=selected.pop('lindblad_spectrum')
    if mutation=='partial-selection':selected.pop('lindblad_spectrum')
    with pytest.raises((ValueError,KeyError)):
        release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)


def test_physics_candidate_is_restricted_to_smoke_owner_until_drained_open(client,monkeypatch):
    monkeypatch.setenv('QSIM_PHYSICS_ENABLED','1')
    monkeypatch.setattr(settings,'WORKER_IMAGE','registry.example.invalid/worker@sha256:'+'b'*64)
    release_control.control('hold',SHA)
    bodies=[acceptance.cases()[key] for key in ('lindblad_spectrum','scqubits_spectrum','josim_sfq')]
    for body in bodies:
        assert client.post('/api/jobs',headers=auth('bob'),json=body).status_code==503
    release_control.control('smoke',SHA,'alice')
    for body in bodies:
        assert client.post('/api/jobs',headers=auth('bob'),json=body).status_code==503
        assert client.post('/api/jobs',headers=auth(),json=body).status_code==202
    with pytest.raises(ValueError):release_control.control('open',SHA)
    # Admission-protocol fixture only; real math/native cleanup is proved separately.
    with store.connect() as db:db.execute("UPDATE jobs SET status='SUCCEEDED',cleaned=1")
    release_control.control('open',SHA)
    assert client.post('/api/jobs',headers=auth('bob'),json=bodies[0]).status_code==202


def test_release_probe_accepts_verified_managed_and_legacy_members(named_probe_jobs, monkeypatch):
    from qsim import controller, managed_evidence, observability
    from test_observability import managed_pod

    selected, image, sky, _, _ = named_probe_jobs
    case = 'clifft_stim'
    job = selected[case]
    scope = 'a' * 64
    name = controller.managed_job_name(scope, job, 'alice')
    cluster = managed_evidence.cluster_name(name, 91)
    with store.connect() as db:
        db.execute("UPDATE jobs SET cleaned=0 WHERE id=?", (job,))
        db.execute("UPDATE job_dispatch SET method='managed', managed_id=91, managed_scope=?, "
                   "managed_name=?, managed_image=?, managed_status='RUNNING', intent_at=? WHERE job_id=?",
                   (scope, name, image, time.time() - 4, job))
    listing = [managed_pod(name, cluster, image)]
    monkeypatch.setattr(observability, 'managed_pods', lambda _: listing)
    # A successful callback plus a native terminal row is insufficient when the
    # expected pod is still present or an image mismatch is recorded.
    observability.collect_managed()
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET managed_status='SUCCEEDED',managed_observed_at=? WHERE job_id=?",
                   (time.time(), job))
    assert not release_probe.probe(SHA, 'alice', selected, worker_image=image)['cleaned']
    with pytest.raises(ValueError, match='Completed smoke jobs required'):
        release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)
    listing.clear()
    observability.collect_managed()
    receipt = release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)
    managed = receipt['jobs'][case]
    assert managed['managed_id'] == 91 and managed['execution_mode'] == 'managed'
    assert receipt['jobs']['qsim_qasm2_sample']['native_job_id']
    assert managed['allocation']['memory_bytes'] == 4_000_000_000
    monkeypatch.setenv('QSIM_DISPATCH_MODE', 'managed')
    with pytest.raises(ValueError, match='Managed dispatch required'):
        release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)
    monkeypatch.delenv('QSIM_DISPATCH_MODE')
    with store.connect() as db:
        db.execute("UPDATE managed_allocations SET allocation_json=json_set(allocation_json,'$.runtime_digest',NULL)")
    with pytest.raises(ValueError, match='retirement unverified'):
        release_probe.probe(SHA,'alice',selected,native=True,sky=sky,worker_image=image)



def test_release_probe_requires_all_21_owned_managed_jobs_for_managed_mode(named_probe_jobs, monkeypatch):
    from qsim import controller, managed_evidence, observability
    from test_observability import managed_pod

    selected, image, _, _, _ = named_probe_jobs
    scope = 'a' * 64
    started_at = time.time() - 4
    listing = []
    with store.connect() as db:
        for native, job in enumerate(selected.values(), 100):
            name = controller.managed_job_name(scope, job, 'alice')
            listing.append(managed_pod(name, managed_evidence.cluster_name(name, native),
                                       image, uid=f'pod-for-{native}'))
            db.execute('UPDATE jobs SET cleaned=0 WHERE id=?', (job,))
            db.execute("UPDATE job_dispatch SET method='managed', managed_id=?, managed_scope=?, "
                       "managed_name=?, managed_image=?, managed_status='RUNNING', intent_at=? WHERE job_id=?",
                       (native, scope, name, image, started_at, job))
    monkeypatch.setattr(observability, 'managed_pods', lambda _: listing)
    monkeypatch.setenv('QSIM_DISPATCH_MODE', 'managed')
    observability.collect_managed()
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET managed_status='SUCCEEDED', managed_observed_at=?", (time.time(),))
    listing.clear()
    observability.collect_managed()

    class UnexpectedLegacy:
        def __getattr__(self, name):
            pytest.fail('Managed verification must not query legacy workers')

    receipt = release_probe.probe(SHA, 'alice', selected, native=True, sky=UnexpectedLegacy(), worker_image=image)
    assert len(receipt['jobs']) == 21
    assert {job['managed_id'] for job in receipt['jobs'].values()} == set(range(100, 121))
    assert all(job['execution_mode'] == 'managed' and job['retired_at'] > job['terminal_at']
               for job in receipt['jobs'].values())


def test_verify_qsim_gpu_reference_and_public_redaction():
    body = acceptance.cases()['qsim_qasm3_26q_gpu_probability']
    ref = json.loads((Path(__file__).resolve().parents[1] / 'qsim' / 'cuda_release_reference.json').read_text())
    probs = np.asarray(ref['probabilities_scale_2_26'], dtype=np.float64) / float(1 << 26)
    buf = io.BytesIO()
    np.savez_compressed(buf, bitstrings=np.asarray(body['bitstrings']), probabilities=probs)
    artifact = buf.getvalue()
    summary = {
        'engine': 'qsim 0.22.1', 'importer': 'cirq 1.6.1', 'input_format': 'qasm3',
        'operation': 'basis_probabilities', 'qubits': 26, 'bitstrings': body['bitstrings'],
        'bit_order': 'big', 'probabilities': probs.tolist(), 'precision': 'single',
        'compile_seconds': 0.2, 'execution_seconds': 0.8, 'elapsed_seconds': 1.0,
    }
    verified = acceptance.verify_result(body, summary, artifact, name='qsim_qasm3_26q_gpu_probability')
    assert verified['reference_sha256'] == ref['source_artifact_sha256']

    # Perturbation beyond scaled tolerance fails.
    bad_probs = probs.copy()
    bad_probs[0] += 0.01 / float(1 << 26)
    bad_buf = io.BytesIO()
    np.savez_compressed(bad_buf, bitstrings=np.asarray(body['bitstrings']), probabilities=bad_probs)
    with pytest.raises(ValueError, match='parity'):
        acceptance.verify_result(
            body, {**summary, 'probabilities': bad_probs.tolist()}, bad_buf.getvalue(),
            name='qsim_qasm3_26q_gpu_probability',
        )

    # Public redaction accepts clean public job payload and rejects leaked fields/values.
    clean = {
        'id': '1' * 32, 'name': '', 'status': 'SUCCEEDED',
        'created': 1.0, 'updated': 2.0, 'error': None, 'summary': summary,
    }
    acceptance._verify_public_redaction(clean, is_gpu=True)
    for bad in (
        {**clean, 'gpu_telemetry': sample_gpu_telemetry()},
        {**clean, 'summary': {**summary, 'accelerator_model': 'RTX 5080'}},
        {**clean, 'summary': {**summary, 'extra_field': 1}},
        {**clean, 'error': 'failed on RTX5080'},
        {**clean, 'error': 'image registry.example.invalid/w@sha256:' + 'a' * 64},
        {**clean, 'error': 'device GPU-1234abcd'},
        {**clean, 'error': 'module qsim_cuda error'},
    ):
        with pytest.raises(ValueError):
            acceptance._verify_public_redaction(bad, is_gpu=True)


def test_release_probe_verifies_schema4_cpu_and_gpu_managed_jobs(named_probe_jobs, client, monkeypatch):
    from qsim import controller, managed_evidence, observability
    from test_observability import managed_pod

    selected, image, _, _, _ = named_probe_jobs
    monkeypatch.setenv('QSIM_GPU_ROUTING_ENABLED', '1')
    monkeypatch.setenv('QSIM_CUDA_WORKER_IMAGE', CUDA_IMAGE)
    monkeypatch.setenv('QSIM_CUDA_NATIVE_SHA256', NATIVE_SHA)
    gpu_case = 'qsim_qasm3_26q_gpu_probability'
    gpu_body = acceptance.cases()[gpu_case]
    resp = client.post('/api/jobs', headers={**auth(), 'Idempotency-Key': 'probe-' + gpu_case}, json=gpu_body)
    assert resp.status_code == 202, resp.text
    gpu_job = resp.json()['id']
    selected = {**selected, gpu_case: gpu_job}
    (settings.DATA / gpu_job).mkdir(exist_ok=True)
    (settings.DATA / gpu_job / 'result.npz').write_bytes(b'synthetic-gpu-artifact')
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='SUCCEEDED', cleaned=0, summary='{}' WHERE id=?", (gpu_job,))
        db.execute("UPDATE job_dispatch SET gpu_telemetry_json=? WHERE job_id=?",
                   (json.dumps(sample_gpu_telemetry()), gpu_job))

    scope = 'a' * 64
    started_at = time.time() - 4
    listing = []
    with store.connect() as db:
        for native, (case_name, job_id) in enumerate(selected.items(), 200):
            name = controller.managed_job_name(scope, job_id, 'alice')
            is_gpu = case_name == gpu_case
            pod_image = CUDA_IMAGE if is_gpu else image
            pod = managed_pod(
                name, managed_evidence.cluster_name(name, native), pod_image,
                uid=f'pod-for-{native}',
                gpu=is_gpu,
            )
            listing.append(pod)
            db.execute('UPDATE jobs SET cleaned=0 WHERE id=?', (job_id,))
            db.execute(
                "UPDATE job_dispatch SET method='managed', managed_id=?, managed_scope=?, "
                "managed_name=?, managed_image=?, managed_status='RUNNING', intent_at=? WHERE job_id=?",
                (native, scope, name, pod_image, started_at, job_id),
            )

    monkeypatch.setattr(observability, 'managed_pods', lambda _: listing)
    monkeypatch.setenv('QSIM_DISPATCH_MODE', 'managed')
    observability.collect_managed()
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET managed_status='SUCCEEDED', managed_observed_at=?", (time.time(),))
    # Unretired GPU pod fails cleaned check.
    assert not release_probe.probe(
        SHA, 'alice', selected, worker_image=image,
        cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
    )['cleaned']
    listing.clear()
    observability.collect_managed()

    receipt = release_probe.probe(
        SHA, 'alice', selected, native=True, worker_image=image,
        cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
    )
    assert receipt['schema'] == 4
    assert receipt['gpu_cells'] == [gpu_case]
    assert len(receipt['jobs']) == 22
    gpu_rec = receipt['jobs'][gpu_case]
    assert gpu_rec['worker_image'] == CUDA_IMAGE
    assert gpu_rec['allocation']['gpus'] == 1
    assert gpu_rec['allocation']['backend'] == 'cuda'
    assert gpu_rec['gpu_telemetry']['native_module'] == 'qsimcirq.qsim_cuda'
    assert gpu_rec['gpu_telemetry']['native_sha256'] == NATIVE_SHA

    # Negative checks: missing telemetry, wrong native SHA, wrong GPU allocation, CPU telemetry leak.
    with pytest.raises(ValueError, match='GPU image/context mismatch'):
        release_probe.probe(
            SHA, 'alice', selected, native=True, worker_image=image,
            cuda_worker_image=CUDA_IMAGE, cuda_native_sha='9' * 64,
        )
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET gpu_telemetry_json=NULL WHERE job_id=?", (gpu_job,))
    with pytest.raises(ValueError, match='telemetry'):
        release_probe.probe(
            SHA, 'alice', selected, native=True, worker_image=image,
            cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
        )
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET gpu_telemetry_json=? WHERE job_id=?",
                   (json.dumps(sample_gpu_telemetry()), gpu_job))
        db.execute("UPDATE managed_allocations SET allocation_json=json_set(allocation_json,'$.gpus',0) WHERE job_id=?",
                   (gpu_job,))
    with pytest.raises(ValueError, match='retirement unverified'):
        release_probe.probe(
            SHA, 'alice', selected, native=True, worker_image=image,
            cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
        )
    with store.connect() as db:
        db.execute("UPDATE managed_allocations SET allocation_json=json_set(allocation_json,'$.gpus',1) WHERE job_id=?",
                   (gpu_job,))
        db.execute("UPDATE job_dispatch SET gpu_telemetry_json=? WHERE job_id=?",
                   (json.dumps(sample_gpu_telemetry()), selected['qsim_qasm3_probability']))
    with pytest.raises(ValueError, match='Unexpected GPU telemetry'):
        release_probe.probe(
            SHA, 'alice', selected, native=True, worker_image=image,
            cuda_worker_image=CUDA_IMAGE, cuda_native_sha=NATIVE_SHA,
        )
