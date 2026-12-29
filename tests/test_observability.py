from types import SimpleNamespace as NS
from qsim.observability import summarize


def test_native_resources_scope_and_no_double_counting():
    resource=NS(cpus='2',memory='4')
    name='qs-'+'a'*20
    clusters=[{'name':name,'status':NS(value='UP'),'handle':NS(launched_resources=resource,launched_nodes=2)},
              {'name':'unrelated','status':NS(value='UP'),'handle':NS(launched_resources=resource,launched_nodes=999)}]
    record={'name':name,'cluster_hash':'one','resources':resource,'num_nodes':2,'duration':3600}
    other={**record,'name':'other','cluster_hash':'two'}
    missing={**record,'cluster_hash':'missing','resources':None}
    result=summarize(clusters,[record,record,other,missing])
    assert result['current']['cpus']==4 and result['current']['memory_gib']==8
    assert result['history']['cpu_hours']==4 and result['history']['memory_gib_hours']==8
    assert result['history']['worker_hours']==2
    assert result['history']['unknown_resource_records']==1
    assert len(result['workers'])==1


def test_pod_placement_uses_actual_nodes_and_rejects_ambiguous_or_dead_workers():
    from qsim.observability import pod_placements
    def pod(cluster, node, phase='Running', deleting=None, **labels):
        return NS(metadata=NS(labels={'workload':'qsim','ray-node-type':'head','skypilot-cluster-name':cluster+'-abc123',**labels},deletion_timestamp=deleting),spec=NS(node_name=node),status=NS(phase=phase))
    a,b,c,d,e=['qs-'+letter*20 for letter in 'abcde']
    result=pod_placements([pod(a,'node-a'),pod(a,'node-a'),pod(b,None,'Pending'),
        pod(c,'node-c','Failed'),pod(c,'node-c','Succeeded'),pod(d,'node-d',deleting='now'),
        pod(e,'node-a'),pod(e,'node-b'),pod('unrelated','node-z'),pod(c,'node-c',workload='other')])
    assert result=={a:'node-a',b:None}


def test_placement_failure_is_reported_without_exception_details(monkeypatch):
    from kubernetes import config
    from qsim.observability import collect_placements
    def fail():raise RuntimeError('private connection details')
    monkeypatch.setattr(config,'load_incluster_config',fail)
    result=collect_placements()
    assert result['error']=='RuntimeError' and result['clusters']=={}
    assert 'private' not in str(result)


def managed_pod(name, cluster, image, *, uid='pod-uid', gpu=False, digest=None):
    resource = NS(requests={'cpu': '2', 'memory': '16G' if gpu else '4G',
                            'ephemeral-storage': '30G' if gpu else '0'},
                  limits={'nvidia.com/gpu': '1'} if gpu else {})
    spec = NS(node_name='node-a', containers=[NS(name='ray-node', image=image, resources=resource)])
    runtime = NS(name='ray-node', image_id='docker-pullable://' + (digest or image))
    status = NS(phase='Running', container_statuses=[runtime])
    labels = {'wqs-managed-job': name, 'skypilot-cluster-name': cluster, 'ray-node-type': 'head'}
    return NS(metadata=NS(uid=uid, labels=labels, deletion_timestamp=None), spec=spec, status=status)


def test_managed_retirement_requires_matched_terminal_and_fresh_inventory(tmp_path, monkeypatch):
    import json
    import pytest
    from qsim import managed_evidence, observability, settings, store

    name, identifier, image = 'wqs-' + 'a' * 24, 21, 'worker.example.invalid/wqs@sha256:' + 'b' * 64
    monkeypatch.setattr(settings, 'DATA', tmp_path)
    store.init()
    (tmp_path / 'job').mkdir()
    token = tmp_path / 'job' / 'callback-token'
    token.write_text('synthetic')
    with store.connect() as db:
        db.execute("INSERT INTO jobs(id,owner,name,status,created,updated,request,callback_hash) "
                   "VALUES('job','owner','job','SUCCEEDED',1,1,'{}','hash')")
        db.execute("INSERT INTO job_dispatch(job_id,method,managed_name,managed_id,managed_status) "
                   "VALUES('job','managed',?,?,'RUNNING')", (name, identifier))
    cluster = managed_evidence.cluster_name(name, identifier) + '-abcd1234'
    pod = managed_pod(name, cluster, image)
    listing = [pod]
    monkeypatch.setattr(observability, 'managed_pods', lambda namespace: listing)
    clock = [2]
    monkeypatch.setattr(observability.time, 'time', lambda: clock[0])
    observability.collect_managed()
    with store.connect() as db:
        row = db.execute('SELECT * FROM managed_allocations').fetchone()
        assert managed_evidence.verified_allocation(json.loads(row['allocation_json']), name, identifier, image)
        assert row['retired_at'] is None
        db.execute("UPDATE job_dispatch SET managed_status='SUCCEEDED',managed_observed_at=5")
    listing.clear()
    clock[0] = 5
    observability.collect_managed()
    assert token.exists()
    clock[0] = 6
    listing.append(pod)
    pod.metadata.deletion_timestamp = 'still terminating'
    observability.collect_managed()
    assert token.exists()

    def unavailable(namespace):
        raise OSError('unavailable')
    monkeypatch.setattr(observability, 'managed_pods', unavailable)
    with pytest.raises(OSError):
        observability.collect_managed()
    assert token.exists()
    monkeypatch.setattr(observability, 'managed_pods', lambda namespace: [])
    monkeypatch.setenv('QSIM_WORKER_NAMESPACE', 'other')
    observability.collect_managed()
    assert token.exists()
    monkeypatch.delenv('QSIM_WORKER_NAMESPACE')
    observability.collect_managed()
    with store.connect() as db:
        assert db.execute("SELECT cleaned FROM jobs").fetchone()[0] == 1
        assert db.execute("SELECT retired_at FROM managed_allocations").fetchone()[0] == 6
    assert not token.exists()


def test_non_k8s_cloud_managed_retirement_requires_terminal_and_absent_sky_cluster(tmp_path, monkeypatch):
    import json
    import pytest
    from qsim import gpu_routing, managed_evidence, observability, settings, store

    name, identifier = 'wqs-' + 'c' * 24, 33
    image = 'worker.example.invalid/wqs/worker-qsim-cuda@sha256:' + 'd' * 64
    native_sha = 'e' * 64
    circuit = 'OPENQASM 3.0; include "stdgates.inc"; qubit[30] q; x q[0];'
    req = {
        'engine': 'qsim',
        'input_format': 'qasm3',
        'operation': 'basis_probabilities',
        'circuit': circuit,
        'bitstrings': ['0' * 30],
    }
    cls = gpu_routing.classify_qasm(circuit, 'qasm3')
    ctx = gpu_routing.make_gpu_execution_context(
        'qsim-gpu-30q-v1',
        cls,
        req,
        image=image,
        native_sha256=native_sha,
        infra='runpod/us',
        accelerators=['A100-80GB'],
    )

    monkeypatch.setattr(settings, 'DATA', tmp_path)
    store.init()
    (tmp_path / 'job30').mkdir()
    token = tmp_path / 'job30' / 'callback-token'
    token.write_text('synthetic-cloud')
    with store.connect() as db:
        db.execute(
            "INSERT INTO jobs(id,owner,name,status,created,updated,request,callback_hash) "
            "VALUES('job30','owner','job30','RUNNING',1,1,?,'hash')",
            (json.dumps(req),),
        )
        db.execute(
            "INSERT INTO job_dispatch(job_id,method,profile_json,managed_name,managed_id,managed_status,managed_image) "
            "VALUES('job30','managed',?,?,?,'RUNNING',?)",
            (json.dumps(ctx, sort_keys=True), name, identifier, image),
        )

    expected_cluster = managed_evidence.cluster_name(name, identifier)
    active_clusters = [{'name': expected_cluster, 'status': NS(value='UP')}]

    class FakeSky:
        def __init__(self):
            self.fail = False
            self.calls = 0

        def status(self, *, all_users=False):
            assert all_users is True
            self.calls += 1
            if self.fail:
                raise OSError('sky api unavailable')
            return 'req-status'

        def get(self, req_id):
            assert req_id == 'req-status'
            return list(active_clusters)

    fake_sky = FakeSky()
    monkeypatch.setattr(observability, '_sky_client', lambda: fake_sky)
    monkeypatch.setattr(
        observability,
        'managed_pods',
        lambda namespace: (_ for _ in ()).throw(AssertionError('K8s pod list must not run for cloud-only rows')),
    )
    clock = [5]
    monkeypatch.setattr(observability.time, 'time', lambda: clock[0])

    # Active RUNNING job: not retired, token intact.
    observability.collect_managed()
    assert fake_sky.calls == 1
    assert token.exists()
    with store.connect() as db:
        row = db.execute('SELECT * FROM managed_allocations WHERE job_id=?', ('job30',)).fetchone()
        assert row['retired_at'] is None
        assert row['present'] == 1
        alloc = json.loads(row['allocation_json'])
        assert alloc['allocation_kind'] == 'cloud_managed'
        assert alloc['provider'] == 'runpod'
        assert alloc['cluster'] == expected_cluster
        assert alloc['worker_image'] == image
        assert alloc['gpus'] == 1
        assert alloc['observed_at'] == 5
        assert alloc['retired_at'] is None
        assert db.execute('SELECT cleaned FROM jobs WHERE id=?', ('job30',)).fetchone()[0] == 0

    # Mark managed terminal at t=10; listing at t=10 (not strictly > 10) must NOT retire.
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET managed_status='SUCCEEDED', managed_observed_at=10 WHERE job_id='job30'")
    active_clusters.clear()
    clock[0] = 10
    observability.collect_managed()
    assert token.exists()
    with store.connect() as db:
        assert db.execute('SELECT cleaned FROM jobs WHERE id=?', ('job30',)).fetchone()[0] == 0

    # Listing at t=11 while cluster (with owner hash suffix) still exists must NOT retire.
    active_clusters.append({'name': expected_cluster + '-abcd1234', 'status': NS(value='UP')})
    clock[0] = 11
    observability.collect_managed()
    assert token.exists()
    with store.connect() as db:
        assert db.execute('SELECT cleaned FROM jobs WHERE id=?', ('job30',)).fetchone()[0] == 0

    # SkyPilot status error cannot prove absence.
    fake_sky.fail = True
    with pytest.raises(OSError):
        observability.collect_managed()
    assert token.exists()
    fake_sky.fail = False

    # Listing at t=12 with zero matching clusters (unrelated cluster present) confirms retirement.
    active_clusters[:] = [{'name': 'qs-' + 'f' * 20, 'status': NS(value='UP')}]
    clock[0] = 12
    observability.collect_managed()
    assert not token.exists()
    with store.connect() as db:
        assert db.execute('SELECT cleaned FROM jobs WHERE id=?', ('job30',)).fetchone()[0] == 1
        row = db.execute('SELECT * FROM managed_allocations WHERE job_id=?', ('job30',)).fetchone()
        assert row['retired_at'] == 12
        assert row['present'] == 0
        alloc = json.loads(row['allocation_json'])
        assert alloc == {
            'allocation_kind': 'cloud_managed',
            'provider': 'runpod',
            'cluster': expected_cluster,
            'worker_image': image,
            'gpus': 1,
            'observed_at': 5,
            'retired_at': 12,
        }


def test_k8s_30q_job_uses_kubernetes_retirement_not_cloud_path(tmp_path, monkeypatch):
    import json
    from qsim import gpu_routing, managed_evidence, observability, settings, store

    name, identifier = 'wqs-' + '1' * 24, 44
    image = 'worker.example.invalid/wqs/worker-qsim-cuda@sha256:' + '2' * 64
    circuit = 'OPENQASM 3.0; include "stdgates.inc"; qubit[30] q; x q[0];'
    req = {
        'engine': 'qsim',
        'input_format': 'qasm3',
        'operation': 'basis_probabilities',
        'circuit': circuit,
        'bitstrings': ['0' * 30],
    }
    cls = gpu_routing.classify_qasm(circuit, 'qasm3')
    ctx = gpu_routing.make_gpu_execution_context(
        'qsim-gpu-30q-v1',
        cls,
        req,
        image=image,
        native_sha256='3' * 64,
        infra='k8s/internal',
        accelerators=['A100-80GB'],
    )
    monkeypatch.setattr(settings, 'DATA', tmp_path)
    store.init()
    (tmp_path / 'job30k8s').mkdir()
    (tmp_path / 'job30k8s' / 'callback-token').write_text('tok')
    with store.connect() as db:
        db.execute(
            "INSERT INTO jobs(id,owner,name,status,created,updated,request,callback_hash) "
            "VALUES('job30k8s','owner','job30k8s','SUCCEEDED',1,1,?,'hash')",
            (json.dumps(req),),
        )
        db.execute(
            "INSERT INTO job_dispatch(job_id,method,profile_json,managed_name,managed_id,managed_status,managed_observed_at,managed_image) "
            "VALUES('job30k8s','managed',?,?,?,'SUCCEEDED',5,?)",
            (json.dumps(ctx, sort_keys=True), name, identifier, image),
        )
    pod_calls = []
    monkeypatch.setattr(observability, 'managed_pods', lambda ns: pod_calls.append(ns) or [])
    monkeypatch.setattr(
        observability,
        '_sky_client',
        lambda: (_ for _ in ()).throw(AssertionError('SkyPilot cloud retirement must not run for k8s 30q jobs')),
    )
    monkeypatch.setattr(observability.time, 'time', lambda: 8)
    observability.collect_managed()
    assert pod_calls == ['qsim-jobs']
    with store.connect() as db:
        assert db.execute('SELECT cleaned FROM jobs WHERE id=?', ('job30k8s',)).fetchone()[0] == 1
