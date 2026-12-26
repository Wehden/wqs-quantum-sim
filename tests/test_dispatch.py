import base64
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Event, current_thread
import time
from types import SimpleNamespace
import numpy as np
import pytest
from qsim import controller, settings, store
from test_service import client, submit, auth, callback

class CapacityError(Exception): pass
class GoneError(Exception): pass

class Sky:
    exceptions = SimpleNamespace(ResourcesUnavailableError=CapacityError, ClusterNotUpError=GoneError, ClusterDoesNotExist=GoneError)
    Task = SimpleNamespace(from_yaml_config=lambda config: config)
    def __init__(self):
        self.calls=[]; self.requests={}; self.errors={}; self.results={}
    def send(self, kind, cluster, task=None):
        rid=str(len(self.requests)+1)
        self.requests[rid]=SimpleNamespace(request_id=rid,name='sky.'+kind,created_at=time.time(),cluster_name=cluster,status=SimpleNamespace(value='RUNNING'))
        self.calls.append((kind,cluster,task,rid))
        return rid
    def launch(self, task, cluster_name, **kw): return self.send('launch',cluster_name,task)
    def exec(self, task, cluster_name): return self.send('exec',cluster_name,task)
    def queue(self, cluster, **kw):
        rid=self.send('queue',cluster);self.results[rid]=[];return rid
    def down(self, cluster): return self.send('down',cluster)
    def api_cancel(self, rid, **kw):
        self.requests[rid].status.value='CANCELLED'
        return self.send('cancel',self.requests[rid].cluster_name)
    def api_status(self,request_ids=None,cluster_name=None,**kw):
        return [r for r in self.requests.values() if (not request_ids or r.request_id in request_ids) and (not cluster_name or r.cluster_name==cluster_name)]
    def get(self,rid):
        if rid in self.errors: raise self.errors[rid]
        assert self.requests[rid].status.value in ('SUCCEEDED','FAILED','CANCELLED')
        return self.results.get(rid)
    def finish(self,rid,error=None):
        self.requests[rid].status.value='FAILED' if error else 'SUCCEEDED'
        if error:self.errors[rid]=error

@pytest.fixture
def sky(monkeypatch):
    fake=Sky();monkeypatch.setattr(controller,'sky_client',lambda:fake);return fake

def status(client,job):return client.get('/api/jobs/'+job,headers=auth()).json()['status']
def dispatch(job):
    with store.connect() as db:return db.execute('SELECT * FROM job_dispatch WHERE job_id=?',(job,)).fetchone()

def test_concurrent_launches_and_restart(client,sky):
    jobs=[submit(client) for _ in range(4)]
    controller.tick()
    assert [c[0] for c in sky.calls]==['launch']*4
    assert all(status(client,j)=='LAUNCHING' for j in jobs)
    controller.tick()
    assert len(sky.calls)==4

def test_capacity_queues_cleans_and_retries_same_identity(client,sky):
    job=submit(client);controller.tick();rid=dispatch(job)['launch_id']
    sky.finish(rid,CapacityError());controller.tick()
    assert status(client,job)=='QUEUED'
    controller.tick();down=dispatch(job)['down_id'];assert down
    controller.tick();assert len(sky.calls)==2
    sky.finish(down);controller.tick()
    assert (settings.DATA/job/'callback-token').exists()
    controller.tick();assert len(sky.calls)==2
    controller.save_dispatch(job,retry_after=0);controller.tick()
    assert sky.calls[-1][0]=='launch'
    assert status(client,job)=='LAUNCHING'

def test_non_capacity_failure_and_cleanup_retry(client,sky):
    job=submit(client);controller.tick();sky.finish(dispatch(job)['launch_id'],ValueError())
    controller.tick();assert status(client,job)=='FAILED'
    controller.tick();sky.finish(dispatch(job)['down_id'],ValueError())
    controller.tick();assert dispatch(job)['down_id'] is None
    controller.save_dispatch(job,retry_after=0);controller.tick()
    sky.finish(dispatch(job)['down_id']);controller.tick()
    assert not (settings.DATA/job/'callback-token').exists()

def test_warm_reuse_and_job_credentials(client,sky):
    first=submit(client);controller.tick();sky.finish(dispatch(first)['launch_id'])
    with store.connect() as db:db.execute("UPDATE jobs SET status='SUCCEEDED' WHERE id=?",(first,))
    second=submit(client);controller.tick()
    assert sky.calls[-1][0]=='exec'
    assert sky.calls[-1][1]==sky.calls[0][1]
    assert sky.calls[-1][2]['envs']['QSIM_JOB_URL'].endswith(second)
    assert sky.calls[-1][2]['envs']['QSIM_JOB_TOKEN'] != sky.calls[0][2]['envs']['QSIM_JOB_TOKEN']
    third=submit(client);controller.tick()
    assert sky.calls[-1][0]=='launch' # busy worker cannot be assigned twice

def test_lost_ack_reconciles_without_duplicate(client,sky,monkeypatch):
    original=sky.launch
    def lost(*a,**kw):original(*a,**kw);raise TimeoutError()
    monkeypatch.setattr(sky,'launch',lost)
    job=submit(client);controller.tick()
    assert dispatch(job)['intent']=='launch'
    controller.tick()
    assert dispatch(job)['launch_id']=='1'
    controller.tick();assert len(sky.calls)==1

def test_cancel_settles_launch_before_teardown(client,sky):
    job=submit(client);controller.tick()
    client.post('/api/jobs/'+job+'/cancel',headers=auth());controller.tick()
    assert sky.calls[-1][0]=='cancel'
    controller.tick();assert sky.calls[-1][0]=='down'
    sky.finish(dispatch(job)['down_id']);controller.tick()
    assert client.delete('/api/jobs/'+job,headers=auth('bob')).status_code==404
    assert client.delete('/api/jobs/'+job,headers=auth()).status_code==204

def test_long_running_legacy_job_has_no_deadline(client,sky):
    job=submit(client)
    with store.connect() as db:db.execute("UPDATE jobs SET status='RUNNING',started=? WHERE id=?",(time.time(),job))
    controller.tick();assert not sky.calls
    with store.connect() as db:db.execute('UPDATE jobs SET started=? WHERE id=?',(time.time()-1300,job))
    controller.tick();assert status(client,job)=='RUNNING';assert not sky.calls

def test_saturated_job_does_not_block_other_dispatch(client,sky):
    first=submit(client);controller.tick()
    sky.finish(dispatch(first)['launch_id'],CapacityError());controller.tick()
    second=submit(client);controller.tick()
    assert status(client,first)=='QUEUED'
    assert status(client,second)=='LAUNCHING'
    assert sky.calls[-1][0]=='launch'

def test_old_worker_can_be_reused_after_long_job(client,sky):
    first=submit(client);controller.tick();sky.finish(dispatch(first)['launch_id'])
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='SUCCEEDED' WHERE id=?",(first,))
        db.execute('UPDATE worker_pool SET created=?',(time.time()-850,))
    controller.tick();submit(client);controller.tick()
    assert [c[0] for c in sky.calls]==['launch','exec']

def test_cancel_during_capacity_retry_never_requeues(client,sky):
    job=submit(client);controller.tick();sky.finish(dispatch(job)['launch_id'],CapacityError())
    controller.tick();client.post('/api/jobs/'+job+'/cancel',headers=auth())
    controller.tick();sky.finish(dispatch(job)['down_id']);controller.tick()
    assert status(client,job)=='CANCELLED'
    assert client.delete('/api/jobs/'+job,headers=auth()).status_code==204


def test_sdk_string_status(sky):
    rid=sky.send('launch','test')
    sky.requests[rid].status='SUCCEEDED'
    assert controller.request_state(sky,rid)=='SUCCEEDED'

def test_absent_partial_cluster_finishes_capacity_cleanup(client,sky):
    job=submit(client);controller.tick();sky.finish(dispatch(job)['launch_id'],CapacityError())
    controller.tick();controller.tick();sky.finish(dispatch(job)['down_id'],GoneError())
    controller.tick()
    assert dispatch(job)['retry_pending']==0
    assert status(client,job)=='QUEUED'


def test_active_job_survives_two_days_then_completes_and_reuses_worker(client,sky,monkeypatch):
    job=submit(client);controller.tick();rid=dispatch(job)['launch_id']
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='RUNNING' WHERE id=?",(job,))
    future=time.time()+2*86400
    monkeypatch.setattr(controller.time,'time',lambda:future)
    controller.tick()
    assert status(client,job)=='RUNNING'
    assert [c[0] for c in sky.calls]==['launch']
    with store.connect() as db:
        assert db.execute('SELECT job_id FROM worker_pool').fetchone()['job_id']==job
        db.execute("UPDATE jobs SET status='SUCCEEDED' WHERE id=?",(job,))
    sky.finish(rid);controller.tick()
    with store.connect() as db:
        assert db.execute('SELECT cleaned FROM jobs WHERE id=?',(job,)).fetchone()['cleaned']==1
    submit(client);controller.tick()
    assert [c[0] for c in sky.calls]==['launch','exec']


def test_ambiguous_submission_does_not_expire_or_duplicate(client,sky,monkeypatch):
    def lost(*args,**kwargs):raise TimeoutError()
    monkeypatch.setattr(sky,'launch',lost)
    job=submit(client);controller.tick()
    future=time.time()+2*86400
    monkeypatch.setattr(controller.time,'time',lambda:future)
    controller.tick()
    assert status(client,job)=='LAUNCHING'
    assert dispatch(job)['intent']=='launch'
    assert not sky.calls


def idle_worker(client, sky):
    job=submit(client);controller.tick();sky.finish(dispatch(job)['launch_id'])
    with store.connect() as db: db.execute("UPDATE jobs SET status='SUCCEEDED' WHERE id=?",(job,))
    controller.tick()
    return job,sky.calls[0][1]


def pool(cluster):
    with store.connect() as db:
        return db.execute('SELECT * FROM worker_pool WHERE cluster=?',(cluster,)).fetchone()


def test_expired_idle_worker_is_retained_until_native_teardown_ack(client,sky):
    job,cluster=idle_worker(client,sky)
    with store.connect() as db: db.execute('UPDATE worker_pool SET released=?',(time.time()-700,))
    controller.tick()
    assert pool(cluster) is not None
    assert pool(cluster)['retired']==1
    assert sky.calls[-1][0]=='queue'
    sky.finish(sky.calls[-1][3]);controller.tick()
    assert sky.calls[-1][0]=='down'
    down=sky.calls[-1][3]
    controller.tick();assert sky.calls[-1][3]==down
    assert pool(cluster) is not None
    sky.finish(down);controller.tick()
    assert pool(cluster) is None
    assert status(client,job)=='SUCCEEDED'


def test_obsolete_image_retires_only_idle_workers(client,sky,monkeypatch):
    first,cluster=idle_worker(client,sky)
    busy=submit(client);controller.tick()
    assert dispatch(busy)['cluster']==cluster
    monkeypatch.setattr(settings,'WORKER_IMAGE','other-tested-image')
    controller.tick()
    assert pool(cluster)['retired']==0
    assert not [c for c in sky.calls if c[0] in ('queue','down')]
    sky.finish(dispatch(busy)['launch_id'])
    with store.connect() as db: db.execute("UPDATE jobs SET status='SUCCEEDED' WHERE id=?",(busy,))
    controller.tick();controller.tick()
    assert pool(cluster)['retired']==1
    assert sky.calls[-1][0]=='queue'


def expired_worker(client,sky):
    job,cluster=idle_worker(client,sky)
    with store.connect() as db: db.execute('UPDATE worker_pool SET released=?',(time.time()-700,))
    controller.tick()
    return job,cluster,sky.calls[-1][3]


@pytest.mark.parametrize('native_status',['INIT','PENDING','SETTING_UP','RUNNING','UNKNOWN'])
def test_retirement_waits_for_nonterminal_or_unknown_native_work(client,sky,native_status):
    _,cluster,check=expired_worker(client,sky)
    sky.results[check]=[{'status':native_status}];sky.finish(check);controller.tick()
    assert pool(cluster) is not None
    assert not [c for c in sky.calls if c[0]=='down']
    assert pool(cluster)['retire_check_id'] is None
    controller.tick();assert sky.calls[-1][3]==check


def test_retirement_waits_for_pending_native_dispatch_even_with_empty_queue(client,sky):
    _,cluster,check=expired_worker(client,sky)
    sky.finish(check);sky.send('exec',cluster)
    controller.tick()
    assert not [c for c in sky.calls if c[0]=='down']
    assert pool(cluster)['retire_check_id'] is None


def test_retirement_lost_ack_reconciles_once_and_survives_job_deletion(client,sky,monkeypatch):
    job,cluster,check=expired_worker(client,sky);sky.finish(check)
    original=sky.down
    def lost(name):
        original(name);raise TimeoutError('private diagnostic must not escape')
    monkeypatch.setattr(sky,'down',lost)
    controller.tick()
    assert pool(cluster)['retire_intent_at'] is not None
    assert pool(cluster)['retire_down_id'] is None
    assert client.delete('/api/jobs/'+job,headers=auth()).status_code==204
    controller.tick()
    down=pool(cluster)['retire_down_id'];assert down
    assert len([c for c in sky.calls if c[0]=='down'])==1
    sky.finish(down);controller.tick()
    assert pool(cluster) is None


def test_retirement_failed_teardown_rechecks_then_retries(client,sky):
    _,cluster,check=expired_worker(client,sky);sky.finish(check);controller.tick()
    down=pool(cluster)['retire_down_id'];sky.finish(down,ValueError('failed teardown'))
    controller.tick()
    assert pool(cluster) is not None
    assert pool(cluster)['retire_down_id'] is None
    before=len(sky.calls);controller.tick();assert len(sky.calls)==before
    with store.connect() as db: db.execute('UPDATE worker_pool SET retire_retry_after=0')
    controller.tick();check=pool(cluster)['retire_check_id'];sky.finish(check);controller.tick()
    assert len([c for c in sky.calls if c[0]=='down'])==2
    sky.finish(pool(cluster)['retire_down_id']);controller.tick()
    assert pool(cluster) is None


@pytest.mark.parametrize('operation',['queue','down'])
def test_retirement_accepts_confirmed_absent_cluster(client,sky,operation):
    _,cluster,check=expired_worker(client,sky)
    if operation=='down':
        sky.finish(check);controller.tick();check=pool(cluster)['retire_down_id']
    sky.finish(check,GoneError());controller.tick()
    assert pool(cluster) is None


def test_retirement_does_not_block_new_dispatch_or_reuse_retiring_worker(client,sky):
    _,cluster,check=expired_worker(client,sky)
    job=submit(client);controller.tick()
    assert dispatch(job)['cluster']!=cluster
    assert dispatch(job)['method']=='launch'
    assert pool(cluster)['retire_check_id']==check


def test_inconsistent_idle_record_does_not_retire_an_active_job(client,sky):
    job=submit(client);controller.tick();cluster=dispatch(job)['cluster']
    with store.connect() as db:
        db.execute('UPDATE worker_pool SET job_id=NULL,released=?,image=NULL',(time.time()-700,))
    controller.tick()
    assert pool(cluster)['retired']==0
    assert not [c for c in sky.calls if c[0] in ('queue','down')]


def test_legacy_pool_migration_keeps_ownership_and_adds_retirement_state(tmp_path,monkeypatch):
    import sqlite3
    data=tmp_path/'legacy';data.mkdir();monkeypatch.setattr(settings,'DATA',data)
    with sqlite3.connect(data/'jobs.sqlite3') as db:
        db.execute('CREATE TABLE worker_pool (cluster TEXT PRIMARY KEY,job_id TEXT UNIQUE,'
                   'created REAL NOT NULL,released REAL,retired INTEGER NOT NULL DEFAULT 0)')
        db.execute('INSERT INTO worker_pool VALUES (?,?,?,?,?)',('owned-worker',None,1,2,0))
    store.init();row=pool('owned-worker')
    assert row['created']==1 and row['released']==2 and row['retired']==0
    assert row['retire_check_id'] is None and row['retire_down_id'] is None
    assert row['retire_intent_at'] is None and row['retire_retry_after']==0


@pytest.mark.parametrize('operation',['queue','down'])
def test_retirement_handles_synchronously_absent_cluster(client,sky,monkeypatch,operation):
    _,cluster,check=expired_worker(client,sky)
    def gone(*args,**kwargs): raise GoneError()
    monkeypatch.setattr(sky,operation,gone)
    if operation=='queue':
        with store.connect() as db: db.execute('UPDATE worker_pool SET retire_check_id=NULL')
    else: sky.finish(check)
    controller.tick()
    assert pool(cluster) is None


def test_retirement_never_adopts_an_unrelated_teardown_ack(client,sky,monkeypatch):
    _,cluster,check=expired_worker(client,sky);sky.finish(check)
    def lost(*args,**kwargs): raise TimeoutError()
    monkeypatch.setattr(sky,'down',lost)
    controller.tick()
    unrelated=sky.send('down','unrelated-worker');sky.finish(unrelated)
    original=sky.api_status
    monkeypatch.setattr(sky,'api_status',lambda **kw:original(request_ids=kw.get('request_ids')))
    controller.tick()
    assert pool(cluster)['retire_down_id'] is None
    assert pool(cluster)['retire_intent_at'] is not None


class ManagedTransport:
    def __init__(self):
        self.calls = []
        self.queue_rows = []
        self.launch_error = None
        self.queue_error = None
        self.launch_output = {'job_ids': [71]}
        self.on_launch = None

    def __call__(self, args, **kwargs):
        action = args[2]
        assert args[:3] == ['sky', 'jobs', action]
        assert args[3:5] == ['--config', 'active_workspace=default']
        assert kwargs['env']['SKYPILOT_API_SERVER_ENDPOINT'] == 'https://sky.example.invalid'
        assert kwargs['env']['SKYPILOT_USER_ID'] == '16b12ac3'
        assert 'timeout' not in kwargs
        assert '--all-users' not in args
        self.calls.append(action)
        if action == 'launch':
            self.on_launch(args, kwargs['env'])
            if self.launch_error:
                raise self.launch_error
            return SimpleNamespace(stdout=json.dumps(self.launch_output))
        assert 'QSIM_JOB_TOKEN' not in kwargs['env']
        if action == 'queue':
            assert args[5:] == ['--all', '--output', 'json']
            if self.queue_error:
                raise self.queue_error
            return SimpleNamespace(stdout=json.dumps(self.queue_rows))
        assert action == 'cancel'
        assert args[5:] == ['--yes', '71']
        return SimpleNamespace(stdout='')


@pytest.fixture
def managed_transport(monkeypatch):
    fake = ManagedTransport()
    monkeypatch.setattr(controller.subprocess, 'run', fake)
    monkeypatch.setattr(settings, 'WORKER_IMAGE', 'registry.example.invalid/wqs@sha256:' + 'f' * 64)
    return fake


@pytest.fixture
def managed_cli():
    return controller.ManagedCLI('https://sky.example.invalid', 'default', '16b12ac3', 'test-wqs')


def test_installed_managed_jobs_cli_contract(monkeypatch, managed_cli):
    """Check the controller's actual argv against SkyPilot without invoking a job."""
    from sky.client.cli.command import cli

    calls = []

    def check(args, **kwargs):
        action = args[2]
        command = cli.commands['jobs'].commands[action]
        options = {name: p for p in command.params for name in p.opts + p.secondary_opts}
        assert all(arg in options for arg in args[3:] if arg.startswith('--'))
        if '--output' in args:
            assert args[args.index('--output') + 1] in options['--output'].type.choices
        calls.append(action)
        return SimpleNamespace(stdout='{"job_ids":[71]}' if action == 'launch' else '[]')

    monkeypatch.setattr(controller.subprocess, 'run', check)
    assert managed_cli.submit('wqs-' + 'a'*24, 'run: true', token='test-only') == 71
    assert managed_cli.queue() == []
    managed_cli.logs(71)
    managed_cli.cancel(71)
    assert calls == ['launch', 'queue', 'logs', 'cancel']


def managed_tick(cli, *, new=True):
    """Run both background operations to completion for deterministic assertions."""
    dispatcher = controller.ManagedDispatcher(cli)
    controller.tick(dispatcher, route_managed=new)
    for thread in (dispatcher.observation, *dispatcher.submissions):
        if thread is not None:
            thread.join(5)
            assert not thread.is_alive()


def managed_row(job, **overrides):
    return {
        'job_name': dispatch(job)['managed_name'], 'job_id': 71, 'task_id': 0,
        'workspace': 'default', 'user_hash': None, 'status': 'PENDING', **overrides,
    }


def assert_managed_task(job, args, env):
    intent = dispatch(job)
    assert intent['intent'] == 'managed_launch'
    assert intent['method'] == 'managed'
    assert args[5:-1] == ['--yes', '--detach-run', '--output', 'json', '--name',
                         intent['managed_name'], '--secret', 'QSIM_JOB_TOKEN']
    token = callback(job)['Authorization'].removeprefix('Bearer ')
    assert env['QSIM_JOB_TOKEN'] == token
    payload = Path(args[-1]).read_text()
    assert token not in payload and all(token not in arg for arg in args)
    assert hashlib.sha256(payload.encode()).hexdigest() == intent['managed_task_digest']
    image = settings.WORKER_IMAGE
    assert intent['managed_image'] == image
    task = json.loads(payload)
    assert task['resources']['image_id'] == 'docker:' + image
    assert task['resources']['cpus'] == 2
    assert task['resources']['memory'] == 4
    assert task['envs']['QSIM_JOB_URL'].endswith('/internal/jobs/' + job)
    assert 'QSIM_JOB_TOKEN' not in task['envs']
    assert 'accelerators' not in task['resources']


def test_managed_submit_and_http_replay(client, sky, managed_cli, managed_transport):
    headers = {**auth(), 'Idempotency-Key': 'one-execution'}
    request = {'circuit': 'H 0\nM 0', 'seed': 42}
    job = client.post('/api/jobs', headers=headers, json=request).json()['id']
    managed_transport.on_launch = lambda args, env: assert_managed_task(job, args, env)
    managed_tick(managed_cli)
    assert status(client, job) == 'LAUNCHING'
    assert dispatch(job)['managed_id'] == 71
    assert dispatch(job)['managed_status'] is None
    assert client.post('/api/jobs', headers=headers, json=request).json()['id'] == job
    managed_transport.queue_rows = [managed_row(job, status='RUNNING', submitted_at=4,
                                                 start_at=5, job_duration=1, end_at=None)]
    managed_tick(managed_cli)
    assert status(client, job) == 'RUNNING'
    assert json.loads(dispatch(job)['managed_timing_json']) == {
        'submitted_at': 4, 'start_at': 5, 'job_duration': 1,
    }
    assert dispatch(job)['managed_status'] == 'RUNNING'
    assert dispatch(job)['managed_observed_at'] is not None
    assert dispatch(job)['intent'] is None
    assert managed_transport.calls == ['launch', 'queue']
    assert not sky.calls


@pytest.mark.parametrize('loss', ['process_error', 'bad_ack'])
def test_managed_restart_after_lost_response_and_delayed_visibility(
    client, sky, managed_cli, managed_transport, loss, caplog,
):
    job = submit(client)
    secret = callback(job)['Authorization'].removeprefix('Bearer ')
    managed_transport.on_launch = lambda args, env: assert_managed_task(job, args, env)
    if loss == 'process_error':
        managed_transport.launch_error = subprocess.CalledProcessError(1, ['sky'], stderr=secret)
    else:
        managed_transport.launch_output = {'job_ids': [71, 72]}
    managed_tick(managed_cli)
    assert not dispatch(job)['managed_id']
    assert dispatch(job)['intent'] == 'managed_launch'
    assert secret not in caplog.text

    managed_transport.queue_error = OSError('unavailable')
    managed_tick(managed_cli)
    managed_transport.queue_error = None
    managed_tick(managed_cli)
    assert dispatch(job)['intent'] == 'managed_launch'
    assert status(client, job) == 'LAUNCHING'
    managed_transport.queue_rows = [managed_row(job)]
    managed_tick(managed_cli, new=False)
    assert dispatch(job)['managed_id'] == 71
    assert dispatch(job)['intent'] is None
    assert managed_transport.calls == ['launch', 'queue', 'queue', 'queue']
    assert not sky.calls


@pytest.mark.parametrize('ambiguity', ['name', 'id', 'workspace', 'owner', 'group', 'child', 'ack'])
def test_managed_ambiguous_queue_cannot_cancel(
    client, sky, managed_cli, managed_transport, ambiguity,
):
    job = submit(client)
    managed_transport.on_launch = lambda args, env: None
    managed_tick(managed_cli)
    assert client.post('/api/jobs/' + job + '/cancel', headers=auth('bob')).status_code == 404
    assert status(client, job) == 'LAUNCHING'
    assert client.post('/api/jobs/' + job + '/cancel', headers=auth()).status_code == 202
    valid = managed_row(job)
    malformed = {
        'name': [valid, {**valid, 'job_id': 72}],
        'id': [valid, {**valid, 'job_name': 'foreign-job'}],
        'workspace': [{**valid, 'workspace': 'other'}],
        'owner': [{**valid, 'user_hash': 'other'}],
        'group': [{**valid, 'is_job_group': True}],
        'child': [{**valid, 'parent_job_id': 73}],
        'ack': [{**valid, 'job_id': 72}],
    }
    managed_transport.queue_rows = malformed[ambiguity]
    managed_tick(managed_cli)
    assert dispatch(job)['managed_status'] is None
    assert managed_transport.calls == ['launch', 'queue']

    managed_transport.queue_rows = [valid]
    managed_tick(managed_cli)
    assert managed_transport.calls == ['launch', 'queue', 'queue', 'cancel']
    managed_transport.queue_rows = [managed_row(job, status='CANCELLING')]
    managed_tick(managed_cli)
    managed_transport.queue_rows = [managed_row(job, status='CANCELLED')]
    managed_tick(managed_cli)
    managed_tick(managed_cli)
    assert dispatch(job)['managed_status'] == 'CANCELLED'
    assert managed_transport.calls.count('cancel') == 1
    assert client.delete('/api/jobs/' + job, headers=auth()).status_code == 409
    assert not sky.calls


def test_managed_cancel_after_restart_and_scope_mismatch(client, sky, managed_cli, managed_transport):
    job = submit(client)
    managed_transport.on_launch = lambda args, env: None
    managed_transport.launch_output = {'job_ids': []}
    managed_tick(managed_cli)
    client.post('/api/jobs/' + job + '/cancel', headers=auth())
    managed_transport.queue_rows = [managed_row(job)]
    other = controller.ManagedCLI(managed_cli.endpoint, managed_cli.workspace, managed_cli.owner, 'other')
    managed_tick(other, new=False)
    controller.tick()
    assert managed_transport.calls == ['launch']
    managed_tick(managed_cli, new=False)
    assert dispatch(job)['managed_id'] == 71
    assert managed_transport.calls == ['launch', 'queue', 'cancel']
    assert not sky.calls


@pytest.mark.parametrize('state,callback_result,expected,error', [
    ('SUCCEEDED', True, 'SUCCEEDED', None),
    ('FAILED_SETUP', True, 'SUCCEEDED', None),
    ('SUCCEEDED', False, 'FAILED', 'SkyPilot managed job ended without a committed result'),
    ('FAILED_SETUP', False, 'FAILED', 'SkyPilot managed job setup failed'),
    ('CANCELLED', False, 'CANCELLED', None),
])
def test_managed_terminal_reconciles_without_rewriting_callback(
    client, sky, managed_cli, managed_transport, state, callback_result, expected, error,
):
    job = submit(client)
    managed_transport.on_launch = lambda args, env: None
    managed_tick(managed_cli)
    native_callback = '/internal/jobs/' + job
    artifact = io.BytesIO()
    np.savez(artifact, measurements=np.array([[True, True]]))
    payload = {'status': 'SUCCEEDED', 'summary': {'counts': {'11': 1}},
               'artifact': base64.b64encode(artifact.getvalue()).decode()}
    if callback_result:
        assert client.post(native_callback, headers=callback(job), json=payload).status_code == 200
    managed_transport.queue_rows = [managed_row(job, status=state)]
    managed_tick(managed_cli)
    response = client.get('/api/jobs/' + job, headers=auth()).json()
    assert (response['status'], response['error']) == (expected, error)
    assert dispatch(job)['managed_status'] == state
    replay = client.post(native_callback, headers=callback(job), json=payload)
    assert replay.status_code == (200 if callback_result else 409)
    if callback_result:
        assert client.get('/api/jobs/' + job + '/result', headers=auth()).content == artifact.getvalue()
    assert not sky.calls


def test_managed_stalled_submission_does_not_block_queue_or_resubmit(
    client, sky, managed_cli, managed_transport,
):
    first = submit(client)
    managed_transport.on_launch = lambda args, env: None
    managed_tick(managed_cli)
    second = submit(client)
    entered, release = Event(), Event()

    def block_launch(args, env):
        entered.set()
        release.wait()

    managed_transport.on_launch = block_launch
    managed_transport.launch_output = {'job_ids': [72]}
    dispatcher = controller.ManagedDispatcher(managed_cli)
    managed_transport.queue_rows = [managed_row(first, status='RUNNING')]
    try:
        controller.tick(dispatcher, route_managed=True)
        assert entered.wait(5)
        dispatcher.observation.join(5)
        assert status(client, first) == 'RUNNING'
        assert status(client, second) == 'LAUNCHING'
        # Until the live submitter reads its reply, a speculative queue match
        # for its name cannot be adopted or cancelled.
        managed_transport.queue_rows.append(managed_row(second, job_id=73))
        controller.tick(dispatcher, route_managed=True)
        dispatcher.observation.join(5)
        assert dispatch(second)['managed_id'] is None
        assert managed_transport.calls.count('launch') == 2
    finally:
        release.set()
        for thread in dispatcher.submissions:
            thread.join(5)
        dispatcher.observation.join(5)
    assert dispatch(second)['managed_id'] == 72


def test_concurrent_managed_launches_refill_and_reconcile(client, sky, managed_cli, managed_transport, monkeypatch):
    jobs = [submit(client) for _ in range(20)]
    dispatcher = controller.ManagedDispatcher(managed_cli)
    entered = [Event() for _ in jobs]
    release = Event()
    calls = []
    drainers = []
    original = managed_transport.__call__

    def transport(args, **kwargs):
        if args[2] != 'launch':
            return original(args, **kwargs)
        job = json.loads(Path(args[-1]).read_text())['envs']['QSIM_JOB_URL'].split('/')[-1]
        index = jobs.index(job)
        assert_managed_task(job, args, kwargs['env'])
        calls.append(job)
        if index == 19:
            drainers.append(current_thread())
        entered[index].set()
        if index < 2:
            release.wait()
        if index == 3:
            raise OSError('lost acknowledgement')
        return SimpleNamespace(stdout=json.dumps({'job_ids': [100 + index]}))

    monkeypatch.setattr(controller.subprocess, 'run', transport)
    try:
        controller.tick(dispatcher, route_managed=True)
        # Two CLI replies are held. The third client drains the whole backlog
        # including a lost acknowledgement without a second heartbeat.
        assert all(event.wait(5) for event in entered)
        drainers[0].join(5)
        assert not drainers[0].is_alive()
        managed_transport.queue_rows = [
            managed_row(job, job_id=(900 if i < 2 else 100) + i, status='RUNNING')
            for i, job in enumerate(jobs)
        ]
        later = submit(client)
        jobs.append(later)
        entered.append(Event())
        controller.tick(dispatcher, route_managed=True)
        assert entered[-1].wait(5)
        dispatcher.observation.join(5)
        assert all(dispatch(job)['managed_id'] is None for job in jobs[:2])
        assert dispatch(jobs[3])['managed_id'] == 103
        assert status(client, jobs[3]) == 'RUNNING'
    finally:
        release.set()
        for thread in dispatcher.submissions:
            thread.join(5)
            assert not thread.is_alive()
    assert sorted(calls) == sorted(jobs)
    assert [dispatch(job)['managed_id'] for job in jobs] == list(range(100, 121))


def test_managed_additive_migration_preserves_legacy_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'DATA', tmp_path)
    with sqlite3.connect(tmp_path / 'jobs.sqlite3') as db:
        db.execute("CREATE TABLE job_dispatch (job_id TEXT PRIMARY KEY, launch_id TEXT, down_id TEXT,"
                   "cancel_id TEXT, intent TEXT, intent_at REAL, retry_pending INTEGER DEFAULT 0,"
                   "retry_after REAL DEFAULT 0, method TEXT DEFAULT 'launch', cluster TEXT)")
        db.execute("INSERT INTO job_dispatch(job_id,launch_id,method,cluster) "
                   "VALUES('legacy','13','exec','existing')")
    store.init()
    store.init()
    row = dispatch('legacy')
    assert (row['launch_id'], row['method'], row['cluster']) == ('13', 'exec', 'existing')
    assert row['managed_id'] is None
    assert row['managed_status'] is None


def test_cancel_before_managed_intent_has_no_remote_effect(client, sky, managed_cli, managed_transport):
    job = submit(client)
    assert client.post('/api/jobs/' + job + '/cancel', headers=auth()).status_code == 202
    managed_tick(managed_cli)
    assert client.delete('/api/jobs/' + job, headers=auth()).status_code == 204
    assert not managed_transport.calls
    assert not sky.calls


def test_managed_intent_keeps_admitted_physics_image_and_profile(
    client, sky, managed_cli, managed_transport, monkeypatch,
):
    from test_physics_placement import context, job as submit_physics

    profile = context(monkeypatch)
    admitted = profile['worker_profile']['image']
    job = submit_physics(client, profile)
    execution_context = dispatch(job)['profile_json']
    monkeypatch.setattr(settings, 'WORKER_IMAGE', 'registry.example.invalid/new@sha256:' + '0' * 64)

    def assert_admission(args, env):
        task = json.loads(Path(args[-1]).read_text())
        assert task['envs']['QSIM_EXECUTION_CONTEXT'] == execution_context
        assert task['resources'] == {
            'cpus': 2, 'memory': 4, 'infra': 'k8s',
            'image_id': 'docker:' + admitted,
            'labels': {'workload': 'qsim', 'wqs-managed-job': dispatch(job)['managed_name']},
        }
        assert dispatch(job)['managed_image'] == admitted

    managed_transport.on_launch = assert_admission
    managed_tick(managed_cli)
    assert managed_transport.calls == ['launch']
    assert dispatch(job)['managed_id'] == 71
    assert not sky.calls


def test_managed_mode_drains_claimed_legacy_work(client, sky, managed_cli, managed_transport):
    legacy = submit(client)
    controller.tick()
    sky.finish(dispatch(legacy)['launch_id'])
    client.post('/internal/jobs/' + legacy, headers=callback(legacy), json={'status': 'FAILED'})

    managed = submit(client)
    managed_transport.on_launch = lambda args, env: assert_managed_task(managed, args, env)
    managed_tick(managed_cli)

    assert dispatch(legacy)['method'] == 'launch'
    assert dispatch(legacy)['managed_id'] is None
    assert client.delete('/api/jobs/' + legacy, headers=auth()).status_code == 204
    assert dispatch(managed)['managed_id'] == 71
    assert managed_transport.calls == ['launch']
    assert [call[0] for call in sky.calls] == ['launch']


@pytest.mark.parametrize('payload', ['[]', '{"job_ids":[71]}'])
def test_managed_json_accepts_sky_config_advisory_only(payload):
    advisory = (
        'The following keys (["allowed_clouds"]) have different values in the client SkyPilot '
        'config with the server and will be ignored. Remove these keys to disable this warning. '
        'If you want to specify it, please modify it on server side or contact your administrator.\n'
    )
    assert controller.managed_json(advisory + payload) == json.loads(payload)
    assert controller.managed_json(payload) == json.loads(payload)
    with pytest.raises(ValueError):
        controller.managed_json('unexpected text\n' + payload)
