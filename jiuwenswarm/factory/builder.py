"""Validated Builder submissions; compilation runs entirely under jobq."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from .jobs import Jobs, KeyConflict, fingerprint
from .store import ArtifactConflict, NotFound, PersistenceFailed, ScopeDenied, encoded

from .config import ENGINE, RECIPE, JOBQ_BIN, BUILD_TIMEOUT
# Explicit environment inputs affecting compilation. Credentials never enter receipts.
ENV_KEYS = {'PATH', 'LD_LIBRARY_PATH', 'BUILD_JOBS', 'CC', 'CXX', 'CUDAHOSTCXX',
            'CUDACXX', 'CUDA_HOME', 'CUDA_PATH', 'CFLAGS', 'CXXFLAGS', 'LDFLAGS',
            'CCACHE_DIR', 'CCACHE_BASEDIR', 'CCACHE_COMPILERCHECK', 'CCACHE_NOHASHDIR',
            'FACTORY_BUILD_ENGINE', 'BASE_RUNTIME', 'FACTORY_NATIVE_BUILDER_IMAGE'}


def work_fingerprint(request):
    """Task- and node-agnostic fingerprint of build work (excludes node_id, task_id, idem_key, local paths)."""
    payload = {
        k: v for k, v in request.items()
        if k not in {'node_id', 'task_id', 'idem_key', 'deadline_s', 'patch', 'native_cmake_cache'}
    }
    source = payload.get('source')
    if isinstance(source, dict):
        payload['source'] = {k: v for k, v in source.items() if k != 'path'}
    dep = payload.get('dependency')
    if isinstance(dep, dict):
        payload['dependency'] = {k: v for k, v in dep.items() if k != 'path'}
    return hashlib.sha256(encoded(payload).encode()).hexdigest()


def _build_cache_key(request):
    source = request.get('source')
    if not isinstance(source, dict) or not source.get('tree') or not request.get('recipe_sha256'):
        return None
    if request.get('target') == 'spark-gb10':
        # Image provenance binds exact revisions and worker inputs, including pins
        # omitted by the legacy tree-based receipt index.
        return work_fingerprint(request)
    from . import build_cache
    deps = []
    dep = request.get('dependency')
    if isinstance(dep, dict) and dep.get('tree'):
        deps.append(('dependency', dep['tree']))
    flags = [f'{k}={v}' for k, v in sorted((request.get('env') or {}).items())]
    if request.get('patch_sha256'):
        flags.append(f'patch={request["patch_sha256"]}')
    if request.get('build_target'):
        flags.append(f'build_target={request["build_target"]}')
    if request.get('delivery'):
        flags.append(f'delivery={request["delivery"]}')
    if request.get('verify_image'):
        flags.append('verify_image=true')
    if request.get('tag'):
        flags.append(f'tag={request["tag"]}')
    return build_cache.key_for(
        source_tree=source['tree'],
        recipe_sha256=request['recipe_sha256'],
        flags=flags,
        toolchain=request.get('engine_sha256'),
        target_platform=request.get('target'),
        deps=deps,
        packaging=request.get('worker_sha256'),
    )


_RECEIPT_ARTIFACTS = (('request', 'request'), ('prep', 'prep'), ('build_record', 'build-record'),
                      ('image_check', 'image-check'), ('source_delta', 'source.diff'))
_COMPILE_LOGS = ('engine-head.log', 'engine-clean.log', 'engine-dependency-head.log',
                 'engine-dependency-clean.log')


def _retain_shared_receipt(store, source, attempt, *, receipt_name='receipt'):
    source_id = source['attempt_id']
    source_task = source['task_id']
    task_id, attempt_id = attempt['task_id'], attempt['attempt_id']
    source_receipt = source_id + ':receipt'
    if source_receipt not in source['result_refs']:
        return []
    source_bytes = store.artifact_bytes(source_task, source_receipt)
    receipt = json.loads(source_bytes)
    refs = []

    def retain(name, data, media='application/json', *, expected=None):
        artifact_id = f'{attempt_id}:{name}'
        artifact = store.put_artifact(task_id, artifact_id, data, media, attempt_id, expected=expected)
        refs.append(artifact_id)
        return dict(artifact_id=artifact_id, sha256=artifact['sha256'])

    def transfer(name, ref):
        artifact_id = f'{source_id}:{name}'
        if ref['artifact_id'] != artifact_id:
            raise ValueError(f'Shared build receipt does not cite its producer {name}')
        artifact = store.read_artifact(source_task, artifact_id)
        if artifact['producer_attempt'] != source_id or artifact['sha256'] != ref['sha256']:
            raise ValueError(f'Shared build {name} ownership or digest differs from its receipt')
        return retain(name, store.home / artifact['location'], artifact['media_type'],
                      expected=(ref['sha256'], artifact['size']))

    if source['request'].get('target') == 'spark-gb10' and receipt.get('build_record'):
        from .build_provenance import _archive, _result_artifact

        record_ref = _result_artifact(store, source_task, source, 'build-record', receipt['build_record'])
        record = json.loads(store.artifact_bytes(source_task, record_ref['artifact_id']))
        compilation_evidence = {}
        for name in _COMPILE_LOGS:
            if f'{source_id}:{name}' in source['result_refs']:
                ref = _result_artifact(store, source_task, source, name)
                compilation_evidence[name] = transfer(name, ref)
        if bundle := _archive(store, source_task, source, record_ref, record, source['request']['source']):
            name = 'frozen-source-bundle'
            compilation_evidence[name] = transfer(name, bundle)
        if compilation_evidence:
            receipt['compilation_evidence'] = compilation_evidence
    for field, name in _RECEIPT_ARTIFACTS:
        if field == 'request' or not (ref := receipt.get(field)):
            continue
        if ref['artifact_id'] not in source['result_refs']:
            raise ValueError(f'Shared build receipt does not cite its producer {name}')
        receipt[field] = ref | transfer(name, ref)
    receipt.setdefault('source_request_fingerprint', source['fingerprint'])
    receipt.setdefault('source_receipt_sha256', hashlib.sha256(source_bytes).hexdigest())
    receipt.update(reused=True, request_fingerprint=attempt['fingerprint'])
    receipt['request'] = retain('request', encoded(dict(
        fingerprint=attempt['fingerprint'], request=attempt['request'])).encode())
    retain(receipt_name, encoded(receipt).encode())
    return refs


def _legacy_shared_provenance(store, attempt, legacy):
    """Publish current evidence alongside the immutable, pre-fix alias receipt."""
    host = getattr(store, '_store', store)
    task_id, aid = attempt['task_id'], attempt['attempt_id']
    repaired_id = f'{aid}:reuse-receipt'
    try:
        try:
            repaired = json.loads(host.artifact_bytes(task_id, repaired_id))
        except NotFound:
            producer = attempt
            seen = {aid}
            while source_id := producer['resources'].get('shared_source_attempt_id'):
                if source_id in seen:
                    raise ValueError('Shared build source links contain a cycle')
                seen.add(source_id)
                producer = host._get('attempts', producer['resources']['shared_source_task_id'], source_id)
            if (producer['kind'] != 'build' or producer['state'] != 'succeeded'
                    or work_fingerprint(producer['request']) != work_fingerprint(attempt['request'])):
                raise ValueError('Original compilation does not match the successful shared request')
            producer_ref = producer['attempt_id'] + ':receipt'
            original = host.read_artifact(producer['task_id'], producer_ref)
            if (producer_ref not in producer['result_refs'] or original['producer_attempt'] != producer['attempt_id']
                    or original['sha256'] != legacy['sha256']):
                raise ValueError('Historical receipt differs from the original compilation receipt')
            refs = _retain_shared_receipt(host, producer, attempt, receipt_name='reuse-receipt')
            return json.loads(host.artifact_bytes(task_id, repaired_id)), sorted(refs)
        if repaired.get('source_receipt_sha256') != legacy['sha256']:
            raise ValueError('Repaired receipt differs from the historical receipt identity')
        refs = [repaired[key]['artifact_id'] for key, _ in _RECEIPT_ARTIFACTS if repaired.get(key)]
        refs.extend(ref['artifact_id'] for ref in repaired.get('compilation_evidence', {}).values())
        return repaired, sorted([*refs, repaired_id])
    except (ArtifactConflict, NotFound, PersistenceFailed, ValueError, KeyError, TypeError) as exc:
        report = encoded(dict(code='LEGACY_BUILD_PROVENANCE_UNAVAILABLE', reason=str(exc),
                              legacy_receipt=legacy)).encode()
        diagnostic = f'{aid}:reuse-provenance-unavailable:{hashlib.sha256(report).hexdigest()}'
        host.put_artifact(task_id, diagnostic, report, 'application/json', aid)
        return None, [diagnostic]


def latest_native_submission(store, task_id, node_id, generation):
    """Resolve the latest accepted native submission, including a new key reusing old work."""
    row = store._db.execute(
        """SELECT a.* FROM attempts AS a
           LEFT JOIN (
               SELECT r.task_id, r.attempt_id, o.after_attempt, o.rowid AS reuse_order
               FROM builder_reuse_keys AS r JOIN builder_reuse_order AS o USING (task_id, idem_key)
           ) AS alias ON alias.task_id=a.task_id AND alias.attempt_id=a.attempt_id
           WHERE a.task_id=? AND a.kind='build'
             AND json_extract(a.request,'$.node_id')=?
             AND (json_extract(a.request,'$.target')='x86-64-cpu'
                  OR json_type(a.request,'$.cross_toolchain')='object')
             AND json_extract(a.request,'$.dispatch_generation')=?
           ORDER BY MAX(a.rowid, COALESCE(alias.after_attempt, 0)) DESC,
                    alias.reuse_order DESC LIMIT 1""",
        (task_id, node_id, generation),
    ).fetchone()
    return store._decode('attempts', row) if row is not None else None


class Builder:
    def __init__(self, store, jobq_bin=JOBQ_BIN, jobq_dir=None):
        self.store = store
        self.jobs = Jobs(store, jobq_bin, jobq_dir)

    def _request(self, request):
        from .targets import profile
        if not isinstance(request, dict):
            raise ValueError('Build request must be an object')
        target = profile(request.get('target'))
        if set(request) - {'target', 'source', 'patch', 'tag', 'deadline_s', 'env', 'dependency', 'build_target',
                           'delivery', 'native_cmake_cache', 'verify_image', 'incremental'}:
            raise ValueError('Unknown build request fields')
        build_target = request.get('build_target', 'strata-dsv41')
        if not isinstance(build_target,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,100}',build_target):
            raise ValueError('Invalid declared build target')
        delivery = request.get('delivery', 'image')
        compiled_cross = delivery == 'compiled' and target == 'spark-gb10' and build_target == 'llama-server'
        if delivery == 'compiled' and not compiled_cross:
            raise ValueError('Compiled delivery requires the Spark llama-server target')
        if compiled_cross and set(request) & {'patch', 'dependency', 'native_cmake_cache', 'verify_image'}:
            raise ValueError('Compiled Spark delivery requires the accepted source commit and operator cross toolchain')
        if delivery not in {'image', 'native', 'compiled'} or (delivery == 'native' and
                (target not in {'spark-gb10', 'x86-64-cpu'} or build_target != 'llama-server')):
            raise ValueError('Native delivery requires a Spark or x86-64 CPU llama-server build')
        if target == 'x86-64-cpu' and (delivery != 'native' or set(request) & {'patch', 'dependency', 'native_cmake_cache'}):
            raise ValueError('The x86-64 CPU target requires a committed source-only llama-server build')
        verify_image = request.get('verify_image', False)
        if type(verify_image) is not bool or (verify_image and (target, build_target, delivery) != ('spark-gb10', 'llama-server', 'image')):
            raise ValueError('verify_image must be boolean and requires Spark llama-server image delivery when enabled')
        source = request['source']
        path = Path(source['path']).expanduser().resolve()
        def git(*args):
            if os.environ.get('FACTORY_BRIDGE_DIR'):
                from .bridge import call
                result = call('git', path=str(path), args=list(args))
                result.check_returncode()
                return result.stdout.strip()
            return subprocess.run(['git', '-C', str(path), *args], check=True,
                stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout.strip()
        try:
            commit = git('rev-parse', 'HEAD')
            if commit != source['commit'] or git('status', '--porcelain', '--untracked-files=all'):
                raise ValueError('Source must be clean and HEAD must equal commit')
            tree = git('rev-parse', 'HEAD^{tree}')
        except subprocess.CalledProcessError as exc:
            raise ValueError('Source must be a git repository') from exc
        if not isinstance(request.get('tag'), str) or not re.fullmatch(r'factory/(?:llamacpp|strata):[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', request['tag']):
            raise ValueError('tag must use factory/llamacpp or factory/strata namespace')
        deadline = request.get('deadline_s') or BUILD_TIMEOUT
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline) or deadline <= 0:
            raise ValueError('deadline_s must be positive and finite')
        extra = request.get('env', {})
        if not isinstance(extra, dict) or set(extra) - ENV_KEYS or not all(isinstance(v, str) for v in extra.values()):
            raise ValueError('Invalid build environment')
        env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
        operator_path = env.get('PATH', os.defpath)
        env.update(extra)
        # Normalize the actual environment jobq will capture. A requested PATH goes first but
        # cannot drop the operator's toolchain directories (cmake/ninja may live outside /usr/bin).
        parts = env.get('PATH', operator_path).split(os.pathsep) + operator_path.split(os.pathsep)
        env['PATH'] = os.pathsep.join(dict.fromkeys(p for p in parts if p))
        engine = Path(__file__).with_name('spark_engine.py') if target == 'spark-gb10' else Path(env.get('FACTORY_BUILD_ENGINE', ENGINE)).resolve()
        recipe = Path(__file__).resolve().parents[2] / 'deploy/spark/Runtime.Dockerfile' if target == 'spark-gb10' else RECIPE
        normalized = dict(target=target, source=dict(path=str(path), commit=commit, tree=tree),
            tag=request['tag'], deadline_s=deadline, env=env,
            engine_sha256=hashlib.sha256(engine.read_bytes()).hexdigest(),
            recipe_sha256=hashlib.sha256(recipe.read_bytes()).hexdigest())
        if target == 'x86-64-cpu':
            from . import native_cpu_engine
            normalized.update(build_target=build_target, delivery='native',
                              engine_sha256=hashlib.sha256(Path(native_cpu_engine.__file__).read_bytes()).hexdigest(),
                              recipe_sha256=native_cpu_engine.recipe_sha256())
        if target == 'spark-gb10':
            if deadline > 5400:
                raise ValueError('Spark build deadline exceeds 90 minutes')
            normalized['worker_sha256'] = hashlib.sha256(Path(__file__).with_name('build_job.py').read_bytes()).hexdigest()
            normalized['lifecycle_sha256'] = hashlib.sha256(Path(__file__).with_name('lab_lifecycle.py').read_bytes()).hexdigest()
        if compiled_cross:
            from . import native_cpu_engine
            if os.environ.get('FACTORY_BRIDGE_DIR'):
                from .bridge import call

                toolchain = json.loads(call('builder_cross_toolchain').stdout)
            else:
                toolchain = native_cpu_engine.cross_inputs()
            normalized.update(build_target=build_target, delivery='native', cross_toolchain=toolchain,
                              engine_sha256=hashlib.sha256(Path(native_cpu_engine.__file__).read_bytes()).hexdigest(),
                              recipe_sha256=native_cpu_engine.recipe_sha256(toolchain))
        elif target == 'spark-gb10':
            normalized['build_target'] = build_target
            if verify_image:
                normalized['verify_image'] = True
            if delivery == 'native':
                normalized['delivery'] = delivery
                cache = Path(request.get('native_cmake_cache', '')).resolve()
                from .spark_engine import native_recipe, native_ui_archive
                native_recipe(cache)
                normalized['native_cmake_cache'] = str(cache)
                normalized['native_cmake_cache_sha256'] = hashlib.sha256(cache.read_bytes()).hexdigest()
                if archive := native_ui_archive(cache):
                    normalized['native_ui_archive_sha256'] = hashlib.sha256(archive.read_bytes()).hexdigest()
            if request.get('patch'):
                raise ValueError('Spark patch builds require a committed clean source revision')
            dependency = request.get('dependency') or {}
            dependency_path = Path(dependency.get('path', '')).resolve()
            original_path = path
            path = dependency_path
            dep_head = git('rev-parse', 'HEAD')
            if dep_head != dependency.get('commit') or git('status', '--porcelain', '--untracked-files=all'):
                raise ValueError('Dependency must match a clean Git revision')
            normalized['dependency'] = dict(path=str(path), commit=dep_head, tree=git('rev-parse', 'HEAD^{tree}'))
            path = original_path
        if 'incremental' in request:
            if type(request['incremental']) is not bool or not (target == 'x86-64-cpu' or compiled_cross):
                raise ValueError('incremental must be boolean and applies to native CPU and cross-compiled Spark builds')
            if request['incremental']:
                normalized['incremental'] = True
        if target == 'x86-64-cpu' or compiled_cross:
            # The native sandbox owns the cache mount and compiler-cache environment.
            normalized['env'] = {key: value for key, value in env.items() if not key.startswith('CCACHE_')}
        if request.get('patch'):
            patch = Path(request['patch']).expanduser().resolve()
            normalized.update(patch=str(patch), patch_sha256=hashlib.sha256(patch.read_bytes()).hexdigest())
        return normalized

    def submit(self, task_id, request, idem_key, node_id=None, *, host_worktree=None):
        task = self.store.get_task(task_id)
        from .targets import profile
        if task.get('target') and profile(task['target']) != profile(request.get('target')):
            raise ValueError('Build target differs from task')
        if not isinstance(idem_key, str) or not idem_key.strip():
            raise ValueError('idem_key must be nonempty')
        constraints = task.get('constraints', {})
        from .extensions import task_hooks
        for hook, config in task_hooks('build_request', task):
            hook(self.store, task, config, request, node_id)
        config_only = 'config_image' in request
        if config_only:
            if node_id != 'build_image':
                raise ValueError('Config image builds require the graph build_image node')
            from .image_config_build import normalize
            request = normalize(request, constraints.get('config_image'))
        elif isinstance(constraints, dict) and constraints.get('local_commits'):
            owned = (self.store.home / 'agent-workspace' / task['source']['subpath']).resolve()
            from .parallel import settings
            max_nodes, _, worktrees = settings(task)
            if host_worktree is not None or (max_nodes > 1 and worktrees and os.environ.get('FACTORY_NODE_ID')):
                from .source_workbench import Workbench
                owned = Workbench(self.store, task_id, checkout=host_worktree).root
            if Path(request['source']['path']).resolve() != owned:
                raise ValueError('Build source is outside the task-owned checkout assigned to this actor')
            pinned_dep = constraints.get('build_request', {}).get('dependency')
            if pinned_dep is not None and request.get('dependency') != pinned_dep:
                raise ValueError('Build dependency differs from operator input')
        if not config_only:
            request = self._request(request)
        binding = constraints.get('execution_binding')
        if binding:
            request['execution_binding_id'] = binding['binding_id']
        if node_id is not None:
            request['node_id'] = node_id
            if request.get('target') == 'x86-64-cpu' or request.get('cross_toolchain'):
                from .scheduler import attempt_generation
                from .taskgraph import plan_get

                host = getattr(self.store, '_store', self.store)
                graph = plan_get(host, task_id)
                node = next((item for item in graph['nodes'] if item['node_id'] == node_id), None)
                if node and node.get('final_contract'):
                    request['dispatch_generation'] = hashlib.sha256(
                        encoded(attempt_generation(host, task_id, node, graph)).encode()).hexdigest()
        # Stable request path and argv keep attempt identity out of its fingerprint.
        digest = hashlib.sha256(encoded(request).encode()).hexdigest()
        root = self.store.home / 'requests'
        root.mkdir(exist_ok=True)
        request_path = root / (digest + '.json')
        if not request_path.exists():
            fd, name = tempfile.mkstemp(dir=root)
            with os.fdopen(fd, 'w') as stream:
                json.dump(request, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, request_path)
        argv = [os.environ.get('FACTORY_HOST_PYTHON', sys.executable), '-m', 'jiuwenswarm.factory.build_job', '--task', task_id,
                '--attempt', '{attempt_id}', '--request', str(request_path)]
        fp = fingerprint('build', request, argv, 'build', request['deadline_s'])
        work_fp = work_fingerprint(request)
        host = getattr(self.store, '_store', self.store)

        native = request.get('delivery') == 'native'
        spark = request.get('target') == 'spark-gb10'

        def _can_produce(attempt):
            return (not native or attempt['task_id'] == task_id) and (
                not spark or not attempt['resources'].get('shared_source_attempt_id'))

        def _matching_attempts():
            found = {}
            for att in host.find_attempts_by_fingerprint('build', fp, states=('succeeded', 'running', 'queued')):
                found[att['attempt_id']] = att
            for entry in host.find_reuse(work_fp, kind='build', states=('succeeded', 'running', 'queued')):
                aid = entry['record_id']
                if aid not in found:
                    row = host._db.execute("SELECT * FROM attempts WHERE attempt_id=? AND kind='build'", (aid,)).fetchone()
                    if row is not None:
                        att = host._decode('attempts', row)
                        if att['state'] in {'succeeded', 'running', 'queued'}:
                            found[aid] = att
            for row in host._db.execute(
                "SELECT * FROM attempts WHERE kind='build' AND state IN ('succeeded', 'running', 'queued') ORDER BY rowid DESC"
            ).fetchall():
                aid = row['attempt_id']
                if aid in found:
                    continue
                att = host._decode('attempts', row)
                if work_fingerprint(att['request']) == work_fp:
                    found[aid] = att
            return [attempt for attempt in found.values() if _can_produce(attempt)]

        # Reconcile matching jobs across tasks before deciding whether completed or in-flight work can be reused.
        for candidate in _matching_attempts():
            if candidate['state'] in {'queued', 'running'}:
                self.jobs.status(candidate['attempt_id'])

        from . import build_cache, telemetry
        with self.jobs.locked():
            alias = host._db.execute('SELECT * FROM builder_reuse_keys WHERE task_id=? AND idem_key=?', (task_id, idem_key)).fetchone()
            if alias:
                if alias['fingerprint'] != fp:
                    raise KeyConflict('Idempotency key names different inputs')
                return self.jobs._get(alias['attempt_id'])
            keyed = host._db.execute('SELECT fingerprint FROM attempts WHERE task_id=? AND idem_key=?', (task_id, idem_key)).fetchone()
            if keyed and keyed['fingerprint'] != fp:
                raise KeyConflict('Idempotency key names different inputs')
            def _handle_for(source, *, build_key=None):
                if source['task_id'] == task_id:
                    handle = source
                else:
                    local_res = dict(
                        work_fingerprint=work_fp,
                        reused=True,
                        shared_source_attempt_id=source['attempt_id'],
                        shared_source_task_id=source['task_id'],
                    )
                    if build_key:
                        local_res['build_cache_key'] = build_key
                    local = host.create_attempt(task_id, dict(
                        kind='build', idem_key=idem_key, fingerprint=fp, request=request, resources=local_res,
                    ))
                    local_aid = local['attempt_id']
                    if source['state'] == 'succeeded':
                        refs = _retain_shared_receipt(host, source, local)
                        host.transition_attempt(task_id, local_aid, 'running')
                        handle = host.transition_attempt(task_id, local_aid, 'succeeded', result_refs=refs)
                    elif source['state'] == 'running':
                        handle = host.transition_attempt(task_id, local_aid, 'running')
                    else:
                        handle = local
                with host._transaction():
                    host._db.execute(
                        'INSERT OR REPLACE INTO builder_reuse_keys VALUES (?,?,?,?)',
                        (task_id, idem_key, fp, handle['attempt_id']),
                    )
                    if request.get('dispatch_generation'):
                        # Order aliases and new attempts using the same attempt-row watermark.
                        host._db.execute(
                            'INSERT INTO builder_reuse_order SELECT ?, ?, MAX(rowid) FROM attempts WHERE task_id=?',
                            (task_id, idem_key, task_id),
                        )
                return handle

            if not keyed:
                matches = _matching_attempts()
                succeeded = [a for a in matches if a['state'] == 'succeeded']
                succeeded.sort(key=lambda a: (a['task_id'] == task_id, a.get('ended') or 0), reverse=True)
                if succeeded:
                    source = succeeded[0]
                    handle = _handle_for(source)
                    host.record_reuse(
                        work_fp, 'build', task_id, node_id or '', handle['attempt_id'], 'succeeded',
                        metadata=dict(
                            source_task_id=source['task_id'], source_attempt_id=source['attempt_id'],
                            action='reuse_receipt', work_fingerprint=work_fp,
                        ),
                    )
                    telemetry.emit_reuse(
                        host.home, task_id, action='reuse_receipt', kind='build', compat_key=work_fp,
                        node_id=node_id, source_task_id=source['task_id'], source_record_id=source['attempt_id'],
                    )
                    return handle
                inflight = [a for a in matches if a['state'] in {'running', 'queued'}]
                inflight.sort(key=lambda a: (a['state'] == 'running', a['task_id'] == task_id, a.get('started') or 0), reverse=True)
                if inflight:
                    source = inflight[0]
                    handle = _handle_for(source)
                    host.record_reuse(
                        work_fp, 'build', task_id, node_id or '', handle['attempt_id'], handle['state'],
                        metadata=dict(
                            source_task_id=source['task_id'], source_attempt_id=source['attempt_id'],
                            action='link_inflight', work_fingerprint=work_fp,
                        ),
                    )
                    telemetry.emit_reuse(
                        host.home, task_id, action='link_inflight', kind='build', compat_key=work_fp,
                        node_id=node_id, source_task_id=source['task_id'], source_record_id=source['attempt_id'],
                    )
                    return handle
                # Native artifacts and their receipts are owned by the compiling task.
                cache_key = None if native else _build_cache_key(request)
                if cache_key is not None:
                    cached = build_cache.lookup(host, cache_key, by=f'{task_id}:{node_id or idem_key}')
                    if isinstance(cached, dict):
                        cached_aid = cached.get('attempt_id')
                        if cached_aid:
                            row = host._db.execute(
                                "SELECT * FROM attempts WHERE attempt_id=? AND kind='build' AND state='succeeded'",
                                (cached_aid,),
                            ).fetchone()
                            if row is not None:
                                source = host._decode('attempts', row)
                            else:
                                source = None
                            if source is not None and _can_produce(source) and (
                                    not spark or work_fingerprint(source['request']) == work_fp):
                                handle = _handle_for(source, build_key=cache_key)
                                host.record_reuse(
                                    work_fp, 'build', task_id, node_id or '', handle['attempt_id'], 'succeeded',
                                    metadata=dict(
                                        source_task_id=source['task_id'], source_attempt_id=source['attempt_id'],
                                        action='reuse_receipt', build_key=cache_key, work_fingerprint=work_fp,
                                    ),
                                )
                                telemetry.emit_reuse(
                                    host.home, task_id, action='reuse_receipt', kind='build', compat_key=work_fp,
                                    node_id=node_id, source_task_id=source['task_id'], source_record_id=source['attempt_id'],
                                )
                                return handle
                    # Spark image receipts must trace back to a compatible build attempt.
                    if isinstance(cached, dict) and not spark:
                        attempt = host.create_attempt(task_id, dict(
                            kind='build', idem_key=idem_key, fingerprint=fp, request=request,
                            resources=dict(build_cache_key=cache_key, work_fingerprint=work_fp, reused=True),
                        ))
                        aid = attempt['attempt_id']
                        receipt_payload = dict(cached, request_fingerprint=fp, work_fingerprint=work_fp,
                                               reused=True, build_key=cache_key)
                        receipt_bytes = json.dumps(receipt_payload, sort_keys=True).encode('utf-8')
                        host.put_artifact(task_id, aid + ':receipt', receipt_bytes, 'application/json', aid)
                        host.transition_attempt(task_id, aid, 'running')
                        result = host.transition_attempt(task_id, aid, 'succeeded', result_refs=[aid + ':receipt'])
                        host.record_reuse(
                            work_fp, 'build', task_id, node_id or '', aid, 'succeeded',
                            metadata=dict(
                                source_task_id=task_id, source_attempt_id=aid,
                                action='reuse_receipt', build_key=cache_key, work_fingerprint=work_fp,
                            ),
                        )
                        telemetry.emit_reuse(
                            host.home, task_id, action='reuse_receipt', kind='build', compat_key=work_fp,
                            node_id=node_id, source_task_id=task_id, source_record_id=aid,
                        )
                        return result
        # Compiler inputs belong to the isolated command, never the host worker's environment.
        env = dict({} if native else request['env'], FACTORY_HOME=str(self.store.home))
        if native and not os.environ.get('FACTORY_BRIDGE_DIR'):
            # Bridged builds inherit this operator setting from the host bridge.
            from .native_cpu_engine import SHARED_CACHE_ENV
            if cache := os.environ.get(SHARED_CACHE_ENV):
                env[SHARED_CACHE_ENV] = str(Path(cache).expanduser().resolve())
        if binding:
            from .execution_binding import worker_environment
            env.update(worker_environment(binding))
        submitted = self.jobs.submit(task_id, 'build', request, idem_key, 'build', argv, request['deadline_s'], env)
        host.record_reuse(
            work_fp, 'build', task_id, node_id or '', submitted['attempt_id'], submitted['state'],
            metadata=dict(work_fingerprint=work_fp, fp=fp, target=request.get('target'), tag=request.get('tag')),
        )
        return submitted

    def inspect_checkout(self, attempt_id):
        """Measure the owned working tree after a successful build, without rerunning it."""
        from .build_provenance import CHECKOUT_NAMESPACE, _result_artifact
        from .execution_binding import digest, inventory
        from .release import payload_path
        import time

        attempt = self.jobs._get(attempt_id)
        task_id = attempt['task_id']
        request = attempt['request']
        node = os.environ.get('FACTORY_NODE_ID')
        if not node or request.get('node_id') != node or attempt['kind'] != 'build' or attempt['state'] != 'succeeded':
            raise ValueError('Checkout inspection requires a successful build owned by the active node')
        task = self.store.get_task(task_id)
        root = (self.store.home / 'agent-workspace').resolve()
        checkout = root / task['source']['subpath']
        if payload_path(checkout, root, directory=True) != checkout or str(checkout) != request['source']['path']:
            raise ValueError('Source differs from the owned build checkout')
        receipt_ref = _result_artifact(self.store, task_id, attempt, 'receipt')
        receipt = json.loads(self.store.artifact_bytes(task_id, receipt_ref['artifact_id']))
        ref = _result_artifact(self.store, task_id, attempt, 'build-record', receipt['build_record'])
        if receipt['request_fingerprint'] != attempt['fingerprint']:
            raise ValueError('Build record is outside this successful attempt')
        compiled = json.loads(self.store.artifact_bytes(task_id, ref['artifact_id']))
        if compiled['image']['Id'] != receipt['image_id']:
            raise ValueError('Image differs from the build receipt')

        def git(*args):
            return subprocess.check_output(['git', '-c', 'core.fsmonitor=false', '-C', str(checkout), *args],
                                           stdin=subprocess.DEVNULL, timeout=20, text=True).strip()

        observed_at = time.time()
        head = git('rev-parse', 'HEAD')
        files = inventory(checkout)
        actual = digest(files)
        status = git('status', '--porcelain', '--untracked-files=all')
        clean = not status
        expected = compiled['frozen-source_sha256']
        ggml = {name: sha for name, sha in files.items() if name.startswith('ggml/')}
        verified = head == request['source']['commit'] and head == git('rev-parse', 'HEAD') and clean and actual == expected
        evidence = dict(attempt_id=attempt_id, node_id=node, image_id=receipt['image_id'], observed_at=observed_at,
                        source_subpath=task['source']['subpath'], head=head, expected_commit=request['source']['commit'],
                        clean=clean, status=status[:2000], files=len(files), inventory_sha256=actual,
                        expected_inventory_sha256=expected, embedded_ggml_files=len(ggml),
                        embedded_ggml_inventory_sha256=digest(ggml), matches_build=verified)
        payload = json.dumps(evidence, sort_keys=True).encode()
        artifact = self.store.put_artifact(task_id, attempt_id + CHECKOUT_NAMESPACE + hashlib.sha256(payload).hexdigest(),
                                           payload, 'application/json', attempt_id)
        return dict(artifact_id=artifact['artifact_id'], measurement=evidence)

    def status(self, attempt_id):
        attempt = self.jobs._get(attempt_id)
        src_aid = (attempt.get('resources') or {}).get('shared_source_attempt_id')
        if src_aid:
            if attempt['state'] in {'succeeded', 'failed', 'cancelled'}:
                return attempt
            src = self.status(src_aid)
            host = getattr(self.store, '_store', self.store)
            with self.jobs.locked():
                attempt = self.jobs._get(attempt_id)
                if attempt['state'] in {'succeeded', 'failed', 'cancelled'}:
                    return attempt
                task_id, state = attempt['task_id'], src['state']
                if attempt['state'] == 'queued' and state in {'running', 'succeeded', 'failed'}:
                    attempt = host.transition_attempt(task_id, attempt_id, 'running')
                if state == 'succeeded':
                    refs = _retain_shared_receipt(host, src, attempt)
                    return host.transition_attempt(task_id, attempt_id, state, result_refs=refs)
                if state == 'cancelled' and attempt['state'] == 'running':
                    host.transition_attempt(task_id, attempt_id, 'cancel_requested')
                if state in {'failed', 'cancelled'}:
                    return host.transition_attempt(task_id, attempt_id, state)
                return attempt
        # A sealed successful build outlives the worker queue that compiled it.
        if attempt['state'] == 'succeeded' and attempt_id + ':receipt' in attempt['result_refs']:
            return attempt
        updated = self.jobs.status(attempt_id)
        if updated['kind'] == 'build' and updated['state'] == 'succeeded':
            host = getattr(self.store, '_store', self.store)
            req = updated.get('request') or {}
            work_fp = work_fingerprint(req)
            host.record_reuse(
                work_fp, 'build', updated['task_id'], req.get('node_id') or '', updated['attempt_id'], 'succeeded',
                metadata=dict(work_fingerprint=work_fp, fp=updated.get('fingerprint'),
                              target=req.get('target'), tag=req.get('tag')),
            )
        return updated

    def cancel(self, attempt_id):
        attempt = self.jobs._get(attempt_id)
        if (attempt.get('resources') or {}).get('shared_source_attempt_id'):
            raise ScopeDenied('Shared build can only be cancelled by its owning task')
        return self.jobs.cancel(attempt_id)

    def result(self, attempt_id):
        attempt = self.status(attempt_id)
        result = dict(attempt_id=attempt_id, state=attempt['state'],
                      result_refs=attempt['result_refs'] if attempt['state'] == 'succeeded' else [])
        receipt_id = attempt_id + ':receipt'
        if result['state'] != 'succeeded' or receipt_id not in result['result_refs']:
            return result
        if attempt['request'].get('target') != 'spark-gb10':
            return result
        from .build_provenance import image_evidence

        task_id = attempt['task_id']
        receipt = json.loads(self.store.artifact_bytes(task_id, receipt_id))
        _, refs = image_evidence(self.store, task_id, attempt, receipt)
        result['result_refs'] = list(dict.fromkeys([*result['result_refs'], *refs]))
        return result
