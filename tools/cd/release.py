"""Main CI artifact promotion; credentials and deployment inventory stay local."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
import tarfile
import urllib.request

REPOSITORY = 'Wehden/wqs-quantum-sim'
TARGETS = ('api', 'controller', 'worker')
CUDA_TARGET = 'worker-qsim-cuda'
ALL_TARGETS = ('api', 'controller', 'worker', 'worker-qsim-cuda')
ROLES = {'api': 'api', 'admin': 'api', 'controller': 'controller', 'observer': 'controller'}


class BackupToolsError(ValueError):
    """The mounted backup configuration and installed tools could not be verified."""


class BootstrapRequiredError(ValueError):
    """Bootstrap gate refusal with a fixed, public-safe CLI diagnostic."""


def run(args, timeout=120, env=None):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout, env=env).stdout.strip()


def verify_creation(raw, expected_id):
    """Accept only this invocation's creation result, never restore evidence."""
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError('Duplicate backup result field')
            value[key] = item
        return value
    result = json.loads(raw, object_pairs_hook=pairs)
    if (not isinstance(result, dict)
            or set(result) != {'evidence_type', 'created', 'backup_id'}
            or result['evidence_type'] != 'creation_result'
            or result['created'] is not True
            or result['backup_id'] != expected_id):
        raise ValueError('Matching successful backup creation result required')
    return result


def github(path):
    req = urllib.request.Request('https://api.github.com/repos/' + REPOSITORY + '/' + path,
        headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def eligible(event):
    job = event.get('workflow_run', {})
    return (event.get('repository', {}).get('full_name', '').lower() == REPOSITORY.lower()
        and job.get('head_repository', {}).get('full_name', '').lower() == REPOSITORY.lower()
        and job.get('event') == 'push' and job.get('head_branch') == 'main'
        # GitHub's run-name is a display title, not the workflow identity.
        and job.get('path') == '.github/workflows/ci.yml' and job.get('conclusion') == 'success'
        and re.fullmatch('[0-9a-f]{40}', job.get('head_sha', '')) is not None)


def current(sha):
    return github('git/ref/heads/main')['object']['sha'] == sha


def cuda_requested(sha, planned_head):
    """Select a single reviewed head and the merge commit that introduces it."""
    if not planned_head:
        return False
    if not re.fullmatch(r'[0-9a-f]{40}', planned_head):
        raise ValueError('Full CUDA canary PR head required')
    headers = run(['git', 'cat-file', 'commit', sha]).split('\n\n', 1)[0]
    parents = [line.removeprefix('parent ') for line in headers.splitlines() if line.startswith('parent ')]
    return sha == planned_head or (len(parents) == 2 and parents[1] == planned_head)


def gate(event):
    if eligible(event) and current(event['workflow_run']['head_sha']):
        return event['workflow_run']['head_sha']
    return ''


def write_record(path, data):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as out:
        json.dump(data, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_config(archive, image):
    # Adapted from HousePanel's archive verifier: never extract paths to disk.
    with tarfile.open(archive, 'r:*') as bundle:
        def read_member(name):
            member = bundle.getmember(name)
            if not member.isfile() or member.size > 1024 * 1024:
                raise ValueError('Invalid image configuration member')
            return bundle.extractfile(member).read()
        manifests = json.loads(read_member('manifest.json'))
        if len(manifests) != 1 or manifests[0]['RepoTags'] != [image]:
            raise ValueError('Expected exactly one tagged release image')
        payload = read_member(manifests[0]['Config'])
    return 'sha256:' + hashlib.sha256(payload).hexdigest(), json.loads(payload)


def verify_loaded_content(actual, expected, sha):
    # Docker backends expose different image IDs and may add empty legacy fields.
    def normalized(value):
        if isinstance(value, dict):
            return {k: normalized(v) for k, v in value.items() if v not in (None, '', False, [], {})}
        return value
    if (actual['Os'] != expected['os'] or actual['Architecture'] != expected['architecture']
            or actual.get('Variant', '') != expected.get('variant', '')
            or actual['RootFS'] != {'Type': expected['rootfs']['type'], 'Layers': expected['rootfs']['diff_ids']}
            or normalized(actual['Config']) != normalized(expected['config'])
            or actual['Config'].get('Labels', {}).get('org.opencontainers.image.revision') != sha):
        raise ValueError('Loaded image content mismatch')


def validate_bundle(root, sha, cuda_canary=True):
    if (root / (CUDA_TARGET + '.json')).exists() != cuda_canary or (
            (root / (CUDA_TARGET + '.tar')).exists() != cuda_canary):
        raise ValueError('CUDA artifact must match the requested release mode')
    result = {}
    for target in ALL_TARGETS if cuda_canary else TARGETS:
        record = json.loads((root / (target + '.json')).read_text())
        if (record['schema'] != 1 or record['source_sha'] != sha or record['target'] != target
                or record['archive'] != target + '.tar' or record['platform'] != 'linux/amd64'
                or record['image_ref'] != 'wqs-release-ci:' + target + '-' + sha
                or not re.fullmatch('sha256:[a-f0-9]{64}', record['config_digest'])):
            raise ValueError('Invalid release manifest')
        with (root / record['archive']).open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != record['archive_sha256']:
            raise ValueError('Archive checksum mismatch')
        config_digest, config = archive_config(root / record['archive'], record['image_ref'])
        if config_digest != record['config_digest'] or config['os'] + '/' + config['architecture'] != record['platform']:
            raise ValueError('Image config identity mismatch')
        if config.get('config', {}).get('Labels', {}).get('org.opencontainers.image.revision') != sha:
            raise ValueError('Image source mismatch')
        if target == CUDA_TARGET and not re.fullmatch(r'[0-9a-f]{64}', record.get('native_sha256', '')):
            raise ValueError('Missing CI CUDA module identity')
        result[target] = record
    return result


def acceptance_token(config):
    options = config.get('acceptance')
    if not isinstance(options, dict) or set(options) != {'api_url', 'admin_health_url', 'token_file'}:
        raise ValueError('Complete acceptance configuration required')
    for name in ('api_url', 'admin_health_url'):
        value = options[name]
        if not isinstance(value, str) or any(ord(c) <= 32 or ord(c) >= 127 for c in value):
            raise ValueError('Invalid acceptance URL')
        url = urllib.parse.urlsplit(value)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password
                or url.query or url.fragment):
            raise ValueError('Invalid acceptance URL')
        _ = url.port
    value = options['token_file']
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError('Absolute acceptance token path required')
    try:
        with Path(value).open() as source:
            token = source.read(4097).strip()
    except (OSError, UnicodeError):
        raise ValueError('Acceptance token unavailable') from None
    if not token or len(token) > 4096 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
        raise ValueError('Invalid acceptance token')
    return token


def validate_config(config):
    if not config.get('bootstrap_verified'):
        raise BootstrapRequiredError('Bootstrap verification required')
    acceptance_token(config)
    for field in ('namespace', 'registry', 'state_dir', 'smoke_owner'):
        if not isinstance(config.get(field), str) or not config[field]:
            raise ValueError('Missing private configuration')
    references = config.get('required_secrets')
    if not isinstance(references, list) or not 1 <= len(references) <= 16:
        raise ValueError('Required secret inventory must contain 1 to 16 references')
    names = set()
    for reference in references:
        if not isinstance(reference, dict) or set(reference) != {'name', 'keys'}:
            raise ValueError('Invalid secret reference')
        name, keys = reference['name'], reference['keys']
        if (not isinstance(name, str) or len(name) > 253
                or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                           for label in name.split('.')) or name in names):
            raise ValueError('Invalid or duplicate secret name')
        names.add(name)
        if (not isinstance(keys, list) or not 1 <= len(keys) <= 64
                or any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,253}', key)
                       for key in keys) or len(set(keys)) != len(keys)):
            raise ValueError('Invalid required secret keys')
    if not Path(config['state_dir']).is_absolute():
        raise ValueError('State directory must be absolute')
    if set(config['roles']) != set(ROLES):
        raise ValueError('All four service roles required')
    for role in config['roles'].values():
        if not all(re.fullmatch('[a-z0-9][a-z0-9.-]*', role.get(k, '')) for k in ('deployment', 'container')):
            raise ValueError('Invalid role mapping')
    if len({r['deployment'] for r in config['roles'].values()}) != 4:
        raise ValueError('Roles require distinct deployments')
    for field in ('backup_command', 'verify_command'):
        command = config.get(field)
        if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
            raise ValueError('Private backup and verification commands required')
    if not re.fullmatch('[a-z0-9][a-z0-9.-]*', config['namespace']):
        raise ValueError('Invalid namespace')
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9./:_-]+', config['registry']):
        raise ValueError('Invalid registry prefix')


class Deployer:
    def __init__(self, config):
        validate_config(config)
        self.config = config
        self.managed_instance = None
        self.dispatch_mode = 'legacy'

    def kube(self, *args, timeout=120):
        return run(['kubectl', '-n', self.config['namespace'], *args], timeout)

    def preflight_backup_tools(self):
        # Keep the hosted gate independent of the private runner's backup dependencies.
        try:
            result = run([sys.executable, '-m', 'tools.backup.live', '--check-tools',
                          '--config', '/private/backup/config.json'])
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise BackupToolsError from None
        if result != 'backup-tools-verified':
            raise BackupToolsError

    def preflight_secrets(self):
        # kubectl retrieves the object internally, but emits only nonempty key
        # names. Neither encoded values nor raw diagnostics reach release logs.
        template = '{{range $key, $value := .data}}{{if $value}}{{$key}}{{"\\n"}}{{end}}{{end}}'
        for reference in self.config['required_secrets']:
            for attempt in range(2):
                try:
                    keys = set(self.kube('get', 'secret', reference['name'],
                        '--request-timeout=8s', '-o', 'go-template=' + template, timeout=10).splitlines())
                    break
                except (subprocess.SubprocessError, OSError):
                    if attempt == 1:
                        raise RuntimeError('Required secret unavailable; inspect private inventory') from None
                    time.sleep(1)
            if not set(reference['keys']).issubset(keys):
                raise ValueError('Required secret key missing or empty; inspect private inventory')

    def control(self, action, sha):
        role = self.config['roles']['api']
        args = ['exec', 'deployment/' + role['deployment'], '-c', role['container'], '--',
                'python', '-m', 'qsim.release_control', action, '--release', sha]
        if action == 'smoke':
            args += ['--smoke-owner', self.config['smoke_owner']]
        return json.loads(self.kube(*args))

    def drained(self, sha):
        state = self.control('status', sha)
        if state['protocol'] != 1 or state['release'] != sha:
            raise ValueError('Release lost its admission hold')
        return state['pending'] == 0

    def wait_drain(self, sha):
        while not self.drained(sha):
            time.sleep(5)

    def publish(self, root, records, sha):
        images = {}
        for target, record in records.items():
            # Register each tag before the command: a failed command may have
            # completed its side effect before losing the daemon connection.
            local_tags = [record['image_ref']]
            published = False
            try:
                run(['docker', 'load', '-i', str(root / record['archive'])], 600)
                info = json.loads(run(['docker', 'image', 'inspect', record['image_ref']]))[0]
                _, expected = archive_config(root / record['archive'], record['image_ref'])
                verify_loaded_content(info, expected, sha)
                repo = self.config['registry'].rstrip('/') + '/' + target
                tag = repo + ':' + sha
                local_tags.append(tag)
                run(['docker', 'tag', record['image_ref'], tag])
                run(['docker', 'push', tag], 600)
                info = json.loads(run(['docker', 'image', 'inspect', tag]))[0]
                digests = [d for d in info.get('RepoDigests', []) if re.fullmatch(re.escape(repo) + '@sha256:[a-f0-9]{64}', d)]
                if len(digests) != 1:
                    raise ValueError('Ambiguous registry image identity')
                images[target] = digests[0]
                published = True
            finally:
                cleanup_failed = False
                for local_tag in reversed(local_tags):
                    try:
                        run(['docker', 'image', 'rm', local_tag])
                    except (subprocess.SubprocessError, OSError):
                        cleanup_failed = True
                        print('Local release image cleanup failed; inspect the deployment runner', file=sys.stderr)
                # Preserve the original publishing failure, but never report a
                # successful stage if its local image cleanup failed.
                if cleanup_failed and published:
                    raise RuntimeError('Local release image cleanup incomplete')
        return images

    def capture(self):
        result = {}
        for role, mapping in self.config['roles'].items():
            live = json.loads(self.kube('get', 'deployment', mapping['deployment'], '-o', 'json'))
            if role == 'controller' and live['spec'].get('strategy', {}).get('type', 'RollingUpdate') != 'Recreate':
                raise ValueError('Controller requires Recreate to transfer its exclusive lock')
            if live['spec'].get('replicas', 1) != 1:
                raise ValueError('Release requires single-replica application roles')
            container = next(c for c in live['spec']['template']['spec']['containers'] if c['name'] == mapping['container'])
            result[role] = {'image': container['image']}
            env = {e['name']: e.get('value') for e in container.get('env', [])}
            if role == 'api':
                result[role]['physics_enabled'] = env.get('QSIM_PHYSICS_ENABLED')
                result[role]['gpu_routing_enabled'] = env.get('QSIM_GPU_ROUTING_ENABLED')
                result[role]['gpu_28q_enabled'] = env.get('QSIM_GPU_28Q_ENABLED')
                result[role]['gpu_30q_enabled'] = env.get('QSIM_GPU_30Q_ENABLED')
            if role in ('api', 'controller'):
                result[role]['worker_image'] = env.get('QSIM_WORKER_IMAGE')
                result[role]['cuda_worker_image'] = env.get('QSIM_CUDA_WORKER_IMAGE')
                result[role]['cuda_native_sha256'] = env.get('QSIM_CUDA_NATIVE_SHA256')
                result[role]['gpu_env'] = {
                    key: value for key, value in sorted(env.items())
                    if key.startswith(('QSIM_CUDA_', 'QSIM_GPU_'))
                }
            if role == 'controller':
                result[role]['dispatch_mode'] = env.get('QSIM_DISPATCH_MODE', 'legacy')
                result[role]['managed_instance'] = env.get('QSIM_MANAGED_INSTANCE')
        return result

    def apply(self, role, images, sha, *, cuda_native_sha=None, enable_28q=True, enable_30q=False):
        if enable_30q and not enable_28q:
            raise ValueError('28q GPU tier must be enabled before 30q')
        mapping = self.config['roles'][role]
        container = {'name': mapping['container'], 'image': images[ROLES[role]]}
        has_cuda = CUDA_TARGET in images
        if has_cuda:
            if not isinstance(cuda_native_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', cuda_native_sha):
                raise ValueError('Missing CUDA native module SHA-256')
        elif cuda_native_sha is not None:
            raise ValueError('CUDA worker image required with CUDA native SHA-256')
        if role == 'api':
            # The owning hold is already durable before candidate deployment.
            container['env'] = [
                {'name': 'QSIM_PHYSICS_ENABLED', 'value': '1', 'valueFrom': None},
                {'name': 'QSIM_WORKER_IMAGE', 'value': images['worker'], 'valueFrom': None},
            ]
            if has_cuda:
                container['env'] += [
                    {'name': 'QSIM_CUDA_WORKER_IMAGE', 'value': images[CUDA_TARGET], 'valueFrom': None},
                    {'name': 'QSIM_CUDA_NATIVE_SHA256', 'value': cuda_native_sha, 'valueFrom': None},
                    {'name': 'QSIM_GPU_ROUTING_ENABLED', 'value': '1', 'valueFrom': None},
                    {'name': 'QSIM_GPU_28Q_ENABLED', 'value': '1' if enable_28q else '0', 'valueFrom': None},
                    {'name': 'QSIM_GPU_30Q_ENABLED', 'value': '1' if enable_30q else '0', 'valueFrom': None},
                ]
        if role == 'controller':
            container['env'] = [{'name': 'QSIM_WORKER_IMAGE', 'value': images['worker'], 'valueFrom': None}]
            if has_cuda:
                container['env'] += [
                    {'name': 'QSIM_CUDA_WORKER_IMAGE', 'value': images[CUDA_TARGET], 'valueFrom': None},
                    {'name': 'QSIM_CUDA_NATIVE_SHA256', 'value': cuda_native_sha, 'valueFrom': None},
                ]
            if self.managed_instance is not None:
                container['env'] += [
                    {'name': 'QSIM_DISPATCH_MODE', 'value': self.dispatch_mode, 'valueFrom': None},
                    {'name': 'QSIM_MANAGED_INSTANCE', 'value': self.managed_instance, 'valueFrom': None},
                ]
        patch = {'spec': {'template': {'metadata': {'annotations': {'wqsim-release-sha': sha}},
                  'spec': {'containers': [container]}}}}
        self.kube('patch', 'deployment', mapping['deployment'], '--type=strategic', '-p', json.dumps(patch))
        self.kube('rollout', 'status', 'deployment/' + mapping['deployment'], '--timeout=300s', timeout=320)

    def verify_dispatch(self):
        """Prove the running controller can read its owner-scoped queue."""
        role = self.config['roles']['controller']
        probe = (
            'import os; from qsim.controller import _managed_config; '
            'cli=_managed_config(); cli.queue(); '
            'print(os.environ.get("QSIM_DISPATCH_MODE"), cli.scope)'
        )
        mode, scope = self.kube('exec', 'deployment/' + role['deployment'], '-c', role['container'],
                                '--', 'python', '-c', probe).split()
        if mode != self.dispatch_mode or not re.fullmatch(r'[0-9a-f]{64}', scope):
            raise ValueError('Managed dispatcher readback mismatch')
        return scope

    def rehearse_dispatch_backout(self, sha, images, scope, *, cuda_native_sha=None):
        # With both public and smoke admissions closed, prove the same exact
        # controller can route new work to legacy while retaining managed scope.
        sealed = self.control('seal-smoke', sha)
        if sealed['release'] != sha or sealed['pending'] or sealed['smoke_owner']:
            raise ValueError('Sealed and drained admission required for backout rehearsal')
        for mode in ('legacy', 'managed'):
            self.wait_drain(sha)
            self.dispatch_mode = mode
            self.apply('controller', images, sha, cuda_native_sha=cuda_native_sha)
            if self.verify_dispatch() != scope:
                raise ValueError('Managed scope changed during backout rehearsal')
        return {'legacy_route_verified': True, 'managed_route_restored': True, 'scope': scope}

    def cuda_canary(self, sha, image, native_sha, preflight):
        role = self.config['roles']['controller']
        result = json.loads(self.kube(
            'exec', 'deployment/' + role['deployment'], '-c', role['container'], '--',
            'python', '-m', 'qsim.held_cuda',
            '--sha', sha, '--owner', self.config['smoke_owner'], '--image', image,
            '--native-sha', native_sha, '--catalog-sha', preflight['catalog_sha256'], timeout=None,
        ))
        if result.get('managed_id') is None:
            raise ValueError('New held CUDA acceptance requires a managed job')
        verify_cuda_acceptance(result, sha, self.config['smoke_owner'], image, native_sha)
        if result.get('catalog_sha256') != preflight['catalog_sha256']:
            raise ValueError('CUDA scheduler preflight identity mismatch')
        result['preflight'] = preflight
        return result

    def deploy(self, root, sha, run_id, *, cuda_preflight=None, managed_dispatch=False,
               include_28q=True, include_30q=False):
        if include_30q and not include_28q:
            raise ValueError('28q GPU tier must be enabled before 30q')
        if not re.fullmatch('[0-9a-f]{40}', sha) or not str(run_id).isdigit():
            raise ValueError('Invalid release identity')
        ci_run = github('actions/runs/' + str(run_id))
        if not eligible({'repository': {'full_name': REPOSITORY}, 'workflow_run': ci_run}) or ci_run['head_sha'] != sha:
            raise ValueError('Successful exact-main push CI required')
        records = validate_bundle(root, sha, cuda_canary=True)
        cuda_native_sha = records[CUDA_TARGET]['native_sha256']
        state_dir = Path(self.config['state_dir'])
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (state_dir / 'lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            receipt_path = state_dir / 'deployment.json'
            if receipt_path.exists():
                previous = json.loads(receipt_path.read_text())
                if previous['status'] != 'verified':
                    raise ValueError('Prior deployment requires operator recovery')
                if previous['sha'] == sha:
                    previous_images = previous.get('images', {})
                    verify_acceptance(
                        previous['acceptance'],
                        sha,
                        include_28q=include_28q,
                        include_30q=include_30q,
                        worker_image=previous_images.get('worker'),
                        cuda_worker_image=previous_images.get(CUDA_TARGET),
                        cuda_native_sha=cuda_native_sha,
                        smoke_owner=self.config['smoke_owner'],
                        managed_scope=previous.get('managed_scope'),
                    )
                    if managed_dispatch and previous.get('dispatch_mode') != 'managed':
                        raise ValueError('Release already verified with legacy dispatch; a new exact revision is required')
                    if bool(previous.get('cuda_canary')) != (cuda_preflight is not None):
                        raise ValueError('Release already verified in another mode')
                    if cuda_preflight is not None:
                        verify_cuda_acceptance(previous['cuda_canary'], sha, self.config['smoke_owner'],
                                               previous_images[CUDA_TARGET], cuda_native_sha)
                    return previous
            if not current(sha):
                raise ValueError('Release superseded')
            self.preflight_secrets()
            self.preflight_backup_tools()
            # This must fail on old application versions, before publishing or mutation.
            state = self.control('status', sha)
            if state['protocol'] != 1 or state['release']:
                raise ValueError('Bootstrap missing or admission already held')
            if cuda_preflight is not None:
                validate_cuda_preflight(cuda_preflight)
            receipt = {'schema': 1, 'sha': sha, 'ci_run': str(run_id), 'status': 'preparing',
                       'started': time.time(), 'previous': self.capture(), 'artifacts': records}
            old_controller = receipt['previous']['controller']
            old_mode = old_controller.get('dispatch_mode', 'legacy')
            if old_mode not in ('legacy', 'managed'):
                raise ValueError('Unrecognized live dispatcher mode')
            if managed_dispatch or old_mode == 'managed':
                self.dispatch_mode = 'managed'
                self.managed_instance = old_controller.get('managed_instance') or ('wqs-' + self.config['namespace'])
                receipt['dispatch_mode'] = 'managed'
            write_record(receipt_path, receipt)
            try:
                receipt['images'] = self.publish(root, records, sha)
                receipt['status'] = 'holding'
                write_record(receipt_path, receipt)
                self.control('hold', sha)
                self.wait_drain(sha)
                evidence_env = {
                    **os.environ,
                    'WQS_RELEASE_SHA': sha,
                    'WQS_INCLUDE_28Q': '1' if include_28q else '0',
                    'WQS_INCLUDE_30Q': '1' if include_30q else '0',
                }
                backup_set_id = uuid.uuid4().hex
                receipt['backup_requested_id'] = backup_set_id
                write_record(receipt_path, receipt)
                backup_env = {**evidence_env, 'WQS_BACKUP_SET_ID': backup_set_id}
                backup = verify_creation(run(self.config['backup_command'], 600, env=backup_env), backup_set_id)
                receipt['backup_id'] = backup['backup_id']
                receipt['backup_evidence_type'] = 'creation_result'
                receipt['backup_completed'] = time.time()
                if not current(sha):
                    raise ValueError('Release superseded before mutation; hold retained for operator')
                self.preflight_secrets()
                receipt['status'] = 'deploying'
                write_record(receipt_path, receipt)
                for role in ('controller', 'observer', 'admin', 'api'):
                    if role == 'api':
                        self.apply(
                            role, receipt['images'], sha,
                            cuda_native_sha=cuda_native_sha,
                            enable_28q=include_28q,
                            enable_30q=include_30q,
                        )
                    else:
                        self.apply(role, receipt['images'], sha, cuda_native_sha=cuda_native_sha)
                if self.dispatch_mode == 'managed':
                    receipt['managed_scope'] = self.verify_dispatch()
                    write_record(receipt_path, receipt)
                # Only the private verifier's identity may submit during acceptance.
                self.control('smoke', sha)
                if cuda_preflight is not None:
                    receipt['status'] = 'cuda_canary'
                    write_record(receipt_path, receipt)
                    receipt['cuda_canary'] = self.cuda_canary(
                        sha, receipt['images'][CUDA_TARGET], cuda_native_sha,
                        validate_cuda_preflight(cuda_preflight),
                    )
                    self.wait_drain(sha)
                    receipt['status'] = 'deploying'
                    write_record(receipt_path, receipt)
                verification = json.loads(run(self.config['verify_command'], None, env=evidence_env))
                verify_acceptance(
                    verification,
                    sha,
                    include_28q=include_28q,
                    include_30q=include_30q,
                    worker_image=receipt['images']['worker'],
                    cuda_worker_image=receipt['images'][CUDA_TARGET],
                    cuda_native_sha=cuda_native_sha,
                    smoke_owner=self.config['smoke_owner'],
                    managed_scope=receipt.get('managed_scope'),
                )
                receipt['acceptance'] = verification
                self.wait_drain(sha)
                if self.dispatch_mode == 'managed' and old_mode != 'managed':
                    receipt['dispatch_backout'] = self.rehearse_dispatch_backout(
                        sha, receipt['images'], receipt['managed_scope'], cuda_native_sha=cuda_native_sha)
                if not current(sha):
                    raise ValueError('Release superseded before admission open; hold retained')
                receipt['status'] = 'acceptance_passed'
                write_record(receipt_path, receipt)
                self.control('open', sha)
                receipt['status'] = 'verified'
                receipt['completed'] = time.time()
                write_record(receipt_path, receipt)
                write_record(state_dir / (sha + '.json'), receipt)
                return receipt
            except BaseException:
                failed_stage=receipt['status']
                receipt['status'] = 'failed'
                if failed_stage in ('holding','deploying','cuda_canary','acceptance_passed','verified'):
                    # Reconcile an uncertain open acknowledgement or final
                    # receipt failure without cancelling any accepted jobs.
                    try:
                        held=self.control('hold',sha)
                        receipt['hold_recovery']='verified' if held.get('release')==sha else 'unverified'
                    except BaseException:
                        receipt['hold_recovery']='unverified'
                write_record(receipt_path, receipt)
                write_record(state_dir / (sha + '.json'), receipt)
                raise


def validate_cuda_preflight(value):
    match = re.fullmatch(r'([0-9]{10}):([0-9a-f]{64}):([0-9a-f]{40})', value)
    if match is None or not 0 <= time.time() - int(match[1]) <= 7200:
        raise ValueError('Current live placement catalog and policy receipt required')
    return {'observed_at': int(match[1]), 'catalog_sha256': match[2], 'policy_revision': match[3]}


_CLOUD_PROVIDERS = frozenset({'runpod'})


def verify_managed_receipt(record, image, identifier, owner, *, gpus=0, memory=4, storage=0, allow_cloud=False):
    scope, name = record.get('managed_scope'), record.get('managed_name')
    job_id = record.get('managed_id')
    allocation = record.get('allocation', {})
    intent = record.get('intent_at')
    terminal, retired = record.get('terminal_at'), record.get('retired_at')
    now = time.time()
    if (not isinstance(scope, str) or not re.fullmatch(r'[0-9a-f]{64}', scope)
            or type(job_id) is not int or job_id < 1 or type(allocation) is not dict
            or not all(type(value) in (int, float) and 0 < value < float('inf')
                       for value in (terminal, retired, allocation.get('observed_at')))
            or not terminal < retired <= now
            or allocation.get('worker_image') != image
            or type(allocation.get('gpus')) not in (int, float) or allocation['gpus'] != gpus):
        raise ValueError('Managed job allocation or retirement mismatch')
    if intent is not None:
        if (type(intent) not in (int, float) or not 0 < intent < float('inf')
                or not intent <= terminal or not intent <= allocation['observed_at']):
            raise ValueError('Managed job allocation or retirement mismatch')
    is_cloud = allocation.get('allocation_kind') == 'cloud_managed'
    if is_cloud:
        alloc_retired = allocation.get('retired_at')
        if (not allow_cloud
                or gpus != 1
                or allocation.get('provider') not in _CLOUD_PROVIDERS
                or not isinstance(allocation.get('cluster'), str) or not allocation['cluster']
                or not allocation['observed_at'] <= retired
                or type(alloc_retired) not in (int, float) or alloc_retired != retired):
            raise ValueError('Managed cloud job allocation mismatch')
    else:
        if (not allocation['observed_at'] < retired
                or allocation.get('runtime_digest') != image.rsplit('@', 1)[-1]
                or any(not isinstance(allocation.get(key), str) or not allocation[key]
                       for key in ('pod_uid', 'hostname', 'cluster'))
                or any(type(allocation.get(key)) not in (int, float) or not minimum <= allocation[key] < float('inf')
                       for key, minimum in (('cpus', 2), ('memory_bytes', memory * 10**9),
                                            ('storage_bytes', storage * 10**9)))):
            raise ValueError('Managed job allocation or retirement mismatch')
    if not re.fullmatch(rf'[a-z0-9-]+-{job_id}(?:-[a-z0-9]{{4,8}})?', allocation['cluster']):
        raise ValueError('Managed job allocation ID mismatch')
    name_digest = hashlib.sha256(json.dumps([scope, identifier, owner], sort_keys=True,
                                            separators=(',', ':')).encode()).hexdigest()
    if name != 'wqs-' + name_digest[:24]:
        raise ValueError('Managed job ownership mismatch')
    return (scope, job_id)


def verify_cuda_acceptance(receipt, sha, owner, image, native_sha):
    context, result = receipt.get('context', {}), receipt.get('result', {})
    if receipt.get('managed_id') is not None:
        verify_managed_receipt(receipt, image, sha, owner, gpus=1, memory=16, storage=30)
    else:
        # Historical receipts can still be read. Deployment requires a managed receipt.
        placed = receipt.get('placed', {})
        accelerators = placed.get('accelerators')
        if (receipt.get('cluster') != 'wqs-cuda-' + sha[:20]
                or type(receipt.get('native_job_id')) is not int or receipt['native_job_id'] < 1
                or not receipt.get('launch_request') or not receipt.get('down_request')
                or placed.get('nodes') != 1 or not isinstance(accelerators, dict)
                or len(accelerators) != 1 or next(iter(accelerators.values())) != 1
                or any(type(placed.get(key)) not in (int, float) or not minimum <= placed[key] < float('inf')
                       for key, minimum in (('cpus', 2), ('memory_gb', 16)))):
            raise ValueError('Complete held CUDA allocation evidence required')
    if (receipt.get('status') != 'verified' or receipt.get('native_status') != 'SUCCEEDED'
            or receipt.get('retired') is not True
            or context.get('sha') != sha or context.get('owner') != owner
            or context.get('worker_image') != image or context.get('native_sha256') != native_sha
            or result.get('native_sha256') != native_sha or result.get('native_module') != 'qsimcirq.qsim_cuda'
            or result.get('fixture_sha256') != context.get('fixture_sha256')
            or result.get('case') != '26q' or result.get('arm') != 'cuda'
            or result.get('mathematics_verified') is not True
            or not all(re.fullmatch(r'[0-9a-f]{64}', value or '') for value in (
                receipt.get('catalog_sha256'), result.get('artifact_sha256'), result.get('reference_sha256'),
                result.get('fixture_sha256')))):
        raise ValueError('Complete held CUDA acceptance required')


CIRCUIT_CASES = {'clifft_stim', 'clifft_qasm2_probability', 'qsim_qasm2_sample',
               'qsim_qasm2_probability', 'qsim_qasm3_sample', 'qsim_qasm3_probability',
               'aer_qasm2_sample', 'aer_qasm3_sample'}


# Versioned inventory names are repeated here so the standalone stdlib gate does
# not import application dependencies. CI requires exact equality with requests.
PHYSICS_CASES = {
    'lindblad_evolve_se':('lindblad','evolve'), 'lindblad_evolve_me':('lindblad','evolve'),
    'lindblad_evolve_mc':('lindblad','evolve'), 'lindblad_mc_repeat':('lindblad','evolve'),
    'lindblad_propagator_se':('lindblad','propagator'), 'lindblad_propagator_me':('lindblad','propagator'),
    'lindblad_spectrum':('lindblad','spectrum'), 'lindblad_steadystate':('lindblad','steadystate'),
    'scqubits_spectrum':('scqubits','spectrum'), 'scqubits_matrix_elements':('scqubits','matrix_elements'),
    'scqubits_export_for_lindblad':('scqubits','export_for_lindblad'),
    'scqubits_export_lindblad':('lindblad','spectrum'), 'josim_sfq':('josim','transient')}
SMOKE_CASES = CIRCUIT_CASES | set(PHYSICS_CASES)
GPU_CASES = frozenset({'qsim_qasm3_26q_gpu_probability'})
GPU_28Q_CASES = frozenset({'qsim_qasm3_28q_gpu_probability', 'qsim_qasm3_28q_gpu_sample'})
GPU_30Q_CASES = frozenset({'qsim_qasm3_30q_gpu_probability'})
ALL_GPU_CASES = GPU_CASES | GPU_28Q_CASES | GPU_30Q_CASES
_GPU_CASE_META = {
    'qsim_qasm3_26q_gpu_probability': ('qsim', 'basis_probabilities', 'qsim-gpu-26q-v1', False),
    'qsim_qasm3_28q_gpu_probability': ('qsim', 'basis_probabilities', 'qsim-gpu-28q-v1', False),
    'qsim_qasm3_28q_gpu_sample': ('qsim', 'sample', 'qsim-gpu-28q-v1', False),
    'qsim_qasm3_30q_gpu_probability': ('qsim', 'basis_probabilities', 'qsim-gpu-30q-v1', True),
}

_GPU_TELEMETRY_KEYS = frozenset({
    'tier_id', 'native_module', 'native_sha256', 'accelerator_model', 'compute_capability',
    'vram_total_mib', 'vram_free_before_mib', 'vram_free_after_mib', 'rss_peak_kib',
    'compile_seconds', 'execution_seconds', 'elapsed_seconds',
})
_GPU_UUID_RE = re.compile(r'(?:^|[^A-Za-z0-9])(?:MIG-)?GPU-[0-9a-fA-F]{4,}(?:-[0-9a-fA-F]+)*', re.IGNORECASE)
_STD_UUID_RE = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
_PCI_BUS_RE = re.compile(
    r'(?:^|[^0-9a-fA-F])(?:[0-9a-fA-F]{4}[:._-])?[0-9a-fA-F]{2}[:._-][0-9a-fA-F]{2}\.[0-7](?:$|[^0-9a-fA-F])'
)


def _verify_gpu_telemetry_record(telemetry, expected_tier, expected_native_sha):
    if type(telemetry) is not dict or set(telemetry) != _GPU_TELEMETRY_KEYS:
        raise ValueError('Complete GPU acceptance telemetry required')
    encoded = json.dumps(telemetry, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(encoded) > 4096:
        raise ValueError('Oversized GPU acceptance telemetry')
    model = telemetry['accelerator_model']
    if (telemetry['tier_id'] != expected_tier
            or telemetry['native_module'] != 'qsimcirq.qsim_cuda'
            or telemetry['native_sha256'] != expected_native_sha
            or not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9 _./+-]{1,128}', model)
            or 'v100' in model.lower()
            or _GPU_UUID_RE.search(model) is not None
            or _STD_UUID_RE.search(model) is not None
            or _PCI_BUS_RE.search(model) is not None):
        raise ValueError('GPU acceptance telemetry identity mismatch')
    cc = telemetry['compute_capability']
    vram_total = telemetry['vram_total_mib']
    if (type(cc) not in (int, float) or not 8.0 <= cc < 100.0
            or type(vram_total) not in (int, float) or not 0.0 < vram_total < float('inf')
            or type(telemetry['rss_peak_kib']) is not int or telemetry['rss_peak_kib'] < 0):
        raise ValueError('GPU acceptance telemetry numeric bounds mismatch')
    for key in ('vram_free_before_mib', 'vram_free_after_mib'):
        value = telemetry[key]
        if type(value) not in (int, float) or not 0.0 <= value <= vram_total:
            raise ValueError('GPU acceptance VRAM telemetry mismatch')
    for key in ('compile_seconds', 'execution_seconds', 'elapsed_seconds'):
        value = telemetry[key]
        if type(value) not in (int, float) or not 0.0 <= value < float('inf'):
            raise ValueError('GPU acceptance timing telemetry mismatch')


def verify_acceptance(
    evidence,
    sha,
    *,
    require_physics=True,
    require_gpu=True,
    include_28q=True,
    include_30q=False,
    worker_image=None,
    cuda_worker_image=None,
    cuda_native_sha=None,
    smoke_owner=None,
    managed_scope=None,
):
    if (type(evidence) is not dict or evidence.get('sha') != sha
            or evidence.get('controller_progress') is not True
            or evidence.get('roles_healthy') != sorted(ROLES)
            or type(evidence.get('cases')) is not dict
            or any(value is not True for value in evidence['cases'].values())):
        raise ValueError('Complete exact-release live acceptance required')
    schema = evidence.get('schema', 1)
    if type(schema) is not int:
        raise ValueError('Invalid acceptance schema')
    if schema == 1:
        if require_physics or require_gpu or managed_scope is not None or set(evidence['cases']) != CIRCUIT_CASES:
            raise ValueError('Historical circuit evidence cannot qualify physics')
        return
    if schema in (2, 3) and require_gpu:
        raise ValueError('Schema 4 CPU and GPU acceptance required')
    if schema not in (2, 3, 4):
        raise ValueError('Unsupported acceptance schema')
    image = evidence.get('worker_image')
    if (not isinstance(image, str)
            or not re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', image)
            or (worker_image is not None and image != worker_image)):
        raise ValueError('Acceptance worker image mismatch')
    if schema in (2, 3):
        if (evidence.get('matrix') != 'cpu-physics-v1' or evidence.get('gpu_cells') != []
                or set(evidence['cases']) != SMOKE_CASES or type(evidence.get('jobs')) is not dict
                or set(evidence['jobs']) != SMOKE_CASES):
            raise ValueError('Complete versioned CPU physics acceptance required')
        cuda_image = None
        native_sha = None
        expected_gpu = frozenset()
    else:
        cuda_image = evidence.get('cuda_worker_image')
        native_sha = evidence.get('cuda_native_sha')
        if require_gpu:
            if include_30q and not include_28q:
                raise ValueError('28q acceptance required when 30q is enabled')
            eff_28q = bool(include_28q)
            eff_30q = bool(include_30q)
        else:
            # Historical schema-4 readback (e.g. publish_version) accepts any valid tier subset.
            cells = evidence.get('gpu_cells')
            if cells == sorted(GPU_CASES):
                eff_28q, eff_30q = False, False
            elif cells == sorted(GPU_CASES | GPU_28Q_CASES):
                eff_28q, eff_30q = True, False
            elif cells == sorted(GPU_CASES | GPU_28Q_CASES | GPU_30Q_CASES):
                eff_28q, eff_30q = True, True
            else:
                raise ValueError('Complete schema 4 CPU physics and GPU acceptance required')
        expected_gpu = set(GPU_CASES)
        if eff_28q:
            expected_gpu |= GPU_28Q_CASES
        if eff_30q:
            expected_gpu |= GPU_30Q_CASES
        expected_cases = SMOKE_CASES | expected_gpu
        if (evidence.get('matrix') != 'cpu-physics-gpu-v1'
                or evidence.get('gpu_cells') != sorted(expected_gpu)
                or evidence.get('public_redaction_verified') is not True
                or set(evidence['cases']) != expected_cases
                or type(evidence.get('jobs')) is not dict
                or set(evidence['jobs']) != expected_cases
                or not isinstance(cuda_image, str)
                or not re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', cuda_image)
                or (cuda_worker_image is not None and cuda_image != cuda_worker_image)
                or not isinstance(native_sha, str)
                or not re.fullmatch(r'[0-9a-f]{64}', native_sha)
                or (cuda_native_sha is not None and native_sha != cuda_native_sha)):
            raise ValueError('Complete schema 4 CPU physics and GPU acceptance required')
        cap_max = evidence.get('capabilities_max_qubits')
        receipt_30q_infra_kind = evidence.get('gpu_30q_infra_kind')
        if eff_28q and not eff_30q:
            if (evidence.get('disabled_30q_verified') is not True
                    or type(cap_max) is not int or cap_max != 28):
                raise ValueError('Increment 2 acceptance requires disabled 30q and max_qubits == 28')
        elif eff_30q:
            if (type(cap_max) is not int or cap_max != 30
                    or evidence.get('disabled_30q_verified') not in (False, None)):
                raise ValueError('30q acceptance requires max_qubits == 30')
            if receipt_30q_infra_kind is not None and receipt_30q_infra_kind not in ('k8s', 'cloud'):
                raise ValueError('Invalid 30q GPU infra kind')
        elif cap_max is not None and (type(cap_max) is not int or cap_max != 26):
            raise ValueError('Increment 1 acceptance capabilities_max_qubits mismatch')
    ids = set()
    native_ids = set()
    owners = set()
    managed_ids = set()
    managed_pods = set()
    managed_clusters = set()
    for name, record in evidence['jobs'].items():
        gpu_case = name in expected_gpu
        physics = name in PHYSICS_CASES
        if gpu_case:
            engine, operation, expected_profile_id, allow_cloud = _GPU_CASE_META[name]
            expected_image = cuda_image
        else:
            engine, operation = PHYSICS_CASES.get(
                name, (name.split('_')[0], 'basis_probabilities' if name.endswith('probability') else 'sample'))
            expected_image = image
            expected_profile_id = 'physics-cpu-v1' if physics else 'circuit'
            allow_cloud = False
        if type(record) is not dict:
            raise ValueError('Invalid acceptance member')
        identifier = record.get('id')
        cluster = record.get('cluster')
        native = record.get('native_job_id')
        if (not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{32}', identifier)
                or identifier in ids
                or not isinstance(record.get('owner'), str) or not record['owner']
                or record.get('source_sha') != sha or record.get('worker_image') != expected_image
                or record.get('engine') != engine or record.get('operation') != operation
                or record.get('native_status') != 'SUCCEEDED' or record.get('cleaned') is not True
                or record.get('mathematics_verified') is not True
                or record.get('profile_id') != expected_profile_id):
            raise ValueError('Acceptance identity/native/math mismatch')
        for key in ('request_sha256', 'result_sha256'):
            if not isinstance(record.get(key), str) or not re.fullmatch(r'[0-9a-f]{64}', record[key]):
                raise ValueError('Missing acceptance digest')
        context = record.get('context_sha256')
        has_context = physics or gpu_case
        if ((has_context and (not isinstance(context, str) or not re.fullmatch(r'[0-9a-f]{64}', context)))
                or (not has_context and context is not None)):
            raise ValueError('Acceptance profile context mismatch')
        allocation = record.get('allocation', {})
        expected_backend = 'cuda' if gpu_case else 'cpu'
        if (type(allocation) is not dict or allocation.get('worker_image') != expected_image
                or allocation.get('backend') != expected_backend):
            raise ValueError('Acceptance native allocation mismatch')
        if gpu_case:
            if record.get('execution_mode') != 'managed':
                raise ValueError('GPU acceptance requires Managed Jobs evidence')
            job_infra_kind = record.get('infra_kind')
            if allow_cloud:
                if job_infra_kind not in ('k8s', 'cloud'):
                    raise ValueError('30q GPU acceptance requires explicit infra_kind')
                if receipt_30q_infra_kind is not None and job_infra_kind != receipt_30q_infra_kind:
                    raise ValueError('30q GPU infra_kind mismatch')
                effective_allow_cloud = job_infra_kind == 'cloud'
                if effective_allow_cloud and allocation.get('allocation_kind') != 'cloud_managed':
                    raise ValueError('Cloud-backed 30q GPU acceptance requires cloud_managed allocation')
            else:
                if job_infra_kind is not None and job_infra_kind != 'k8s':
                    raise ValueError('Non-30q GPU acceptance requires k8s infra_kind')
                effective_allow_cloud = False
            managed = verify_managed_receipt(
                record, cuda_image, identifier, record['owner'],
                gpus=1, memory=16, storage=30, allow_cloud=effective_allow_cloud,
            )
            if managed_scope is not None and managed[0] != managed_scope:
                raise ValueError('Managed acceptance authority mismatch')
            if managed in managed_ids:
                raise ValueError('Managed acceptance member is duplicated or unversioned')
            if allocation.get('allocation_kind') == 'cloud_managed':
                if allocation['cluster'] in managed_clusters:
                    raise ValueError('Managed acceptance member is duplicated or unversioned')
                managed_clusters.add(allocation['cluster'])
            else:
                if allocation['pod_uid'] in managed_pods:
                    raise ValueError('Managed acceptance member is duplicated or unversioned')
                managed_pods.add(allocation['pod_uid'])
            _verify_gpu_telemetry_record(record.get('gpu_telemetry'), expected_profile_id, native_sha)
            managed_ids.add(managed)
        elif record.get('execution_mode') == 'managed':
            if record.get('gpu_telemetry') is not None:
                raise ValueError('Unexpected GPU telemetry on CPU acceptance member')
            managed = verify_managed_receipt(record, image, identifier, record['owner'], gpus=0)
            if managed_scope is not None and managed[0] != managed_scope:
                raise ValueError('Managed acceptance authority mismatch')
            if schema not in (3, 4) or managed in managed_ids or allocation['pod_uid'] in managed_pods:
                raise ValueError('Managed acceptance member is duplicated or unversioned')
            managed_ids.add(managed)
            managed_pods.add(allocation['pod_uid'])
        else:
            if record.get('gpu_telemetry') is not None:
                raise ValueError('Unexpected GPU telemetry on CPU acceptance member')
            if managed_scope is not None:
                raise ValueError('Managed Jobs evidence required for every release case')
            if (record.get('execution_mode') not in (None, 'legacy')
                    or not isinstance(cluster, str) or not re.fullmatch(r'qs-[0-9a-f]{20}', cluster)
                    or type(native) is not int or native < 1 or (cluster, native) in native_ids):
                raise ValueError('Legacy acceptance native identity mismatch')
            if (any(type(allocation.get(key)) not in (int, float) or not low <= allocation[key] < float('inf')
                    for key, low in (('cpus', 2), ('memory_gib', 4)))
                    or (allocation.get('gpus') is not None
                        and (type(allocation['gpus']) not in (int, float) or allocation['gpus'] != 0))):
                raise ValueError('Legacy acceptance native allocation mismatch')
            native_ids.add((cluster, native))
        ids.add(identifier)
        owners.add(record['owner'])
    if schema in (3, 4) and not managed_ids:
        raise ValueError('Managed acceptance requires a managed member')
    if len(owners) != 1 or (smoke_owner is not None and owners != {smoke_owner}):
        raise ValueError('Acceptance owner mismatch')


def publish_version(config, sha, version):
    if not re.fullmatch(r'v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)', version):
        raise ValueError('Expected immutable vMAJOR.MINOR.PATCH')
    if not re.fullmatch('[a-f0-9]{40}', sha):
        raise ValueError('Expected full release SHA')
    record = json.loads((Path(config['state_dir']) / (sha + '.json')).read_text())
    if record['sha'] != sha or record['status'] != 'verified':
        raise ValueError('Verified captured deployment required')
    verify_acceptance(record['acceptance'], sha, require_physics=False, require_gpu=False)
    # gh reads credentials from the local environment; notes contain no inventory.
    tag = 'refs/tags/' + version
    existing = json.loads(run(['gh', 'api', 'repos/' + REPOSITORY + '/git/matching-refs/tags/' + version]))
    exact = [r for r in existing if r['ref'] == tag]
    if exact:
        if exact[0]['object']['type'] != 'commit' or exact[0]['object']['sha'] != sha:
            raise ValueError('Version already points elsewhere')
    else:
        run(['gh', 'api', '--method', 'POST', 'repos/' + REPOSITORY + '/git/refs',
             '-f', 'ref=' + tag, '-f', 'sha=' + sha])
    acc_schema = record['acceptance'].get('schema', 1)
    if acc_schema == 4:
        matrix_note = '\nCircuit, CPU physics, and GPU routing matrices passed live acceptance.\n'
    elif acc_schema in (2, 3):
        matrix_note = '\nCircuit and CPU physics matrices passed live acceptance.\n'
    else:
        matrix_note = '\nHistorical circuit-only acceptance; physics was not qualified.\n'
    notes = ('Verified deployment of ' + sha + '.\n\nCI: https://github.com/' + REPOSITORY +
             '/actions/runs/' + record['ci_run'] + matrix_note)
    # Creating a release is explicit. Existing releases are never edited or retagged.
    tags = run(['gh', 'api', '--paginate', 'repos/' + REPOSITORY + '/releases', '--jq', '.[].tag_name']).splitlines()
    if version in tags:
        return
    run(['gh', 'api', '--method', 'POST', 'repos/' + REPOSITORY + '/releases',
         '-f', 'tag_name=' + version, '-f', 'name=' + version, '-f', 'body=' + notes])


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['gate', 'deploy', 'record', 'gpu-plan'])
    parser.add_argument('--sha')
    parser.add_argument('--version')
    parser.add_argument('--run-id')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--artifacts', type=Path, default=Path('release'))
    parser.add_argument('--include-30q', action='store_true')
    args = parser.parse_args()
    try:
        if args.action == 'gate':
            sha = gate(json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()))
            with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
                out.write('sha=' + sha + '\n')
        elif args.action == 'gpu-plan':
            print('true' if cuda_requested(args.sha, os.environ.get('WQS_HELD_GPU_CANARY')) else 'false')
        else:
            config = json.loads(args.config.read_text())
            if args.action == 'record':
                publish_version(config, args.sha, args.version)
                return
            cuda_preflight = (os.environ.get('WQS_GPU_PREFLIGHT', '')
                              if cuda_requested(args.sha, os.environ.get('WQS_HELD_GPU_CANARY')) else None)
            receipt = Deployer(config).deploy(
                args.artifacts, args.sha, args.run_id, cuda_preflight=cuda_preflight,
                managed_dispatch=os.environ.get('WQS_MANAGED_DISPATCH') == 'true',
                include_30q=args.include_30q,
            )
            # Public receipt intentionally excludes private image names and inventory.
            public = {k: receipt[k] for k in ('schema', 'sha', 'ci_run', 'status')}
            if receipt.get('dispatch_mode') == 'managed':
                public['dispatch_mode'] = 'managed'
                public['managed_cases_verified'] = len(receipt['acceptance']['jobs'])
                if 'dispatch_backout' in receipt:
                    public['dispatch_backout_verified'] = True
            if receipt['acceptance'].get('schema') == 4:
                public['gpu_cases_verified'] = len(receipt['acceptance'].get('gpu_cells', []))
                if 'capabilities_max_qubits' in receipt['acceptance']:
                    public['capabilities_max_qubits'] = receipt['acceptance']['capabilities_max_qubits']
                if receipt['acceptance'].get('disabled_30q_verified') is True:
                    public['disabled_30q_verified'] = True
            if 'cuda_canary' in receipt:
                public['held_cuda_verified'] = True
            Path('release-receipt.json').write_text(json.dumps(public) + '\n')
    except BackupToolsError:
        raise SystemExit('Release blocked [backup_tools]: verify the runner binaries and approved backup pins') from None
    except BootstrapRequiredError:
        raise SystemExit('Release blocked [bootstrap_required]: bootstrap verification required; '
                         'complete and record bootstrap acceptance before promotion') from None
    except Exception as error:
        # Subprocess output, URLs and config can contain credentials.
        raise SystemExit('Release failed: ' + type(error).__name__ + '; inspect private state') from None


if __name__ == '__main__':
    main()
