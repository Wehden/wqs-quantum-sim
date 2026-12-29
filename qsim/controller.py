"""Single durable dispatcher; only this process has access to SkyPilot."""
import copy
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import OrderedDict, defaultdict
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit
from . import gpu_routing, managed_evidence, settings, store

log = logging.getLogger("qsim.controller")


def cluster_name(job_id):
    return "qs-" + job_id[:20]


def _profile_fingerprint(profile):
    return hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def _is_gpu_row(row):
    raw = row['profile_json'] if 'profile_json' in row.keys() else None
    if not raw:
        return False
    try:
        return gpu_routing.is_gpu_circuit_context(json.loads(raw))
    except (ValueError, TypeError):
        return False


def _execution_profile(row):
    """Validate persisted context without replacing it with current defaults."""
    raw = row['profile_json'] if 'profile_json' in row.keys() else None
    request = json.loads(row['request']) if 'request' in row.keys() else {}
    physics = request.get('engine') in ('lindblad', 'scqubits', 'josim')
    if not physics and raw is None:
        return None
    if not physics:
        try:
            context = json.loads(raw)
            if not gpu_routing.is_gpu_circuit_context(context):
                raise ValueError()
            validated = gpu_routing.validate_gpu_execution_context(context, request)
            return validated['worker_profile']
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError('execution_policy_mismatch: invalid persisted GPU context') from None
    try:
        context = json.loads(raw)
        fields = {'version','worker_profile','admission_policy_revision','allocation_plan_digest','algorithm'}
        if context.get('version') == 2:
            fields.update(('result_plan','native_identity'))
        if (not physics or set(context) != fields or type(context['version']) is not int or context['version'] not in (1,2)):
            raise ValueError()
        revision = settings._certified_physics_profiles['operations'].get(request['engine'], {}).get(request.get('operation'))
        if not revision or context['admission_policy_revision'] != revision:
            raise ValueError()
        if (not isinstance(context['algorithm'], str) or not re.fullmatch(r'[a-zA-Z0-9._:-]{1,128}', context['algorithm'])
                or not re.fullmatch(r'[0-9a-f]{64}', context['allocation_plan_digest'])):
            raise ValueError()
        profile = context['worker_profile']
        expected = copy.deepcopy(settings._certified_physics_profiles['worker'])
        image = profile['image']
        infra = profile['resources']['infra']
        if (not re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', image) or image.startswith('docker:')
                or not isinstance(infra, str) or not re.fullmatch(r'[a-zA-Z0-9_./:-]{1,128}', infra)):
            raise ValueError()
        expected['image'] = image
        expected['resources']['infra'] = infra
        # Canonical bytes reject booleans masquerading as integer resource values.
        if json.dumps(profile,sort_keys=True,allow_nan=False) != json.dumps(expected,sort_keys=True):
            raise ValueError()
        return profile
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError('execution_policy_mismatch: invalid persisted physics context') from None


def task_config(row):
    token = (settings.DATA / row["id"] / "callback-token").read_text()
    profile = _execution_profile(row)
    config = {
        "name": "wqsim-simulation",
        "resources": {"infra": os.environ.get("QSIM_SKY_INFRA", "k8s"), "cpus": 2, "memory": 4,
                      "image_id": "docker:" + settings.WORKER_IMAGE,
                      "labels": {"workload": "qsim"}},
        "envs": {"QSIM_JOB_URL": settings.CALLBACK_URL + "/internal/jobs/" + row["id"],
                 "QSIM_JOB_TOKEN": token},
        "run": "cd /opt/qsim && /opt/qsim-venv/bin/python -m qsim.worker",
    }
    if profile is not None and profile.get('backend') == 'cuda':
        resources = profile['resources']
        infra = resources['infra']
        config['resources'] = {
            'infra': infra,
            'cpus': resources['cpus'],
            'memory': resources['memory'],
            'use_spot': False,
            'any_of': [{'accelerators': f"{gpu}:1"} for gpu in resources['accelerators']],
            'image_id': 'docker:' + profile['image'],
            'labels': {'workload': 'qsim'},
        }
        if re.fullmatch(r'k8s(?:/[A-Za-z0-9_.-]+)?', infra):
            ephemeral = f"{resources['ephemeral_storage_gb']}G"
            config['config'] = {
                'kubernetes': {
                    'set_pod_resource_limits': True,
                    'pod_config': {
                        'spec': {
                            'automountServiceAccountToken': False,
                            'containers': [
                                {
                                    'name': 'ray-node',
                                    'imagePullPolicy': 'IfNotPresent',
                                    'resources': {
                                        'requests': {'ephemeral-storage': ephemeral},
                                        'limits': {'ephemeral-storage': ephemeral},
                                    },
                                    'env': [{'name': 'UV_EXCLUDE_NEWER', 'value': '2026-08-01'}],
                                },
                            ],
                        },
                    },
                },
            }
        canonical_context = json.dumps(
            json.loads(row['profile_json']),
            sort_keys=True,
            separators=(',', ':'),
            allow_nan=False,
        )
        config['envs'].update({
            'QSIM_EXECUTION_CONTEXT': canonical_context,
            'OPENBLAS_NUM_THREADS': '1',
            'OMP_NUM_THREADS': '1',
        })
        # SkyPilot shadows bare sudo in root shells; bypass that function.
        config['run'] = (
            'cd /opt/qsim && /usr/bin/sudo -n -H -u qsim '
            '--preserve-env=QSIM_JOB_URL,QSIM_JOB_TOKEN,QSIM_EXECUTION_CONTEXT,'
            'OPENBLAS_NUM_THREADS,OMP_NUM_THREADS,CUDA_VISIBLE_DEVICES,LD_LIBRARY_PATH '
            '/opt/qsim-venv/bin/python -m qsim.worker'
        )
    elif profile is not None:
        config['resources'] = {**profile['resources'], 'image_id': 'docker:' + profile['image'],
                               'labels': {'workload': 'qsim'}}
        config['envs']['QSIM_EXECUTION_CONTEXT'] = row['profile_json']
        # SkyPilot shadows bare sudo in root shells; bypass that function.
        config['run'] = ('cd /opt/qsim && /usr/bin/sudo -n -H -u qsim '
                         '--preserve-env=QSIM_JOB_URL,QSIM_JOB_TOKEN,QSIM_EXECUTION_CONTEXT,'
                         'OPENBLAS_NUM_THREADS,OMP_NUM_THREADS '
                         '/opt/qsim-venv/bin/python -m qsim.worker')
    return config


MANAGED_FAILURES = {
    'FAILED': 'SkyPilot managed job failed',
    'FAILED_SETUP': 'SkyPilot managed job setup failed',
    'FAILED_PRECHECKS': 'SkyPilot managed job prechecks failed',
    'FAILED_NO_RESOURCE': 'SkyPilot could not place the managed job',
    'FAILED_CONTROLLER': 'SkyPilot managed job controller failed',
}
MANAGED_TERMINAL = {'SUCCEEDED', 'CANCELLED', *MANAGED_FAILURES}
MANAGED_ACTIVE = {
    'PENDING', 'SUBMITTED', 'STARTING', 'RUNNING', 'RECOVERING', 'WINDING_DOWN', 'CANCELLING',
}


def _valid_managed_id(job_id):
    return type(job_id) is int and 0 < job_id < 2**63


def managed_json(output):
    # SkyPilot 0.14.x can emit this CLI compatibility advisory on stdout
    # before its JSON even when --output json was explicitly requested.
    advisory = re.compile(
        r'The following keys \(\[[^\r\n]*\]\) have different values in the client SkyPilot '
        r'config with the server and will be ignored\. Remove these keys to disable this warning\. '
        r'If you want to specify it, please modify it on server side or contact your administrator\.'
    )
    while True:
        line, separator, rest = output.lstrip().partition('\n')
        plain = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
        if not separator or not advisory.fullmatch(plain):
            return json.loads(output)
        output = rest


class ManagedCLI:
    """Invoke the installed CLI under the existing controller identity."""

    def __init__(self, endpoint, workspace, owner, instance):
        target = urlsplit(endpoint)
        if target.scheme not in ('http', 'https') or not target.hostname:
            raise ValueError('Managed Jobs requires a configured SkyPilot API server')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', workspace) or not instance or not owner:
            raise ValueError('Managed Jobs requires a workspace and service identity')
        self.endpoint = endpoint
        self.workspace = workspace
        self.owner = owner
        # An authenticated endpoint can include a password. Persist only a scope fingerprint.
        authority = (target.scheme, target.hostname, target.port, target.path.rstrip('/'), target.username)
        self.scope = _profile_fingerprint((authority, workspace, owner, instance))

    def _invoke(self, action, *args, token=None):
        env = os.environ.copy()
        env['SKYPILOT_API_SERVER_ENDPOINT'] = self.endpoint
        env['SKYPILOT_USER_ID'] = self.owner
        env.pop('QSIM_JOB_TOKEN', None)
        if token is not None:
            env['QSIM_JOB_TOKEN'] = token
        return subprocess.run(
            ['sky', 'jobs', action, '--config', f'active_workspace={self.workspace}', *args],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, check=True,
        ).stdout

    def submit(self, name, task, token=None):
        with tempfile.TemporaryDirectory(prefix='wqs-managed-') as directory:
            path = Path(directory) / 'task.yaml'
            path.write_text(task)
            secrets = ('--secret', 'QSIM_JOB_TOKEN') if token is not None else ()
            response = managed_json(self._invoke(
                'launch', '--yes', '--detach-run', '--output', 'json', '--name', name,
                *secrets, str(path), token=token,
            ))
        ids = response.get('job_ids') if isinstance(response, dict) else None
        if not isinstance(ids, list) or len(ids) != 1 or not _valid_managed_id(ids[0]):
            raise ValueError('Managed Jobs launch did not acknowledge exactly one ID')
        return ids[0]

    def queue(self):
        # --all removes the display limit. The CLI's default is owner-scoped.
        rows = managed_json(self._invoke('queue', '--all', '--output', 'json'))
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError('Invalid Managed Jobs queue response')
        return rows

    def logs(self, job_id):
        return self._invoke('logs', '--no-follow', '--tail', '30', str(job_id))

    def cancel(self, job_id):
        self._invoke('cancel', '--yes', str(job_id))


def _managed_config(default_instance=None):
    instance = os.environ.get('QSIM_MANAGED_INSTANCE') or default_instance
    if not instance:
        return None
    from sky.server import common
    from sky.skypilot_config import get_active_workspace
    from sky.utils.common_utils import get_user_hash

    endpoint = common.get_server_url()
    if common.is_api_server_local(endpoint):
        raise ValueError('Managed Jobs requires a remote SkyPilot API server')
    workspace = os.environ.get('QSIM_MANAGED_WORKSPACE') or get_active_workspace()
    return ManagedCLI(endpoint, workspace, get_user_hash(), instance)


def _unclaimed_dispatch(row):
    return (row['method'] == 'launch'
            and not any(row[key] for key in (
                'launch_id', 'down_id', 'cancel_id', 'intent', 'cluster', 'retry_pending',
                'native_check_id', 'native_job_id', 'retry_after',
            )))


def managed_job_name(scope, identifier, owner):
    return 'wqs-' + _profile_fingerprint((scope, identifier, owner))[:24]


def submit_managed(cli, row):
    task = task_config(row)
    if not re.fullmatch(r'docker:[^\s@]+@sha256:[0-9a-f]{64}', task['resources']['image_id']):
        raise ValueError('Managed Jobs requires an immutable worker image')
    token = task['envs'].pop('QSIM_JOB_TOKEN')
    name = managed_job_name(cli.scope, row['id'], row['owner'])
    task['name'] = name
    task['resources']['labels'][managed_evidence.LABEL] = name
    payload = json.dumps(task, sort_keys=True, allow_nan=False)
    task_digest = hashlib.sha256(payload.encode()).hexdigest()
    now = time.time()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        fresh = db.execute('SELECT jobs.status, job_dispatch.* FROM jobs '
                           'JOIN job_dispatch ON jobs.id=job_dispatch.job_id WHERE jobs.id=?',
                           (row['id'],)).fetchone()
        if fresh is None or fresh['status'] != 'QUEUED' or not _unclaimed_dispatch(fresh):
            return
        db.execute("UPDATE jobs SET status='LAUNCHING', started=?, updated=? WHERE id=?",
                   (now, now, row['id']))
        db.execute("UPDATE job_dispatch SET method='managed', intent='managed_launch', intent_at=?, "
                   "managed_name=?, managed_scope=?, managed_image=?, managed_task_digest=? WHERE job_id=?",
                   (now, name, cli.scope, task['resources']['image_id'].removeprefix('docker:'),
                    task_digest, row['id']))
    # From this point onward any interruption can leave a real remote job.
    managed_id = cli.submit(name, payload, token)
    with store.connect() as db:
        db.execute("UPDATE job_dispatch SET managed_id=? WHERE job_id=? AND managed_id IS NULL",
                   (managed_id, row['id']))


def _owned_native_row(cli, row, by_name, by_id):
    if row['managed_scope'] != cli.scope:
        return None
    matches = by_name.get(row['managed_name'], ())
    if len(matches) != 1:
        return None
    native = matches[0]
    managed_id = native.get('job_id')
    state = native.get('status')
    workspaces = [native[key] for key in ('workspace', 'workspace_name') if native.get(key) is not None]
    if (not _valid_managed_id(managed_id) or len(by_id[managed_id]) != 1
            or row['managed_id'] not in (None, managed_id)
            or not workspaces or any(workspace != cli.workspace for workspace in workspaces)
            or native.get('user_hash') not in (None, cli.owner)
            or native.get('task_name') not in (None, row['managed_name'])
            or native.get('pool') is not None
            or type(native.get('task_id')) is not int or native['task_id'] != 0
            or native.get('is_job_group') not in (None, False)
            or native.get('parent_job_id') is not None or native.get('is_primary_in_job_group') is not None
            or not isinstance(state, str) or state not in MANAGED_TERMINAL | MANAGED_ACTIVE):
        return None
    return native


def _valid_nonneg_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _settle_gpu_spend(db, job_id, managed_id, job_duration, submitted_at, end_at, now):
    """Settle an unsettled gpu_spend_ledger row using its immutable admission-time rates."""
    ledger = db.execute(
        "SELECT reserved_cents, hourly_rate_cents, min_billable_seconds "
        "FROM gpu_spend_ledger WHERE job_id=? AND settled_cents IS NULL",
        (job_id,),
    ).fetchone()
    if ledger is None:
        return None
    if managed_id is None:
        settled_cents = 0
    else:
        durations = []
        if _valid_nonneg_number(job_duration):
            durations.append(float(job_duration))
        if (
            _valid_nonneg_number(submitted_at)
            and _valid_nonneg_number(end_at)
            and float(end_at) >= float(submitted_at)
        ):
            durations.append(float(end_at) - float(submitted_at))
        if not durations:
            settled_cents = int(ledger["reserved_cents"])
        else:
            billable_s = max(max(durations), float(ledger["min_billable_seconds"]))
            raw_cents = math.ceil((billable_s * int(ledger["hourly_rate_cents"])) / 3600.0)
            settled_cents = max(1, raw_cents)
    db.execute(
        "UPDATE gpu_spend_ledger SET settled_cents=?, settled_at=? "
        "WHERE job_id=? AND settled_cents IS NULL",
        (settled_cents, now, job_id),
    )
    return settled_cents


def _record_managed_observation(row, native):
    """Reconcile native terminal status atomically with the callback result."""
    managed_id, state = native['job_id'], native['status']
    timing = {key: value for key in ('submitted_at', 'start_at', 'end_at', 'job_duration')
              if type(value := native.get(key)) in (int, float) and 0 <= value < math.inf}
    now = time.time()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute(
            "UPDATE job_dispatch SET managed_id=?, managed_status=?, managed_observed_at=?, intent=NULL, "
            "managed_timing_json=? WHERE job_id=? AND managed_scope=? AND (managed_id IS NULL OR managed_id=?)",
            (managed_id, state, now, json.dumps(timing), row['id'], row['managed_scope'], managed_id),
        ).rowcount
        if not changed:
            return False
        if state in MANAGED_TERMINAL:
            outcome = 'CANCELLED' if state == 'CANCELLED' else 'FAILED'
            error = MANAGED_FAILURES.get(state)
            if state == 'SUCCEEDED':
                error = 'SkyPilot managed job ended without a committed result'
            db.execute("UPDATE jobs SET status=?, error=?, updated=? WHERE id=? "
                       "AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                       (outcome, error, now, row['id']))
            _settle_gpu_spend(
                db,
                row['id'],
                managed_id,
                timing.get('job_duration'),
                timing.get('submitted_at'),
                timing.get('end_at'),
                now,
            )
        elif state == 'RUNNING':
            db.execute("UPDATE jobs SET status='RUNNING', updated=? WHERE id=? AND status='LAUNCHING'",
                       (now, row['id']))
        job = db.execute('SELECT status FROM jobs WHERE id=?', (row['id'],)).fetchone()
        return job is not None and job['status'] == 'CANCELLED' and state in MANAGED_ACTIVE - {'CANCELLING'}


def managed_queue_indexes(queue):
    by_name, by_id = defaultdict(list), defaultdict(list)
    for native in queue:
        if isinstance(native.get('job_name'), str):
            by_name[native['job_name']].append(native)
        if _valid_managed_id(native.get('job_id')):
            by_id[native['job_id']].append(native)
    return by_name, by_id


def reconcile_managed(cli, rows):
    by_name, by_id = managed_queue_indexes(cli.queue())
    for row in rows:
        native = _owned_native_row(cli, row, by_name, by_id)
        if native is None:
            continue
        try:
            if _record_managed_observation(row, native):
                cli.cancel(native['job_id'])
        except Exception as exc:
            log.warning('Managed job reconciliation pending for %s (%s)', row['id'], type(exc).__name__)


class ManagedDispatcher:
    """Keep detached submission and queue observation off the heartbeat loop."""

    # Local CLI processes share the controller's memory with queue observation.
    # Each slot is released on acknowledgement, independent of job lifetime.
    LAUNCH_CLIENTS = 3

    def __init__(self, cli):
        self.cli = cli
        self.submissions = []
        self.observation = None
        self._lock = Lock()
        self._pending = OrderedDict()
        self._submitting = set()

    def _submit(self):
        while True:
            with self._lock:
                if not self._pending:
                    return
                job_id, row = self._pending.popitem(last=False)
                self._submitting.add(job_id)
            try:
                submit_managed(self.cli, row)
            except Exception as exc:
                log.warning('Managed job submission pending for %s (%s)', job_id, type(exc).__name__)
            finally:
                with self._lock:
                    self._submitting.remove(job_id)

    def _observe(self, rows):
        try:
            reconcile_managed(self.cli, rows)
        except Exception as exc:
            log.warning('Managed job queue unavailable (%s)', type(exc).__name__)

    def tick(self, new, existing):
        # Only the heartbeat thread starts workers. Recheck each snapshot
        # transactionally in submit_managed before making any remote call.
        with self._lock:
            existing = [row for row in existing if row['id'] not in self._submitting]
            for row in new:
                if row['id'] not in self._submitting:
                    self._pending[row['id']] = row
            pending = len(self._pending)
        if existing and (self.observation is None or not self.observation.is_alive()):
            self.observation = Thread(target=self._observe, args=(existing,), daemon=True)
            self.observation.start()
        self.submissions = [thread for thread in self.submissions if thread.is_alive()]
        for _ in range(min(pending, self.LAUNCH_CLIENTS - len(self.submissions))):
            thread = Thread(target=self._submit, daemon=True)
            thread.start()
            self.submissions.append(thread)


def sky_client():
    import sky
    return sky


def mark_failed(job_id, message):
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='FAILED', error=?, updated=? WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')", (message, time.time(), job_id))


def request_state(sky, request_id):
    rows = sky.api_status(request_ids=[request_id], fields=['request_id', 'status'])
    if not rows:
        raise RuntimeError('SkyPilot request is not available')
    return getattr(rows[0].status, 'value', rows[0].status)


def save_dispatch(job_id, **values):
    with store.connect() as db:
        db.execute('UPDATE job_dispatch SET ' + ','.join(k+'=?' for k in values) + ' WHERE job_id=?', (*values.values(), job_id))


def recover_intent(sky, row, kind):
    # The intent is committed before the remote call. An ambiguous submission is
    # reconciled by cluster name, never blindly repeated after a lost response.
    requests = sky.api_status(all_status=True, cluster_name=(row['cluster'] or cluster_name(row['id'])))
    with store.connect() as db:
        known = {value for r in db.execute('SELECT launch_id,down_id FROM job_dispatch') for value in r if value}
    matches = [r for r in requests if str(r.request_id) not in known if r.cluster_name == (row['cluster'] or cluster_name(row['id'])) if r.name == 'sky.' + (row['method'] if kind == 'launch' else kind) and r.created_at >= row['intent_at'] - 5]
    if matches:
        latest = max(matches, key=lambda r: r.created_at)
        save_dispatch(row['id'], **{kind + '_id': str(latest.request_id), 'intent': None})


def reconcile_native_job(sky, row, launched):
    """Observe owned native completion; time alone never terminates a simulation."""
    if not isinstance(launched,(tuple,list)) or len(launched) != 2 or type(launched[0]) is not int:
        return None
    try:
        if row['native_job_id'] is not None and row['native_job_id'] != launched[0]:
            raise ValueError('Native ownership differs')
        if row['native_job_id'] is None:
            save_dispatch(row['id'],native_job_id=launched[0])
        if not row['native_check_id']:
            check = sky.queue(row['cluster'],skip_finished=False,all_users=True)
            save_dispatch(row['id'],native_check_id=str(check))
            return None
        state = request_state(sky,row['native_check_id'])
        if state not in ('SUCCEEDED','FAILED','CANCELLED'):
            return None
        queue = sky.get(row['native_check_id'])
        if state != 'SUCCEEDED':
            raise RuntimeError('Native observation is not acknowledged')
        if not isinstance(queue,list):
            raise ValueError()
        matches = [job for job in queue if job.get('job_id') == launched[0]]
        if len(matches) != 1:
            raise ValueError()
        status = getattr(matches[0]['status'],'value',matches[0]['status'])
    except sky.exceptions.ClusterDoesNotExist:
        status = 'ABSENT'
    except Exception:
        save_dispatch(row['id'],native_check_id=None,retry_after=time.time()+30)
        with store.connect() as db:
            db.execute("UPDATE jobs SET error=? WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                       ('Native physics completion unverified; reconciliation pending',row['id']))
        return None
    if status not in ('SUCCEEDED','FAILED','FAILED_SETUP','FAILED_DRIVER','CANCELLED','ABSENT'):
        save_dispatch(row['id'],native_check_id=None)
        with store.connect() as db:
            db.execute("UPDATE jobs SET error=NULL WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",(row['id'],))
        return None
    if row['status'] not in settings.TERMINAL:
        mark_failed(row['id'],'Native physics job ended without a committed result')
    return status


def cleanup_job(sky, row):
    if row['managed_id'] is None and row['launch_id'] is None and row['status'] in settings.TERMINAL:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            _settle_gpu_spend(db, row['id'], None, None, None, None, time.time())
    acknowledged = row['profile_json'] is not None and row['native_job_id'] is not None
    if row['launch_id'] and not acknowledged and request_state(sky, row['launch_id']) not in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
        if row['status'] == 'SUCCEEDED':
            return
        # Cancellation is asynchronous too. Wait until it is settled before down.
        if not row['cancel_id']:
            save_dispatch(row['id'], cancel_id=str(sky.api_cancel(row['launch_id'], silent=True)))
        return
    if row['cluster'] and row['status'] in ('SUCCEEDED', 'FAILED') and not row['retry_pending']:
        # Reuse only an acknowledged, finished submission. A fresh worker process
        # and temporary directory are used for every simulation.
        healthy = acknowledged or (row['launch_id'] and request_state(sky, row['launch_id']) == 'SUCCEEDED')
        if healthy and row['profile_json'] is not None:
            native = reconcile_native_job(sky,row,(row['native_job_id'],None) if acknowledged else sky.get(row['launch_id']))
            if native is None:
                return
            if native == 'ABSENT':
                with store.connect() as db:
                    db.execute('DELETE FROM worker_pool WHERE cluster=?',(row['cluster'],))
                    db.execute('UPDATE jobs SET cleaned=1 WHERE id=?',(row['id'],))
                (settings.DATA/row['id']/'callback-token').unlink(missing_ok=True)
                return
            healthy = native not in ('FAILED_SETUP','FAILED_DRIVER')
        if healthy:
            with store.connect() as db:
                db.execute('UPDATE worker_pool SET job_id=NULL,released=? WHERE cluster=?', (time.time(),row['cluster']))
                db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (row['id'],))
            (settings.DATA / row['id'] / 'callback-token').unlink(missing_ok=True)
            return
    if not row['down_id']:
        save_dispatch(row['id'], intent='down', intent_at=time.time())
        request_id = sky.down((row['cluster'] or cluster_name(row['id'])))
        save_dispatch(row['id'], down_id=str(request_id), intent=None)
        return
    state = request_state(sky, row['down_id'])
    if state not in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
        return
    try:
        sky.get(row['down_id'])
    except sky.exceptions.ClusterDoesNotExist:
        pass  # A failed placement may never have created a cluster.
    except Exception:
        save_dispatch(row['id'], down_id=None, retry_after=time.time()+30)
        return
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM worker_pool WHERE cluster=?', (row['cluster'],))
        current = db.execute('SELECT status FROM jobs WHERE id=?', (row['id'],)).fetchone()
        if row['retry_pending'] and current['status'] not in settings.TERMINAL:
            db.execute("UPDATE jobs SET status='QUEUED', started=NULL, error=NULL, updated=? WHERE id=?", (time.time(), row['id']))
            db.execute("UPDATE job_dispatch SET launch_id=NULL,down_id=NULL,cancel_id=NULL,cluster=NULL,method='launch',native_check_id=NULL,native_job_id=NULL,retry_pending=0,retry_after=? WHERE job_id=?", (time.time()+30, row['id']))
        else:
            if row['managed_id'] is None and row['launch_id'] is None:
                _settle_gpu_spend(db, row['id'], None, None, None, None, time.time())
            db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (row['id'],))
            for name in ('task.yaml', 'callback-token'):
                (settings.DATA / row['id'] / name).unlink(missing_ok=True)


def advance(sky, row):
    if row['method'] == 'managed':
        return
    if row['intent']:
        recover_intent(sky, row, row['intent'])
        return
    if row['retry_after'] > time.time():
        return
    if row['status'] in settings.TERMINAL or row['retry_pending']:
        cleanup_job(sky, row)
        return
    if row['profile_json'] is not None and row['native_job_id'] is not None:
        reconcile_native_job(sky,row,(row['native_job_id'],None))
        return
    if row['launch_id']:
        state = request_state(sky, row['launch_id'])
        if state not in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
            return
        try:
            launched = sky.get(row['launch_id'])
            if row['profile_json'] is not None:
                reconcile_native_job(sky,row,launched)
        except (sky.exceptions.ResourcesUnavailableError, sky.exceptions.ClusterNotUpError, sky.exceptions.ClusterDoesNotExist):
            # Tear down any partial placement before retrying the same job.
            # Preserve its identity, callback token and idempotency record.
            save_dispatch(row['id'], retry_pending=1)
            with store.connect() as db:
                db.execute("UPDATE jobs SET status='QUEUED', started=NULL, updated=? WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')", (time.time(), row['id']))
        except Exception:
            mark_failed(row['id'], 'Compute dispatch failed; contact the service operator')
        return
    if row['status'] != 'QUEUED':
        return  # A pre-upgrade launch remains owned by its existing worker.
    try:
        profile = _execution_profile(row)
    except ValueError:
        message = (gpu_routing.GPU_CIRCUIT_ERRORS['policy_mismatch']
                   if _is_gpu_row(row)
                   else 'Physics execution profile is unavailable; contact the service operator')
        now = time.time()
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                "UPDATE jobs SET status='FAILED', error=?, updated=? "
                "WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                (message, now, row['id']),
            )
            db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (row['id'],))
            if row['managed_id'] is None:
                db.execute(
                    "UPDATE gpu_spend_ledger SET settled_cents=0, settled_at=? "
                    "WHERE job_id=? AND settled_cents IS NULL",
                    (now, row['id']),
                )
        (settings.DATA / row['id'] / 'callback-token').unlink(missing_ok=True)
        return
    if profile is not None and profile.get('backend') == 'cuda':
        now = time.time()
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                "UPDATE jobs SET status='FAILED', error=?, updated=? "
                "WHERE id=? AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')",
                (gpu_routing.GPU_CIRCUIT_ERRORS['legacy_dispatch_refused'], now, row['id']),
            )
            db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (row['id'],))
            if row['managed_id'] is None:
                db.execute(
                    "UPDATE gpu_spend_ledger SET settled_cents=0, settled_at=? "
                    "WHERE job_id=? AND settled_cents IS NULL",
                    (now, row['id']),
                )
        (settings.DATA / row['id'] / 'callback-token').unlink(missing_ok=True)
        return
    image = profile['image'] if profile is not None else settings.WORKER_IMAGE
    task = sky.Task.from_yaml_config(task_config(row))
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute("UPDATE jobs SET status='LAUNCHING', updated=?, started=? WHERE id=? AND status='QUEUED'", (time.time(), time.time(), row['id'])).rowcount
        if not changed:
            return
        worker = None
        for candidate in db.execute('SELECT * FROM worker_pool WHERE job_id IS NULL AND retired=0 '
                                    'AND image=? AND released>? ORDER BY released DESC', (image,time.time()-540)):
            try:
                pooled = json.loads(candidate['profile_json']) if candidate['profile_json'] is not None else None
                compatible = ((profile is None and candidate['profile_json'] is None) or
                              (profile is not None and candidate['profile_json'] is not None and
                               _profile_fingerprint(profile) == _profile_fingerprint(pooled)))
            except (ValueError, TypeError):
                compatible = False
            if compatible:
                worker = candidate
                break
        cluster = worker['cluster'] if worker else cluster_name(row['id'])
        method = 'exec' if worker else 'launch'
        if worker:
            db.execute('UPDATE worker_pool SET job_id=? WHERE cluster=?', (row['id'],cluster))
        else:
            db.execute('INSERT INTO worker_pool(cluster,job_id,created,image,profile_json) VALUES(?,?,?,?,?)',
                       (cluster,row['id'],time.time(),image,
                        json.dumps(profile,sort_keys=True,separators=(',',':')) if profile is not None else None))
        db.execute("UPDATE job_dispatch SET intent='launch',intent_at=?,cluster=?,method=? WHERE job_id=?", (time.time(),cluster,method,row['id']))
    if worker:
        request_id = sky.exec(task, cluster_name=cluster)
    else:
        request_id = sky.launch(task, cluster_name=cluster,
                               idle_minutes_to_autostop=10, down=True)
    save_dispatch(row['id'], launch_id=str(request_id), intent=None)




def retire_worker(sky, row):
    """Keep idle-worker ownership until a checked native teardown completes."""
    cluster = row['cluster']
    if row['retire_retry_after'] > time.time():
        return
    if row['retire_down_id']:
        state = request_state(sky, row['retire_down_id'])
        if state not in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
            return
        try:
            sky.get(row['retire_down_id'])
            if state != 'SUCCEEDED':
                raise RuntimeError('Native teardown was not acknowledged')
        except sky.exceptions.ClusterDoesNotExist:
            pass
        except Exception:
            with store.connect() as db:
                db.execute('UPDATE worker_pool SET retire_down_id=NULL,retire_check_id=NULL,'
                           'retire_intent_at=NULL,retire_retry_after=? WHERE cluster=?',
                           (time.time()+30,cluster))
            return
        with store.connect() as db:
            db.execute('DELETE FROM worker_pool WHERE cluster=? AND retired=1 AND job_id IS NULL '
                       'AND retire_down_id=?',(cluster,row['retire_down_id']))
        return
    if row['retire_intent_at'] is not None:
        # Recover a lost submission acknowledgement without allocating another
        # teardown request or forgetting the cluster during controller restart.
        requests = sky.api_status(all_status=True,cluster_name=cluster)
        with store.connect() as db:
            known = {r[0] for r in db.execute('SELECT retire_down_id FROM worker_pool UNION '
                                             'SELECT down_id FROM job_dispatch') if r[0]}
        matches = [r for r in requests if r.cluster_name == cluster and r.name == 'sky.down' and
                   str(r.request_id) not in known and r.created_at >= row['retire_intent_at']-5]
        if matches:
            latest = max(matches,key=lambda r:r.created_at)
            with store.connect() as db:
                db.execute('UPDATE worker_pool SET retire_down_id=? WHERE cluster=?',
                           (str(latest.request_id),cluster))
        return
    if not row['retire_check_id']:
        request = sky.queue(cluster,skip_finished=False,all_users=True)
        with store.connect() as db:
            db.execute('UPDATE worker_pool SET retire_check_id=? WHERE cluster=?',(str(request),cluster))
        return
    state = request_state(sky,row['retire_check_id'])
    if state not in ('SUCCEEDED','FAILED','CANCELLED'):
        return
    try:
        queue = sky.get(row['retire_check_id'])
        terminal = {'SUCCEEDED','FAILED','FAILED_SETUP','FAILED_DRIVER','CANCELLED'}
        if state != 'SUCCEEDED' or not isinstance(queue,list) or any(
                getattr(job['status'],'value',job['status']) not in terminal for job in queue):
            raise RuntimeError('Native worker is not proven idle')
        requests = sky.api_status(all_status=True,cluster_name=cluster)
        if any(request.cluster_name == cluster and request.name in ('sky.launch','sky.exec') and
               getattr(request.status,'value',request.status) not in ('SUCCEEDED','FAILED','CANCELLED')
               for request in requests):
            raise RuntimeError('Native dispatch is still active')
    except sky.exceptions.ClusterDoesNotExist:
        with store.connect() as db:
            db.execute('DELETE FROM worker_pool WHERE cluster=? AND retired=1 AND job_id IS NULL',
                       (cluster,))
        return
    except Exception:
        with store.connect() as db:
            db.execute('UPDATE worker_pool SET retire_check_id=NULL,retire_retry_after=? WHERE cluster=?',
                       (time.time()+30,cluster))
        return
    with store.connect() as db:
        db.execute('UPDATE worker_pool SET retire_intent_at=? WHERE cluster=?',(time.time(),cluster))
    request = sky.down(cluster)
    with store.connect() as db:
        db.execute('UPDATE worker_pool SET retire_down_id=? WHERE cluster=?',(str(request),cluster))


def tick(managed=None, *, route_managed=False):
    sky = sky_client()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE worker_pool SET retired=1 WHERE job_id IS NULL AND "
                   "(released<? OR image IS NULL OR image!=?) AND NOT EXISTS "
                   "(SELECT 1 FROM job_dispatch d JOIN jobs j ON j.id=d.job_id "
                   "WHERE d.cluster=worker_pool.cluster AND j.cleaned=0)",
                   (time.time()-660,settings.WORKER_IMAGE))
        retiring = db.execute("SELECT * FROM worker_pool WHERE retired=1 AND job_id IS NULL "
                              "AND NOT EXISTS (SELECT 1 FROM job_dispatch d JOIN jobs j "
                              "ON j.id=d.job_id WHERE d.cluster=worker_pool.cluster AND j.cleaned=0)").fetchall()
        for old in db.execute('SELECT id FROM jobs WHERE cleaned=1 AND updated<?', (time.time()-30*86400,)).fetchall():
            shutil.rmtree(settings.DATA / old['id'], ignore_errors=True)
            db.execute('DELETE FROM job_dispatch WHERE job_id=?', (old['id'],))
            db.execute('DELETE FROM jobs WHERE id=?', (old['id'],))
        db.execute(
            'DELETE FROM gpu_spend_ledger WHERE settled_at IS NOT NULL AND settled_at<?',
            (time.time()-90*86400,),
        )
        db.execute("INSERT OR IGNORE INTO job_dispatch(job_id) SELECT id FROM jobs WHERE cleaned=0")
        rows = db.execute("SELECT jobs.*,job_dispatch.* FROM jobs JOIN job_dispatch ON jobs.id=job_dispatch.job_id WHERE cleaned=0 ORDER BY (status='QUEUED'),created").fetchall()
    for worker in retiring:
        try:
            retire_worker(sky,worker)
        except sky.exceptions.ClusterDoesNotExist:
            with store.connect() as db:
                db.execute('DELETE FROM worker_pool WHERE cluster=? AND retired=1 AND job_id IS NULL',
                           (worker['cluster'],))
        except Exception as exc:
            log.warning('Worker retirement pending for %s (%s)',worker['cluster'],type(exc).__name__)
    new, existing = [], []
    for row in rows:
        if row['method'] == 'managed':
            if (managed is not None and row['managed_scope'] == managed.cli.scope
                    and row['managed_status'] not in MANAGED_TERMINAL):
                existing.append(row)
            continue
        if _unclaimed_dispatch(row) and row['status'] == 'CANCELLED' and row['started'] is None:
            now = time.time()
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if row['managed_id'] is None and not row['intent']:
                    db.execute(
                        "UPDATE gpu_spend_ledger SET settled_cents=0, settled_at=? "
                        "WHERE job_id=? AND settled_cents IS NULL",
                        (now, row['id']),
                    )
                db.execute('UPDATE jobs SET cleaned=1 WHERE id=?', (row['id'],))
            (settings.DATA / row['id'] / 'callback-token').unlink(missing_ok=True)
            continue
        if _unclaimed_dispatch(row) and row['status'] == 'QUEUED':
            if route_managed:
                new.append(row)
                continue
            if _is_gpu_row(row) and managed is not None:
                new.append(row)
                continue
        try:
            advance(sky, row)
        except Exception as exc:
            # Remote exception messages can contain credentials. Keep logs minimal.
            log.warning('Dispatch reconciliation pending for %s (%s)', row['id'], type(exc).__name__)
    if managed is not None:
        managed.tick(new, existing)


def main():
    import fcntl
    import signal
    import sys
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logging.basicConfig(level=logging.INFO)
    store.init()
    # Prevent competing dispatchers even when a process is accidentally started twice.
    with (settings.DATA / "controller.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        mode = os.environ.get('QSIM_DISPATCH_MODE', 'legacy')
        if mode not in ('legacy', 'managed'):
            raise ValueError('Unknown QSIM_DISPATCH_MODE')
        cli = _managed_config()
        if mode == 'managed' and cli is None:
            raise ValueError('Managed Jobs requires QSIM_MANAGED_INSTANCE')
        managed = ManagedDispatcher(cli) if cli is not None else None
        while True:
            try:
                tick(managed, route_managed=mode == 'managed')
                (settings.DATA / "controller-heartbeat").write_text(str(time.time()))
            except Exception:
                log.exception("Dispatcher iteration failed")
            time.sleep(3)


if __name__ == "__main__":
    main()
