"""Read-only SkyPilot reporting, isolated from the dispatcher and web requests."""
from collections import defaultdict
import json
import math
import os
import re
import time
from threading import Thread
from . import gpu_routing, managed_evidence as evidence, settings, store

CLUSTER = re.compile(r'^qs-[0-9a-f]{20}$')
_CLOUD_INFRA_RE = re.compile(r'^(runpod)(?:/[A-Za-z0-9_.-]+)?$')


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


def resource_values(resources, nodes):
    count = number(nodes)
    cpu = number(getattr(resources, 'cpus', None))
    memory = number(getattr(resources, 'memory', None))
    return (cpu * count if cpu is not None and count is not None else None,
            memory * count if memory is not None and count is not None else None)


def state(value):
    return getattr(value, 'value', str(value))


def summarize(clusters, history):
    workers = []
    for item in clusters:
        row = dict(item)
        if not CLUSTER.fullmatch(row['name']):
            continue
        handle = row.get('handle')
        cpu, memory = resource_values(getattr(handle, 'launched_resources', None),
                                      getattr(handle, 'launched_nodes', None))
        workers.append({'name': row['name'], 'status': state(row['status']),
                        'cpus': cpu, 'memory_gib': memory})
    totals = {'cpu_hours': 0., 'memory_gib_hours': 0., 'worker_hours': 0.,
              'history_records': 0, 'unknown_resource_records': 0}
    seen = set()
    for item in history:
        row = dict(item)
        if not CLUSTER.fullmatch(row['name']):
            continue
        key = row.get('cluster_hash') or (row['name'], row.get('launched_at'))
        if key in seen:
            continue
        seen.add(key)
        duration = number(row.get('duration'))
        cpu, memory = resource_values(row.get('resources'), row.get('num_nodes'))
        totals['history_records'] += 1
        if duration is None or cpu is None or memory is None:
            totals['unknown_resource_records'] += 1
            continue
        hours = duration / 3600
        totals['cpu_hours'] += cpu * hours
        totals['memory_gib_hours'] += memory * hours
        totals['worker_hours'] += hours * float(row['num_nodes'])
    up = [w for w in workers if w['status'] == 'UP']
    return {'workers': workers, 'history': totals,
            'current': {'up_workers': len(up),
                        'cpus': sum(w['cpus'] or 0 for w in up),
                        'memory_gib': sum(w['memory_gib'] or 0 for w in up),
                        'unknown_resource_workers': sum(w['cpus'] is None or w['memory_gib'] is None for w in up)},
            'history_days': 30}


def pod_placements(pods):
    """Map our single-node SkyPilot workers to actual Kubernetes node names."""
    candidates = {}
    for pod in pods:
        metadata, spec, status = pod.metadata, pod.spec, pod.status
        labels = metadata.labels or {}
        match = re.fullmatch(r'(qs-[0-9a-f]{20})-[a-z0-9]+', labels.get('skypilot-cluster-name', ''))
        if not match or labels.get('workload') != 'qsim' or labels.get('ray-node-type') != 'head':
            continue
        if metadata.deletion_timestamp or status.phase not in ('Pending', 'Running'):
            continue
        candidates.setdefault(match[1], set()).add(spec.node_name)
    # Ambiguous placements are unknown, never counted on two hosts.
    return {cluster: next(iter(nodes)) for cluster, nodes in candidates.items() if len(nodes) == 1}


def collect_placements():
    try:
        from kubernetes import client, config
        config.load_incluster_config()
        pods = client.CoreV1Api().list_namespaced_pod(
            os.environ.get('QSIM_WORKER_NAMESPACE', 'qsim-jobs'),
            label_selector='workload=qsim,ray-node-type=head', _request_timeout=15)
        return {'observed_at': time.time(), 'clusters': pod_placements(pods.items)}
    except Exception as error:
        return {'observed_at': time.time(), 'clusters': {}, 'error': type(error).__name__}


def managed_pods(namespace):
    from kubernetes import client, config

    config.load_incluster_config()
    page = client.CoreV1Api().list_namespaced_pod(namespace, _request_timeout=15)
    if page.metadata._continue:
        raise ValueError('Incomplete managed allocation inventory')
    return page.items


def _sky_client():
    import sky
    return sky


def _non_k8s_cloud_info(row):
    """Return (provider, worker_image) for validated non-K8s 30q cloud GPU jobs, else None."""
    raw = row.get('profile_json')
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if not gpu_routing.is_gpu_circuit_context(parsed):
            return None
        validated = gpu_routing.validate_gpu_execution_context(parsed)
    except (ValueError, TypeError):
        return None
    if validated['tier_id'] != 'qsim-gpu-30q-v1':
        return None
    resources = validated['worker_profile']['resources']
    match = _CLOUD_INFRA_RE.fullmatch(resources['infra'])
    if match is None:
        return None
    provider = match.group(1)
    worker_image = row.get('managed_image') or validated['worker_profile']['image']
    return provider, worker_image


def _reconcile_non_k8s_retirement(registrations, *, sky=None):
    """Confirm terminal Managed Jobs status and zero active SkyPilot clusters for non-K8s 30q jobs."""
    from .controller import MANAGED_TERMINAL

    if not registrations:
        return
    listed_at = time.time()
    sky_mod = _sky_client() if sky is None else sky
    clusters = sky_mod.get(sky_mod.status(all_users=True))
    active_names = [str(dict(item).get('name') or '') for item in clusters]

    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for row in registrations:
            info = _non_k8s_cloud_info(row)
            if info is None:
                continue
            provider, worker_image = info
            name = row['name']
            job_id = row['job_id']
            managed_id = row['queue_id'] if job_id else row['managed_id']
            terminal_at = (
                row['managed_observed_at']
                if row['managed_status'] in MANAGED_TERMINAL
                else (row['terminal_at'] if job_id is None else None)
            )
            cluster = evidence.cluster_name(name, managed_id) if managed_id else None
            matches = [c for c in active_names if cluster and evidence.cluster_matches(c, cluster)]
            prior = evidence.read_allocation(row)
            observed_at = (
                prior['observed_at']
                if isinstance(prior, dict) and prior.get('observed_at') is not None
                else listed_at
            )
            retired_at = (
                listed_at
                if managed_id and terminal_at and listed_at > terminal_at and not matches
                else None
            )
            record = (
                {
                    'allocation_kind': 'cloud_managed',
                    'provider': provider,
                    'cluster': cluster,
                    'worker_image': worker_image,
                    'gpus': 1,
                    'observed_at': observed_at,
                    'retired_at': retired_at,
                }
                if cluster is not None
                else prior
            )
            ambiguous = bool(row['ambiguous']) or len(matches) > 1
            db.execute(
                """UPDATE managed_allocations SET namespace=?,listed_at=?,present=?,
                   allocation_json=?,ambiguous=?,retired_at=? WHERE name=? AND retired_at IS NULL""",
                (
                    provider,
                    listed_at,
                    len(matches),
                    json.dumps(record, allow_nan=False),
                    ambiguous,
                    retired_at,
                    name,
                ),
            )
            if retired_at is not None and job_id is not None:
                (settings.DATA / job_id / 'callback-token').unlink(missing_ok=True)
                db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (job_id,))


def collect_managed():
    from .controller import MANAGED_TERMINAL

    with store.connect() as db:
        # Synchronize confirmed queue identity, including terminal states, from the
        # submitting controller. The observer never needs its credential or queue.
        db.execute("""INSERT OR IGNORE INTO managed_allocations(name,job_id)
                      SELECT d.managed_name,d.job_id FROM job_dispatch d JOIN jobs j ON j.id=d.job_id
                      WHERE d.method='managed' AND d.managed_name IS NOT NULL AND j.cleaned=0""")
        registrations = [dict(row) for row in db.execute("""
            SELECT a.*,d.managed_id AS queue_id,d.managed_status,d.managed_observed_at,
                   d.profile_json,d.managed_image
            FROM managed_allocations a LEFT JOIN job_dispatch d ON d.job_id=a.job_id
            WHERE a.retired_at IS NULL""")]
    if not registrations:
        return
    cloud_rows = [row for row in registrations if _non_k8s_cloud_info(row) is not None]
    k8s_rows = [row for row in registrations if _non_k8s_cloud_info(row) is None]
    if k8s_rows:
        namespace = os.environ.get('QSIM_WORKER_NAMESPACE', 'qsim-jobs')
        listed_at = time.time()
        by_name, by_cluster = defaultdict(list), defaultdict(list)
        for pod in managed_pods(namespace):
            labels = pod.metadata.labels or {}
            name = labels.get(evidence.LABEL)
            cluster = labels.get('skypilot-cluster-name')
            if name:
                by_name[name].append(pod)
            if cluster:
                by_cluster[cluster].append(pod)
                prefix, _, suffix = cluster.rpartition('-')
                if re.fullmatch(r'[a-z0-9]{4,8}', suffix):
                    by_cluster[prefix].append(pod)
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in k8s_rows:
                name = row['name']
                if row['namespace'] not in (None, namespace):
                    continue
                job_id = row['job_id']
                managed_id = row['queue_id'] if job_id else row['managed_id']
                terminal_at = (row['managed_observed_at'] if row['managed_status'] in MANAGED_TERMINAL
                               else row['terminal_at'])
                cluster = evidence.cluster_name(name, managed_id) if managed_id else None
                candidates = {pod.metadata.uid: pod for pod in
                              [*by_name[name], *by_cluster.get(cluster, ())]}
                prior = evidence.read_allocation(row)
                observed = None
                if len(candidates) == 1:
                    pod = next(iter(candidates.values()))
                    labels = pod.metadata.labels or {}
                    if (labels.get(evidence.LABEL) == name and labels.get('ray-node-type') == 'head'
                            and (cluster is None or evidence.cluster_matches(labels.get('skypilot-cluster-name', ''), cluster))):
                        observed = evidence.allocation(pod, listed_at)
                ambiguous = (row['ambiguous'] or len(candidates) > 1 or bool(
                    observed and prior and observed['pod_uid'] != prior['pod_uid']))
                # Retirement requires a completed list acquired after the matched
                # native terminal observation. Deleting pods still count as present.
                retired_at = listed_at if managed_id and terminal_at and listed_at > terminal_at and not candidates else None
                db.execute("""UPDATE managed_allocations SET namespace=?,listed_at=?,present=?,
                           allocation_json=?,ambiguous=?,retired_at=? WHERE name=? AND retired_at IS NULL""",
                           (namespace, listed_at, len(candidates), json.dumps(observed or prior, allow_nan=False),
                            ambiguous, retired_at, name))
                if retired_at is not None and job_id is not None:
                    (settings.DATA / job_id / 'callback-token').unlink(missing_ok=True)
                    db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (job_id,))
    if cloud_rows:
        _reconcile_non_k8s_retirement(cloud_rows)


def observe_managed():
    while True:
        try:
            collect_managed()
        except Exception as error:
            # Keep the last positive evidence. A failed list cannot prove absence.
            print('Managed allocation observation failed: ' + type(error).__name__, flush=True)
        time.sleep(3)


def write_snapshot(value):
    path = settings.DATA / 'skypilot-observation.json'
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def collect(sky):
    from sky.utils.common import StatusRefreshMode
    # Native refresh handles autodown; no launch, exec, stop or scheduling calls.
    clusters = sky.get(sky.status(cluster_names=['qs-*'], refresh=StatusRefreshMode.AUTO, all_users=True))
    history = sky.get(sky.cost_report(days=30))
    snapshot = summarize(clusters, history)
    snapshot.update(observed_at=time.time(), jobs=[], queue_errors=[], queues_complete=False,
                    placements=collect_placements())
    write_snapshot(snapshot)
    # Native queue only needs reachable UP workers; preserve separate Qsim states.
    requests = [(w['name'], sky.queue(w['name'], skip_finished=True, all_users=True))
                for w in snapshot['workers'] if w['status'] == 'UP']
    for cluster, request_id in requests:
        try:
            for item in sky.get(request_id):
                row = dict(item)
                snapshot['jobs'].append({'cluster': cluster, 'job_id': row['job_id'],
                                         'status': state(row['status']),
                                         'submitted_at': row.get('submitted_at'),
                                         'start_at': row.get('start_at')})
        except Exception as error:
            # Exceptions can contain job credentials; expose the class only.
            snapshot['queue_errors'].append({'cluster': cluster, 'error': type(error).__name__})
    snapshot['queues_complete'] = True
    snapshot['queues_observed_at'] = time.time()
    write_snapshot(snapshot)


def main():
    import sky
    Thread(target=observe_managed, daemon=True).start()
    while True:
        try:
            collect(sky)
        except Exception as error:
            path = settings.DATA / 'skypilot-observation.json'
            try:
                snapshot = json.loads(path.read_text())
            except (OSError, ValueError):
                snapshot = {}
            snapshot.update(last_error=type(error).__name__, failed_at=time.time())
            write_snapshot(snapshot)
        time.sleep(60)


if __name__ == '__main__':
    main()
