"""Join durable managed-job identity to read-only Kubernetes allocation evidence."""

import json
import math
import re

LABEL = 'wqs-managed-job'
NAME = re.compile(r'wqs-[0-9a-f]{24}')
IMAGE = re.compile(r'[^\s@]+@sha256:[0-9a-f]{64}')


def cluster_matches(label, cluster):
    # Kubernetes may append the SkyPilot owner hash to the managed cluster name.
    return label == cluster or bool(re.fullmatch(re.escape(cluster) + r'-[a-z0-9]{4,8}', label))


def cluster_name(name, job_id):
    from sky.jobs.utils import generate_managed_job_cluster_name

    return generate_managed_job_cluster_name(name, job_id)


def allocation(pod, observed_at):
    from kubernetes.utils.quantity import parse_quantity

    spec = pod.spec
    if not spec.node_name or pod.status.phase != 'Running' or not pod.metadata.uid:
        return None
    containers = [c for c in spec.containers if c.name == 'ray-node']
    statuses = [s for s in (pod.status.container_statuses or []) if s.name == 'ray-node']
    if len(containers) != 1 or len(statuses) != 1 or not statuses[0].image_id:
        return None
    container, status = containers[0], statuses[0]
    if not IMAGE.fullmatch(container.image):
        return None
    digest = status.image_id.split('://', 1)[-1].rsplit('@', 1)[-1]
    image_matches = digest == container.image.rsplit('@', 1)[-1]
    requests = (container.resources.requests or {}) if container.resources else {}
    limits = (container.resources.limits or {}) if container.resources else {}
    try:
        cpus = float(parse_quantity(requests.get('cpu', 0)))
        memory = float(parse_quantity(requests.get('memory', 0)))
        gpus = float(parse_quantity(limits.get('nvidia.com/gpu', requests.get('nvidia.com/gpu', 0))))
        storage = float(parse_quantity(requests.get('ephemeral-storage', 0)))
        if not all(math.isfinite(x) and x >= 0 for x in (cpus, memory, storage, gpus)):
            return None
        if any(resource in requests or resource in limits for resource in ('amd.com/gpu', 'google.com/tpu')):
            return None
    except (ValueError, ArithmeticError, TypeError):
        return None
    labels = pod.metadata.labels or {}
    return {'pod_uid': pod.metadata.uid, 'hostname': spec.node_name,
            'cluster': labels.get('skypilot-cluster-name', ''), 'worker_image': container.image,
            'runtime_digest': digest if image_matches else None,
            'cpus': cpus, 'memory_bytes': memory, 'storage_bytes': storage,
            'gpus': gpus, 'observed_at': observed_at}


def verified_allocation(record, name, job_id, image, *, gpus=0, cpus=2, memory=4, storage=0):
    return (type(record) is dict and type(job_id) is int and job_id > 0
            and isinstance(name, str) and NAME.fullmatch(name)
            and isinstance(image, str) and IMAGE.fullmatch(image)
            and isinstance(record.get('pod_uid'), str) and bool(record['pod_uid'])
            and isinstance(record.get('hostname'), str) and bool(record['hostname'])
            and isinstance(record.get('cluster'), str)
            and record.get('worker_image') == image
            and record.get('runtime_digest') == image.rsplit('@', 1)[-1]
            and type(record.get('gpus')) in (int, float) and record['gpus'] == gpus
            and all(type(record.get(key)) in (int, float) and minimum <= record[key] < math.inf
                    for key, minimum in (('cpus', cpus), ('memory_bytes', memory * 10**9),
                                         ('storage_bytes', storage * 10**9), ('observed_at', 0)))
            and cluster_matches(record['cluster'], cluster_name(name, job_id)))


def read_allocation(row):
    return json.loads(row['allocation_json']) if row['allocation_json'] else None
