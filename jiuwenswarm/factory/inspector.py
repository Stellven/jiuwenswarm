"""Bounded local engine inspection; no build, pull, or evaluation scheduling."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import uuid

from .store import FactoryError, ScopeDenied

from .config import PROBE, DOCKER_PREFIX, INSPECT_TIMEOUT
FLAG = re.compile(r'(?<![\w-])(--?[A-Za-z][A-Za-z0-9_-]*)(?![\w-])')
from .effective_config import ENV_KEYS, parse_effective


def _source_path(root, subpath):
    root = Path(root).resolve()
    if not isinstance(subpath, str) or Path(subpath).is_absolute():
        raise ValueError('subpath must be relative')
    relative = Path(subpath)
    parts = relative.parts
    # A repeated basename is redundant only if it names no entry, including a dangling symlink.
    # Keep parent components on the original path so normalization cannot change their meaning.
    if parts[:1] == (root.name,) and '..' not in parts and not os.path.lexists(root / root.name):
        relative = Path(*parts[1:])
    source = (root / relative).resolve()
    if not source.is_relative_to(root) or not source.is_dir():
        raise ValueError('source must remain in workspace')
    return source


def _checkout_identity(path):
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError('Source checkout must be a canonical directory')
    stat = path.stat()
    return dict(path=str(path), device=stat.st_dev, inode=stat.st_ino)


def _owned_checkout(home, task):
    root = (home / 'agent-workspace').resolve()
    path = root / task['source']['subpath']
    if not path.is_relative_to(root) or '..' in path.parts:
        raise ValueError('Source checkout must remain in workspace')
    return path


def _retained_checkout(call, handle, root, checkout, commit):
    """Older root-only grants can prove the repository from the original workspace snapshot."""
    from jiuwenswarm.ccv2.ccv2 import IGNORED

    if root != checkout:
        return False
    snapshot = call['workspace_before'][handle]
    if 'path' in snapshot or snapshot['git'].get('head') != commit:
        return False
    subpath = Path(call['inputs'].get('subpath', '.'))
    # The earlier actor could repeat the checkout basename. The sealed grant and Git snapshot both name the root.
    return subpath == Path('.') or (
        subpath == Path(root.name) and root.name not in IGNORED
        and not any(Path(row['path']).parts[:1] == (root.name,) for row in snapshot['files']))


def _assigned_source_checkout(host, task, node):
    from .parallel import assigned_worktree, settings

    cap, _, worktrees = settings(task)
    if cap <= 1 or not worktrees:
        return None
    checkout = assigned_worktree(host, task['task_id'], node, task['source']['pre_integration_commit'])
    if checkout is None:
        raise ValueError('No registered source worktree for the current node attempt')
    return checkout


def explicit_source_checkout(host, task, node, commit):
    """Reserve the worktree selected by the host for an explicit source candidate."""
    checkout = _assigned_source_checkout(host, task, node)
    if checkout is not None:
        return dict(_checkout_identity(checkout), commit=commit, worktree=True)


def observed_source(host, task, node, binding, records, calls=None):
    """Resolve cited native observations to the checkout selected for this dispatch."""
    from jiuwenswarm.ccv2.ccv2 import Host

    home, node_id = host.home, node['node_id']
    missing = 'cite a successful inspector.inspect observation for the owned checkout from the current dispatch'
    if (not binding or binding['task_id'] != task['task_id'] or binding['node_id'] != node_id
            or binding['reopen'] != node.get('checks_after')):
        raise ValueError(missing)
    try:
        owned = _owned_checkout(home, task)
        checkout = _assigned_source_checkout(host, task, node) or owned
        identity = _checkout_identity(checkout)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
        raise ValueError(missing) from exc
    calls = {} if calls is None else calls
    commits = set()
    for record in records:
        scope = record.get('host_run') or {}
        if (record.get('kind') != 'inspector.inspect' or record.get('error')
                or record.get('task_id') != task['task_id'] or scope.get('node_id') != node_id
                or scope.get('dispatch_digest') != binding['digest'] or scope.get('cc_attempt') != 1):
            continue
        try:
            call_id = scope['call_id']
            if call_id not in calls:
                calls[call_id] = None
                calls[call_id] = Host.archived_call(home / 'ccstore', call_id, include_resources=True)
            call = calls[call_id]
            if call is None:
                continue
            if (call['producer'] != 'factory.engine_inspector' or call['capability'] != 'inspect'
                    or call['release'] != binding['releases']['factory.engine_inspector']['release']):
                continue
            inputs, outputs = call['inputs'], call['outputs']
            evidence = outputs['evidence']
            handle = inputs['source']
            resource = call['resources'][handle]
            if (evidence['observation_id'] != record['obs_id']
                    or evidence['artifact_id'] not in record['source_artifacts']
                    or record['values']['node_id'] != node_id
                    or outputs['source'] != record['values']['source']
                    or resource['kind'] != 'workspace'):
                continue
            commit = outputs['source']['commit']
            if 'source_checkout' in scope:
                workspace = Path(call['workspace_before'][handle]['path'])
                if scope['source_checkout'] != identity or not checkout.is_relative_to(workspace):
                    continue
            elif not _retained_checkout(call, handle, Path(resource['path']), checkout, commit):
                continue
            if isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', commit):
                commits.add(commit)
        except (KeyError, OSError, sqlite3.Error, TypeError, ValueError):
            continue  # This citation cannot establish the observed commit.
    if not commits:
        raise ValueError(missing)
    if len(commits) != 1:
        raise ValueError('cited inspector.inspect observations disagree on the checkout commit')
    return dict(identity, commit=commits.pop(), worktree=checkout != owned)


def require_observed_checkout(host, task, node, observed, expected_commit):
    """Recheck the reserved directory and, for a parallel node, its own Git state."""
    assigned = _assigned_source_checkout(host, task, node)
    if observed is None:
        if assigned is not None:
            raise ValueError('The source check predates assigned worktree custody; submit a new check')
        return
    checkout = Path(observed['path'])
    identity = _checkout_identity(checkout)
    if any(observed[key] != value for key, value in identity.items()):
        raise ValueError('The inspected checkout was replaced')
    if not observed['worktree']:
        if assigned is not None or checkout != _owned_checkout(host.home, task):
            raise ValueError('The task no longer owns the inspected checkout')
        return
    if checkout != assigned:
        raise ValueError('The source worktree is no longer assigned to this node attempt')
    source = Inspector(host.home)._git_source(checkout)
    if source['dirty'] or source['commit'] != observed['commit'] or source['commit'] != expected_commit:
        raise ValueError('The source worktree must still be clean at the cited and pinned commit')


class InspectionError(FactoryError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Inspector:
    def __init__(self, home):
        self.home = Path(home)
        self.deadline = time.monotonic() + INSPECT_TIMEOUT
        self.stderr = ''

    def run(self, argv, *, timeout=3, cwd=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise InspectionError('TIMEOUT', 'Inspector deadline exceeded')
        try:
            result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                                    errors='replace', timeout=min(timeout, remaining),
                                    env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'))
        except subprocess.TimeoutExpired as exc:
            tail = exc.stderr or b''
            self.stderr += tail.decode(errors='replace') if isinstance(tail, bytes) else tail
            raise InspectionError('TIMEOUT', 'Inspector subprocess timed out') from exc
        self.stderr += result.stderr[-65536:]
        self.stderr = self.stderr[-65536:]
        return result

    def docker(self, args, timeout=3):
        command = shlex.split(os.environ.get('FACTORY_DOCKER', 'docker')) + args
        # The fake seam replaces Docker entirely, including the group wrapper.
        prefix = shlex.split(os.environ.get('DOCKER_CMD_PREFIX', DOCKER_PREFIX))
        if prefix and not os.environ.get('FACTORY_DOCKER'):
            command = prefix + [shlex.join(command)]
        return self.run(command, timeout=timeout)

    def image(self, image):
        # Accept a plain reference string ("repo:tag" or "sha256:<64hex>") or {"tag"|"id"|"ref": str}.
        if isinstance(image, str):
            value = image
        elif isinstance(image, dict) and len(image) == 1 and set(image) <= {'tag', 'id', 'ref'}:
            value = next(iter(image.values()))
        else:
            raise ValueError('image must be a reference string ("repo:tag" or "sha256:<hex>") '
                             'or an object with exactly one of "tag", "id", "ref"; got %s'
                             % (type(image).__name__ if not isinstance(image, dict) else sorted(image)))
        if not isinstance(value, str) or not value or value.startswith('-'):
            raise ValueError('Invalid image reference')
        result = self.docker(['image', 'inspect', value], timeout=2)
        if result.returncode:
            raise InspectionError('IMAGE_NOT_FOUND', 'Cannot inspect local image')
        rows = json.loads(result.stdout)
        row = rows[0]
        image_id = row['Id']
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', image_id):
            raise ValueError('Docker did not return an immutable image Id')
        return {'id': image_id, 'labels': row.get('Config', {}).get('Labels') or {},
                'arch': row.get('Architecture')}

    def container(self, image_id, tool, args, *, extra=(), timeout=40):
        name = 'factory-inspector-' + uuid.uuid4().hex
        try:
            return self.docker(['run', '--rm', '--pull', 'never', '--name', name, '--label', 'factory=1',
                                '--runtime', 'nvidia', *extra, '--entrypoint', '/app/' + tool,
                                image_id, *args], timeout=timeout)
        finally:
            # Target only the owned container. Cleanup gets its own bounded second
            # even when the probe exhausted its execution deadline.
            self.deadline = max(self.deadline, time.monotonic() + 1)
            cleanup = self.docker(['rm', '-f', name], timeout=1)
            if cleanup.returncode and 'No such container' not in cleanup.stderr:
                raise InspectionError('CLEANUP_FAILED', 'Owned inspector container removal failed')

    def inspect(self, inputs, packet):
        return self._inspect_checkout(inputs, self._checkout(inputs, packet))

    def _checkout(self, inputs, packet):
        if set(inputs) - {'source', 'subpath', 'image'}:
            raise ValueError('Unknown inspect input')
        handle = inputs['source']
        resource = packet.get('resources', {}).get(handle) if isinstance(handle, str) else None
        if not resource or resource.get('kind') != 'workspace':
            raise ValueError('source must be a workspace handle')
        return _source_path(resource['path'], inputs.get('subpath', '.'))

    def _git_source(self, source):
        def git(*args):
            result = self.run(['git', '-C', str(source), *args])
            if result.returncode:
                raise InspectionError('SOURCE_INVALID', 'Git source inspection failed')
            return result.stdout.strip()
        # Prevent Git from discovering a repository outside the granted handle.
        top = Path(git('rev-parse', '--show-toplevel')).resolve()
        if top != source:
            raise ValueError('subpath must name the repository root')
        return {'commit': git('rev-parse', 'HEAD'),
                'dirty': bool(git('status', '--porcelain', '--untracked-files=normal')),
                'branch': git('branch', '--show-current'), 'applied_patches': []}

    def _inspect_checkout(self, inputs, source):
        l4t = Path('/etc/nv_tegra_release')
        try:
            docker_available = self.docker(['version', '--format', '{{json .Server}}']).returncode == 0
        except OSError:
            docker_available = False
        output = {'source': self._git_source(source),
                  'host': {'arch': platform.machine(), 'l4t': l4t.read_text().strip() if l4t.exists() else None,
                           'nvcc_on_path': shutil.which('nvcc') is not None,
                           'docker': docker_available}}
        if 'image' in inputs:
            output['image'] = self.image(inputs['image'])
        return output

    def preflight(self, inputs):
        if set(inputs) != {'image', 'tool', 'argv'}:
            raise ValueError('preflight requires image, tool, argv')
        tool, argv = inputs['tool'], inputs['argv']
        if not isinstance(tool, str) or not re.fullmatch(r'llama-[a-z0-9-]+', tool):
            raise ValueError('Invalid tool basename')
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            raise ValueError('argv must be strings')
        image = self.image(inputs['image'])
        cache = self.home / 'preflight'
        key = hashlib.sha256((image['id'] + '\0' + tool).encode()).hexdigest()
        path = cache / (key + '.txt')
        if path.is_file():
            help_text = path.read_text()
        else:
            result = self.container(image['id'], tool, ['--help'])
            help_text = result.stdout + '\n' + result.stderr
            if result.returncode or not help_text.strip():
                raise InspectionError('HELP_FAILED', 'Image tool help failed')
            cache.mkdir(parents=True, exist_ok=True)
            temporary = cache / (key + '.' + uuid.uuid4().hex + '.tmp')
            temporary.write_text(help_text)
            temporary.replace(path)
        supported = set(FLAG.findall(help_text))
        unsupported = []
        for arg in argv:
            if arg == '--':
                break
            flag = arg.split('=', 1)[0]
            if re.match(r'^--?[A-Za-z]', flag) and flag not in supported and flag not in unsupported:
                unsupported.append(flag)
        return {'ok': not unsupported, 'unsupported_flags': unsupported,
                'help_sha256': hashlib.sha256(help_text.encode()).hexdigest(), 'image': image}, help_text

    def verify(self, inputs):
        if set(inputs) != {'image', 'env'}:
            raise ValueError('verify requires image and env')
        env = inputs['env']
        if not isinstance(env, dict) or not all(isinstance(k, str) and k.startswith('LLAMA_')
                                               and isinstance(v, str) and '\0' not in v for k, v in env.items()):
            raise ValueError('env must contain string LLAMA_* settings')
        # Only patch-08 LLAMA_EXPERT_* keys have an effective-config line to compare against;
        # other component switches are reported through the engine's own log lines.
        expert = {k: v for k, v in env.items() if k.startswith('LLAMA_EXPERT_')}
        image = self.image(inputs['image'])
        extra = ['--mount', f'type=bind,src={PROBE.parent},dst=/probe,readonly']
        for key, value in sorted(env.items()):
            extra += ['--env', f'{key}={value}']
        result = self.container(image['id'], 'llama-completion',
                                ['-m', '/probe/' + PROBE.name, '-p', 'x', '-n', '1', '-ngl', '0',
                                 '-c', '256', '--temp', '0', '-no-cnv'], extra=extra, timeout=45)
        output = {'requested': env, 'effective': {}, 'mismatches': {}, 'image': image,
                  'exit_status': result.returncode, 'aborted': result.returncode < 0 or
                  result.returncode > 128 or bool(getattr(result, 'signal', None))}
        invalid = re.search(r'^expert_config: invalid .*$', result.stderr, re.MULTILINE)
        if invalid:
            output['invalid_line'] = invalid.group(0)
            return output, ('CONFIG_REJECTED', invalid.group(0))
        output['engine_lines'] = re.findall(r'^(?:llama_mmap|expert_\w+):.*$', result.stderr, re.MULTILINE)[:20]
        if env and not expert:
            return output, ('PROBE_FAILED', 'Config probe exited unsuccessfully') if result.returncode else None
        lines, effective = parse_effective(result.stderr)
        # Patch 08 prints once per llama_context; llama-completion creates more than one
        # (observed live on om11: two identical lines). All must agree.
        if not lines:
            return output, ('CONFIG_MISSING', 'No expert_config effective line in stderr')
        if len(set(lines)) != 1:
            return output, ('CONFIG_MISMATCH', 'Effective config lines disagree across contexts')
        output['effective'] = effective
        if set(effective) != set(ENV_KEYS.values()):
            return output, ('CONFIG_MISSING', 'Effective config line is incomplete or unrecognized')
        for key, value in expert.items():
            actual = effective.get(ENV_KEYS.get(key))
            # Engine integers accept leading zeros and print decimal values.
            expected = str(int(value)) if key in ENV_KEYS and ENV_KEYS[key] not in {'random', 'order', 'diag_csv'} and value.isascii() and value.isdigit() else value
            if actual != expected:
                output['mismatches'][key] = {'requested': value, 'effective': actual}
        if output['mismatches']:
            return output, ('CONFIG_MISMATCH', 'Effective config differs from request')
        if result.returncode:
            return output, ('PROBE_FAILED', 'Config probe exited unsuccessfully')
        return output, None


def _actor_dispatch(store, task_id, packet):
    """Resolve the native caller's MCP dispatch before the probe runs."""
    digest = os.environ.get('FACTORY_ACTOR_DISPATCH_DIGEST')
    if not digest:
        return {}
    from .final_binding import frozen_binding, require_binding_current
    from .parallel import bound_node

    node_id = bound_node()
    binding = frozen_binding(store, task_id, node_id) if node_id else None
    if not binding or binding['digest'] != digest:
        raise ScopeDenied('Inspector actor dispatch is no longer current')
    require_binding_current(store, task_id, node_id, binding)
    return dict(node_id=node_id, dispatch_digest=digest, call_id=packet['call'], cc_attempt=packet['attempt'])


def dispatch(store, task_id, capability, packet):
    """Return a native result envelope, retaining evidence on errors too."""
    host = getattr(store, '_store', store)
    if host is not store:
        store._check(task_id, write=True)
    scope = _actor_dispatch(store, task_id, packet)
    inspector = Inspector(host.home)
    output, error = {}, None
    try:
        inputs = packet.get('inputs', {})
        if capability == 'inspector.inspect_strata':
            if inputs:
                raise ValueError('inspect_strata uses only the operator task contract')
            from .contract import load
            from .engine_adapters import inspect_assets, validate_contract
            contract = validate_contract(load(store.get_task(task_id)['contract_id']))
            output = {'analysis': dict(adapter='strata-v1', contract_id=contract['contract_id'],
                assets=inspect_assets(contract), workload=contract['workload'],
                limits=contract['limits'], status='applicable',
                limitations='Configured settings; effective engagement requires a retained lab run.')}
        elif capability == 'inspector.inspect':
            source = inspector._checkout(inputs, packet)
            if scope:
                scope['source_checkout'] = _checkout_identity(source)
            output = inspector._inspect_checkout(inputs, source)
        elif capability == 'inspector.preflight':
            output, help_text = inspector.preflight(inputs)
            inspector.stderr += '\n' + help_text
            if not output['ok']:
                error = ('UNSUPPORTED_FLAG', 'Unsupported flags: ' + ', '.join(output['unsupported_flags']))
        elif capability == 'inspector.verify_effective_config':
            output, error = inspector.verify(inputs)
        else:
            raise ValueError('Unknown inspector capability')
    except InspectionError as exc:
        error = (exc.code, str(exc))
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        # Say why: an agent can only repair a call it can diagnose.
        error = ('INVALID_INPUT', (f'{type(exc).__name__}: {exc}')[:300])
    except OSError:
        error = ('PROCESS_FAILED', 'Inspector executable or local file unavailable')
    artifact = store.put_artifact(task_id, None,
        (json.dumps(output, sort_keys=True) + '\n--- stderr tail ---\n' + inspector.stderr[-65536:]).encode(),
        'text/plain', packet.get('call'))
    record = {
        'kind': capability, 'source_artifacts': [artifact['artifact_id']], 'values': output,
        'error': {'code': error[0], 'message': error[1]} if error else {},
        'limitations': 'Local inspection/config probe only; no activation or correctness claim.'}
    if scope:
        # Only the native path can write host attribution.
        record.update(values=dict(output, node_id=scope['node_id']), host_run=scope)
        observation = host.append_observation(task_id, record)
    else:
        observation = store.append_observation(task_id, record)
    output['evidence'] = {'observation_id': observation['obs_id'], 'artifact_id': artifact['artifact_id']}
    result = {'outcome': 'error' if error else 'ok', 'outputs': output}
    if error:
        result['error'] = {'code': error[0], 'message': error[1]}
    return result
