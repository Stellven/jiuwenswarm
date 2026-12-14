"""Falsifiable regression and boundary tests for repository whitelist, IntentRun redaction, and Stage-1 honesty."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import subprocess
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import yaml

from jiuwenswarm.factory import footage, intent_compiler as compiler
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import (
    FactoryIntentService,
    attach_intent_routes,
)

REPO = Path(__file__).resolve().parents[2]
ONTO = REPO / 'system-ontology'
SCRIPTS = ONTO / 'compiler' / 'scripts'
PRELOAD = ONTO / 'compiler' / 'examples' / 'muse-nvfp4-preload'
MUSE_TARGET = 'spec/muse-spark-open-on-dgx-spark/target'
MIMO_TARGET = 'spec/mimo-mxfp4-on-dgx-spark/target'
PINNED_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'
ORIGIN = {'origin': 'http://127.0.0.1:5175'}

REJECTED_REPOS = (
    '/srv/mirrors/llama.cpp',
    '/mnt/mirrors/llama.cpp',
    '/home/operator/llama.cpp',
    '/data/git/llama.cpp',
    'file:/data/llama.cpp',
    'file:///data/llama.cpp',
    'file://localhost/data/llama.cpp',
    'C:mirrors/llama.cpp',
    r'C:\mirrors\llama.cpp',
    'C:/mirrors/llama.cpp',
    'mirrors/llama.cpp',
    '~/llama.cpp',
    './llama.cpp',
    '../llama.cpp',
    r'\\host\share\llama.cpp',
    'https:///foo',
    'https://github.com/org/repo with space',
    '  https://github.com/org/repo  ',
    'https://github.com/org/repo\n',
    'https://github.com/org/repo\u2028',
    'https://github.com/org/repo?ref=main',
    'https://github.com/org/repo?',
    'https://github.com/org/repo#frag',
    'https://github.com/org/repo#',
    'https://user:pass@github.com/org/repo',
    'https://user:@github.com/org/repo',
    'https://github.com/org/../secret',
    'https://github.com:badport/org/repo',
    'git@host:../etc',
    'git@host:./repo',
    'git@host:',
    'git@host:~/repo',
    'git@host:-oProxyCommand=id',
    'git@host:org/repo?ref=main',
    'git@host:org/repo#frag',
    'git@host:C:/mirrors/llama.cpp',
    'git@2001:db8::20:team/engine.git',
    'git@[not-ipv6]:team/engine.git',
    'git@[127.0.0.1]:team/engine.git',
    'git@[example.com]:team/engine.git',
    'git@[::1/64]:team/engine.git',
    'git@[fe80::1%eth0]:team/engine.git',
    'git@[]:team/engine.git',
    'git@[2001:db8::20]:C:/mirrors/engine.git',
    'git@[2001:db8::20]:team/engine.git?ref=main',
    'git@[2001:db8::20]:.git',
    'https://github.com/.git',
    'git@host:.git',
    'git@foo..bar:org/repo',
    '-git@host:org/repo',
    'local://',
    'local://../escape',
    'local://a/b',
    'local://UpperCase',
    '   ',
    '\t',
    '\n',
    '\u2028',
)

ACCEPTED_REMOTE_REPOS = (
    'https://github.com/ggml-org/llama.cpp',
    'https://github.com/ggml-org/llama.cpp.git',
    'http://example.com/org/repo',
    'ssh://git@host/srv/llama.cpp',
    'git://example.com/org/repo.git',
    'git@host:org/repo.git',
    'git@host:/var/git/llama.cpp',
    'git@[2001:db8::20]:team/engine.git',
    'git@[2001:db8::20]:/var/git/engine.git',
    'git@[::1]:team/engine.git',
    'git@[::ffff:192.0.2.1]:team/engine.git',
)

MALFORMED_INPUT_JSON = (
    {'anchors': 'x'},
    {'anchors': []},
    {'anchors': {'engine': 123}},
    {'subject': 'x'},
    {'subject': {'engine': ['bad']}},
    {'source': []},
    {'source': {'repository': 123}},
    {'anchors': {'engine': {'repository': ['bad']}}},
    {'subject': {'engine': {'source': {'nested': 1}}}},
    {'workspace_resources': 'bad'},
    {'workspace_resources': {'code_dir': ['bad']}},
)


def _load_ground_core():
    key = '_test_ground_core_module'
    if key in sys.modules:
        return sys.modules[key]
    sdir = str(SCRIPTS)
    added = sdir not in sys.path
    if added:
        sys.path.insert(0, sdir)
    try:
        spec = importlib.util.spec_from_file_location(key, SCRIPTS / 'ground_core.py')
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added and sdir in sys.path:
            sys.path.remove(sdir)


def _run_cli(*args: str, onto: Path = ONTO) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    return subprocess.run(
        [sys.executable, '-B', str(onto / 'compiler' / 'intent_compile.py'), *args, '--ontology', str(onto)],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=env,
        timeout=90,
    )


def _run_check_core(req_path: Path, con_path: Path, out_check: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    return subprocess.run(
        [
            sys.executable, '-B', str(SCRIPTS / 'check_core.py'),
            '--request', str(req_path),
            '--contract', str(con_path),
            '--ontology', str(ONTO),
            '--out-check', str(out_check),
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=env,
        timeout=90,
    )


def _git(cwd: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    proc = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, env=env, check=True)
    return proc.stdout.strip()


def _assert_no_host_paths(text: str, forbidden_substrings: tuple[str, ...], label: str) -> None:
    hit = compiler._HOST_PATH.search(text)
    assert hit is None, f'Host path regex matched {hit.group()!r} in {label}'
    lowered = text.lower()
    for needle in forbidden_substrings:
        if needle:
            assert needle.lower() not in lowered, f'Forbidden substring {needle!r} leaked in {label}'


def _copy_ontology(dest: Path) -> Path:
    shutil.copytree(ONTO, dest, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
    return dest


def test_repo_policy_is_shared_canonical_authority():
    policy = compiler._repo_policy(ONTO)
    ground = _load_ground_core()
    assert policy.REPOSITORY_FIELD_PATHS == ground.REPOSITORY_FIELD_PATHS == (
        ('anchors', 'engine', 'repository'),
        ('subject', 'engine', 'source'),
        ('subject', 'engine', 'repository'),
        ('source', 'repository'),
    )
    policy.check_repository_value('repo', None)
    policy.check_repository_value('repo', '')


@pytest.mark.parametrize('bad_repo', REJECTED_REPOS)
def test_repository_whitelist_unit_rejects_local_whitespace_and_malformed_values(bad_repo: str):
    policy = compiler._repo_policy(ONTO)
    ground = _load_ground_core()
    assert policy.is_valid_repository(bad_repo) is False
    assert ground.is_valid_repository(bad_repo) is False
    with pytest.raises(ValueError) as exc_info:
        compiler.validate_repositories(repo=bad_repo, ontology_dir=ONTO)
    if bad_repo not in ('local://', '   ', '\t', '\n', '\u2028'):
        assert bad_repo not in str(exc_info.value)
    with pytest.raises(ground.PreflightError):
        ground.check_repository_value('repo', bad_repo)


@pytest.mark.parametrize(
    'bad_repo',
    [
        '/srv/mirrors/llama.cpp',
        'file:///data/llama.cpp',
        '  https://github.com/org/repo  ',
        'https://github.com/org/repo?ref=main',
        'https://user:pass@github.com/org/repo',
        'git@host:-oProxyCommand=id',
        123,
        ['x'],
        True,
    ],
)
def test_http_start_rejects_invalid_and_padded_repo_without_creating_run(tmp_path: Path, bad_repo):
    root = tmp_path / 'intent-runs'
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=root, ontology_dir=ONTO))
    with TestClient(app) as client:
        resp = client.post(
            '/api/factory/intent/runs',
            json={'text': 'Improve inference speed.', 'target': MIMO_TARGET, 'repo': bad_repo},
            headers=ORIGIN,
        )
        assert resp.status_code == 400, (bad_repo, resp.status_code, resp.text)
        assert 'code_dir' in resp.text
        if isinstance(bad_repo, str) and bad_repo.strip():
            assert bad_repo not in resp.text
    assert not root.exists() or list(root.iterdir()) == []


def test_http_start_treats_blank_repo_as_omitted_and_rejects_input_json_whitespace_repo(tmp_path: Path):
    root = tmp_path / 'intent-runs'
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=root, ontology_dir=ONTO))
    with TestClient(app) as client:
        r_bad = client.post('/api/factory/intent/runs', json={'input_json': 'not-an-object'}, headers=ORIGIN)
        assert r_bad.status_code == 400
        # Blank top-level repo strings are treated as omitted (fail only on missing text/preset/input)
        for blank in ('', '   '):
            r_blank = client.post('/api/factory/intent/runs', json={'repo': blank}, headers=ORIGIN)
            assert r_blank.status_code == 400
            assert 'code_dir' not in r_blank.text
        # Structured input_json whitespace-only repository still fails repository validation with 400
        r_ws = client.post(
            '/api/factory/intent/runs',
            json={
                'input_json': {
                    'schema': 'intent.task-input/1',
                    'task_id': 'ws-repo',
                    'intent': {'goal': 'Improve inference speed.'},
                    'anchors': {'target_spec': MIMO_TARGET, 'engine': {'repository': '   ', 'revision': PINNED_REV}},
                },
            },
            headers=ORIGIN,
        )
        assert r_ws.status_code == 400
        assert 'code_dir' in r_ws.text
    assert not root.exists() or list(root.iterdir()) == []


@pytest.mark.parametrize('bad_repo', ['/srv/mirrors/llama.cpp', 'file:/data/llama.cpp', r'C:\mirrors\llama.cpp', '   '])
def test_cli_ground_rejects_bad_repo_flag_without_echoing_path(tmp_path: Path, bad_repo: str):
    work = tmp_path / 'bad-repo-cli'
    proc = _run_cli(
        'ground',
        '--target', MIMO_TARGET,
        '--text', 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
        '--repo', bad_repo,
        '--id', 'bad-repo-cli',
        '--out-dir', str(work),
    )
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert '--code-dir' in combined
    if bad_repo.strip():
        assert bad_repo not in combined
    assert 'Traceback' not in combined
    assert not (work / 'request.json').exists()
    assert not (work / 'ground.yaml').exists()


@pytest.mark.parametrize(
    'kind,payload',
    [
        (
            'intent-task-input',
            {
                'schema': 'intent.task-input/1',
                'task_id': 'bad-repo-task-input',
                'intent': {'goal': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.'},
                'anchors': {
                    'target_spec': MIMO_TARGET,
                    'engine': {'repository': '/srv/mirrors/llama.cpp', 'revision': PINNED_REV},
                },
            },
        ),
        (
            'factory-task-input-source',
            {
                'format': 'factory.task-input/1',
                'requirements_id': 'bad-repo-factory-input',
                'objective': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
                'subject': {'engine': {'name': 'llama.cpp', 'source': 'file:/data/llama.cpp', 'revision': PINNED_REV}},
            },
        ),
        (
            'factory-task-input-repo',
            {
                'format': 'factory.task-input/1',
                'requirements_id': 'bad-repo-factory-repo',
                'objective': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
                'subject': {'engine': {'name': 'llama.cpp', 'repository': 'C:mirrors/llama.cpp', 'revision': PINNED_REV}},
            },
        ),
        (
            'native-request',
            {
                'origin': 'unit test',
                'description': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
                'target': {'model': 'MiMo-V2.6-Flash-MOPD', 'hardware': 'DGX Spark'},
                'source': {'repository': 'mirrors/llama.cpp', 'revision': PINNED_REV},
            },
        ),
        (
            'native-origin-url-with-valid-repo',
            {
                'origin': 'unit test',
                'description': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
                'target': {'model': 'MiMo-V2.6-Flash-MOPD', 'hardware': 'DGX Spark'},
                'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': PINNED_REV},
                'workspace_resources': {'code_dir': {'id': 'local-eng', 'origin_url': '/srv/x'}},
            },
        ),
    ],
)
def test_cli_ground_rejects_local_repo_in_all_structured_fields(tmp_path: Path, kind: str, payload: dict):
    in_file = tmp_path / f'{kind}.json'
    in_file.write_text(json.dumps(payload), encoding='utf-8')
    work = tmp_path / f'work-{kind}'
    proc = _run_cli('ground', '--target', MIMO_TARGET, '--input', str(in_file), '--out-dir', str(work))
    assert proc.returncode != 0
    assert 'Traceback' not in (proc.stdout + proc.stderr)
    assert not (work / 'ground.yaml').exists()


def test_normalize_request_rejects_degenerate_dot_git_origin_url_across_all_four_branches():
    ground = _load_ground_core()
    ws = ground.load_so_check(ONTO).Workspace(ONTO)
    bad_ws_res = {'code_dir': {'id': 'eng', 'origin_url': 'https://github.com/.git', 'head_commit': PINNED_REV}}
    cases = [
        'Improve inference speed.',
        {
            'schema': 'intent.task-input/1',
            'task_id': 'dot-git-origin',
            'intent': {'goal': 'Improve inference speed.'},
            'anchors': {'target_spec': MIMO_TARGET, 'engine': {'revision': PINNED_REV}},
        },
        {
            'format': 'factory.task-input/1',
            'requirements_id': 'dot-git-origin',
            'objective': 'Improve inference speed.',
            'subject': {'engine': {'name': 'llama.cpp', 'revision': PINNED_REV}},
        },
        {
            'origin': 'unit test',
            'description': 'Improve inference speed.',
            'target': {'model': 'MiMo-V2.6-Flash-MOPD', 'hardware': 'DGX Spark'},
            'source': {'revision': PINNED_REV},
        },
    ]
    for raw in cases:
        with pytest.raises(ground.PreflightError):
            ground.normalize_request(raw, ws, MIMO_TARGET, workspace_resources=bad_ws_res)

    native_with_valid_repo = {
        'origin': 'unit test',
        'description': 'Improve inference speed.',
        'target': {'model': 'MiMo-V2.6-Flash-MOPD', 'hardware': 'DGX Spark'},
        'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': PINNED_REV},
        'workspace_resources': {'code_dir': {'id': 'eng', 'origin_url': '/srv/x'}},
    }
    with pytest.raises(ground.PreflightError):
        ground.normalize_request(native_with_valid_repo, ws, MIMO_TARGET)
    with pytest.raises(ValueError):
        compiler.validate_repositories(native_with_valid_repo, ontology_dir=ONTO)


@pytest.mark.parametrize('good_repo', [*ACCEPTED_REMOTE_REPOS, 'local://my-engine'])
def test_repository_whitelist_accepts_valid_remotes_and_local_id(good_repo: str):
    policy = compiler._repo_policy(ONTO)
    assert policy.is_valid_repository(good_repo) is True
    assert policy.is_valid_repository(good_repo, allow_local_id=False) is (not good_repo.startswith('local://'))
    policy.check_repository_value('repo', good_repo)


def test_scp_var_repository_end_to_end_ground_check_core_and_redaction(tmp_path: Path):
    scp_repo = 'git@host:/var/git/llama.cpp'

    # 1. ground CLI accepts git@host:/var/git/llama.cpp verbatim
    work = tmp_path / 'scp-ground'
    proc = _run_cli(
        'ground',
        '--target', MIMO_TARGET,
        '--text', 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
        '--repo', scp_repo,
        '--revision', PINNED_REV,
        '--id', 'scp-repo-cli',
        '--out-dir', str(work),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads((work / 'request.json').read_text(encoding='utf-8'))['source']['repository'] == scp_repo

    # 2. check_core accepts git@host:/var/git/llama.cpp on /subject/engine/repository and /workspace_resources/code_dir/origin_url
    base_req = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))
    base_con = yaml.safe_load((PRELOAD / 'contract.yaml').read_text(encoding='utf-8'))
    cd_entry = {
        'id': 'engine-scp',
        'role': 'patched_engine',
        'is_git': True,
        'head_commit': base_req['source']['revision'],
        'branch': 'main',
        'origin_url': scp_repo,
        'dirty': False,
        'changed_files_count': 0,
        'tree_or_diff_sha256': '0' * 64,
    }
    good_req = dict(base_req, source=dict(base_req['source'], repository=scp_repo), workspace_resources={'code_dir': cd_entry})
    good_con = yaml.safe_load(yaml.safe_dump(base_con))
    good_con['subject']['engine']['repository'] = scp_repo
    good_con['subject']['engine']['local_workspace'] = {'resource_id': 'engine-scp', 'dirty': False, 'changed_files_count': 0}
    good_con['workspace_resources'] = {'code_dir': cd_entry}

    req_p, con_p, chk_p = tmp_path / 'req.json', tmp_path / 'con.yaml', tmp_path / 'chk.txt'
    req_p.write_text(json.dumps(good_req), encoding='utf-8')
    con_p.write_text(yaml.safe_dump(good_con, sort_keys=False), encoding='utf-8')
    res = _run_check_core(req_p, con_p, chk_p)
    chk_out = chk_p.read_text(encoding='utf-8') if chk_p.is_file() else (res.stdout + res.stderr)
    assert '[FORBIDDEN]' not in chk_out, chk_out

    # Divergent repository (HTTPS) + SCP origin_url also passes [FORBIDDEN] (no host_path or source_file hit)
    div_con = yaml.safe_load(yaml.safe_dump(good_con))
    div_con['subject']['engine']['repository'] = 'https://github.com/ggml-org/llama.cpp'
    div_con_p, div_chk_p = tmp_path / 'div_con.yaml', tmp_path / 'div_chk.txt'
    div_con_p.write_text(yaml.safe_dump(div_con, sort_keys=False), encoding='utf-8')
    div_res = _run_check_core(req_p, div_con_p, div_chk_p)
    div_out = div_chk_p.read_text(encoding='utf-8') if div_chk_p.is_file() else (div_res.stdout + div_res.stderr)
    assert '[FORBIDDEN]' not in div_out, div_out

    # Raw local /var/git/llama.cpp must still fail check_core with [FORBIDDEN] on both pointers
    bad_con = yaml.safe_load(yaml.safe_dump(good_con))
    bad_con['subject']['engine']['repository'] = '/var/git/llama.cpp'
    bad_con['workspace_resources']['code_dir']['origin_url'] = '/var/git/llama.cpp'
    bad_con_p, bad_chk_p = tmp_path / 'bad_con.yaml', tmp_path / 'bad_chk.txt'
    bad_con_p.write_text(yaml.safe_dump(bad_con, sort_keys=False), encoding='utf-8')
    bad_res = _run_check_core(req_p, bad_con_p, bad_chk_p)
    assert bad_res.returncode != 0
    bad_out = bad_chk_p.read_text(encoding='utf-8') if bad_chk_p.is_file() else (bad_res.stdout + bad_res.stderr)
    assert '[FORBIDDEN] /subject/engine/repository:' in bad_out
    assert '[FORBIDDEN] /workspace_resources/code_dir/origin_url:' in bad_out

    # 3. public_value() & IntentRun.emit() preserve valid SCP token while still scrubbing colon-prefixed host paths
    assert compiler.public_value(scp_repo) == scp_repo
    assert compiler.public_value(f'repo={scp_repo} error:/var/secret foo:/home/alice/x') == (
        f'repo={scp_repo} error:<local-path> foo:<local-path>'
    )
    assert compiler.public_value('error:/var/secret') == 'error:<local-path>'
    assert compiler.public_value('git@host:/var/git/../secret') == 'git@host:<local-path>'

    run_dir = tmp_path / 'intent-20261207T080000Z-111111'
    run_dir.mkdir()
    run = compiler.IntentRun(run_dir)
    run.emit('intent.request', repo=scp_repo, note='error:/var/secret')
    ev = footage.read_footage(run_dir)[-1]
    assert ev['payload']['repo'] == scp_repo
    assert ev['payload']['note'] == 'error:<local-path>'


@pytest.mark.parametrize('bad_payload', MALFORMED_INPUT_JSON)
def test_malformed_input_json_raises_preflight_error(bad_payload: dict):
    ground = _load_ground_core()
    with pytest.raises(ground.PreflightError):
        ground.validate_request_repositories(bad_payload)
    with pytest.raises(ground.PreflightError):
        ground.check_request_prose(bad_payload)


def test_malformed_input_json_cli_and_http_400(tmp_path: Path):
    sample = {'anchors': {'engine': 123}}
    in_file = tmp_path / 'malformed.json'
    in_file.write_text(json.dumps({'description': 'test', **sample}), encoding='utf-8')
    proc = _run_cli('ground', '--target', MIMO_TARGET, '--input', str(in_file), '--out-dir', str(tmp_path / 'w'))
    assert proc.returncode == 1
    assert '[ERROR]' in proc.stderr
    assert 'Traceback' not in proc.stderr

    root = tmp_path / 'http-runs'
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=root, ontology_dir=ONTO))
    with TestClient(app) as client:
        resp = client.post('/api/factory/intent/runs', json={'input_json': sample}, headers=ORIGIN)
        assert resp.status_code == 400
    assert not root.exists() or list(root.iterdir()) == []


def test_local_mirror_and_dot_git_origin_via_code_dir_stay_logical(tmp_path: Path):
    mirror = tmp_path / 'local-bare-mirror'
    mirror.mkdir()
    _git(mirror, 'init', '--bare')

    checkout = tmp_path / 'local-engine-checkout'
    checkout.mkdir()
    _git(checkout, 'clone', '--shared', '--no-checkout', str(REPO), '.')
    _git(checkout, 'sparse-checkout', 'set', '--no-cone', '/README.md')
    _git(checkout, 'checkout', '--detach', 'HEAD')
    _git(checkout, 'remote', 'set-url', 'origin', str(mirror))
    head_sha = _git(checkout, 'rev-parse', 'HEAD')

    task_dir = tmp_path / 'task-bundle'
    task_dir.mkdir()
    (task_dir / 'task.json').write_text(
        json.dumps({
            'schema': 'intent.task-input/1',
            'task_id': 'local-mirror-typed-ref',
            'intent': {'goal': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.'},
            'anchors': {'target_spec': MIMO_TARGET, 'engine': {'revision': head_sha}},
        }),
        encoding='utf-8',
    )
    work = tmp_path / 'work-local-mirror'
    proc = _run_cli(
        'ground',
        '--task-dir', str(task_dir),
        '--code-dir', f'engine-mirror:patched_engine={checkout}',
        '--out-dir', str(work),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    req_text = (work / 'request.json').read_text(encoding='utf-8')
    grd_text = (work / 'ground.yaml').read_text(encoding='utf-8')
    assert json.loads(req_text)['source']['repository'] == 'local://engine-mirror'
    forbidden = (str(mirror), mirror.as_posix(), str(checkout), checkout.as_posix(), str(ONTO), ONTO.as_posix())
    _assert_no_host_paths(req_text, forbidden, 'request.json')
    _assert_no_host_paths(grd_text, forbidden, 'ground.yaml')
    assert json.loads((work / 'meta.json').read_text(encoding='utf-8'))['resource_bindings']['engine-mirror'] == str(checkout.resolve())

    # Degenerate https://github.com/.git origin is also dropped instead of truncating to https://github.com
    _git(checkout, 'remote', 'set-url', 'origin', 'https://github.com/.git')
    ground = _load_ground_core()
    logical, _, _ = ground._inspect_code_dir({'id': 'engine-mirror', 'role': 'patched_engine', 'path': str(checkout)}, tmp_path)
    assert 'origin_url' not in logical


def test_root_pattern_boundaries_scrub_order_newlines_unc_and_redos():
    # Email-containing spaced root matches BEFORE sanitize turns email into <redacted>
    email_root = PureWindowsPath(r'C:\Users\alice@corp.com\OneDrive - Corp\my spaced root')
    pat = compiler._root_pattern(email_root)
    scrubbed = compiler._scrub_with_patterns(
        {
            'path': r'C:\Users\alice@corp.com\OneDrive - Corp\my spaced root\decision.yaml',
            'api_key': 'sk-secret-value-1234567890',
            'email': 'bob@corp.com',
        },
        (pat,),
    )
    assert scrubbed == {'path': '<local-path>', 'api_key': '<redacted>', 'email': '<redacted>'}

    # POSIX single-segment roots do not corrupt URLs or JSON pointers
    posix_pats = (compiler._root_pattern(PurePosixPath('/app')), compiler._root_pattern(PurePosixPath('/spec')))
    assert compiler._scrub_with_patterns('https://github.com/org/app/repo and /basis/target/spec', posix_pats) == (
        'https://github.com/org/app/repo and /basis/target/spec'
    )
    assert compiler._scrub_with_patterns('see /app/decision.yaml error:/spec/a.yaml', posix_pats) == (
        'see <local-path> error:<local-path>'
    )

    # Newline bleed rejected
    spaced_pat = compiler._root_pattern(PurePosixPath('/tmp/my spaced root'))
    assert spaced_pat.search('/tmp/my\nspaced root/file.yaml') is None
    assert spaced_pat.search('/tmp/my\r\nspaced root/file.yaml') is None
    assert spaced_pat.sub('<local-path>', '/tmp/my  spaced%20root/file.yaml') == '<local-path>'

    # UNC root matches \\, escaped \\\\, and //
    unc_pat = compiler._root_pattern(PureWindowsPath(r'\\server\share\my root'))
    assert unc_pat.sub('<local-path>', r'\\server\share\my root\a.yaml') == '<local-path>'
    assert unc_pat.sub('<local-path>', r'\\\\server\\share\\my root\\a.yaml') == '<local-path>'
    assert unc_pat.sub('<local-path>', '//server/share/my root/a.yaml') == '<local-path>'

    # Consecutive spaces do not cause exponential ReDoS backtracking on mismatch
    many_spaces_pat = compiler._root_pattern(PurePosixPath('/tmp/' + 'a' + ' ' * 25 + 'b'))
    adversarial = '/tmp/a' + ' ' * 25 + '!'
    t0 = time.perf_counter()
    assert many_spaces_pat.search(adversarial) is None
    assert time.perf_counter() - t0 < 0.2


def test_tool_result_scrubs_failures_and_exceptions_once_while_keeping_ok_output_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    secret_root = tmp_path / 'my spaced root'
    scrub = compiler.make_scrubber((secret_root,))
    calls_seen = 0

    def counting_scrub(val):
        nonlocal calls_seen
        if isinstance(val, str):
            calls_seen += 1
        return scrub(val)

    raw_err = f'failed at {secret_root / "digests" / "digest-0.yaml"}'
    call_fail, out_fail = compiler._tool_result('check_digest', 'doc-1', False, raw_err, scrub=counting_scrub)
    assert out_fail == 'failed at <local-path>'
    assert call_fail['output_preview'] == 'failed at <local-path>'
    assert calls_seen == 1

    raw_ok = f'exact quote citing {secret_root / "doc.md"}'
    call_ok, out_ok = compiler._tool_result('read_doc', 'doc-1', True, raw_ok, scrub=scrub)
    assert out_ok == raw_ok
    assert call_ok['output_preview'] == 'exact quote citing <local-path>'

    # End-to-end compile_intent: failed tool call + TimeoutExpired never leak paths into prompt-{turn}.txt
    run_dir = secret_root / 'intent-20261207T091500Z-fedcba'
    dec_text = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')
    req_desc = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))['description']
    real_run_cli = compiler._run_cli
    tool_step = 0

    def fake_run_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120):
        nonlocal tool_step
        if args and args[0] == 'read-doc':
            tool_step += 1
            if tool_step == 1:
                return subprocess.CompletedProcess(args, 1, stdout='', stderr=f'missing {run_dir / "extracted_docs" / "doc-1"}')
            raise subprocess.TimeoutExpired(cmd=[sys.executable, str(run_dir / 'secret.py')], timeout=5)
        return real_run_cli(args, onto=onto, timeout=timeout)

    monkeypatch.setattr(compiler, '_run_cli', fake_run_cli)
    prompts: list[str] = []

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        prompts.append(prompt)
        if len(prompts) in (1, 2):
            return {'text': '```yaml\nread_doc: doc-1\n```'}
        return {'text': dec_text}

    status = asyncio.run(
        compiler.compile_intent(req_desc, run_dir, slug='muse-nvfp4-preload', target=MUSE_TARGET, ontology_dir=ONTO, invoke=invoke, rounds=1)
    )
    assert status['state'] == 'succeeded', status
    forbidden = ('my spaced root', str(run_dir.resolve()), run_dir.resolve().as_posix())
    for turn_prompt in (run_dir / 'rounds' / '1' / 'prompt-1.txt', run_dir / 'rounds' / '1' / 'prompt-2.txt'):
        _assert_no_host_paths(turn_prompt.read_text(encoding='utf-8'), forbidden, turn_prompt.name)
    _assert_no_host_paths(prompts[1], forbidden, 'invoke prompt turn 1')
    _assert_no_host_paths(prompts[2], forbidden, 'invoke prompt turn 2')


@pytest.mark.parametrize(
    'text_or_input,repo,needle',
    [
        ('Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.', '/srv/mirrors/llama.cpp', '/srv/mirrors/llama.cpp'),
        (
            {
                'schema': 'intent.task-input/1',
                'task_id': 'bad-input-footage',
                'intent': {'goal': 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.'},
                'anchors': {'target_spec': MIMO_TARGET, 'engine': {'repository': '/srv/mirrors/llama.cpp', 'revision': PINNED_REV}},
            },
            None,
            '/srv/mirrors/llama.cpp',
        ),
        ('Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.', ['x'], "['x']"),
    ],
)
def test_compile_intent_validates_repo_before_logging_intent_request(tmp_path: Path, text_or_input, repo, needle: str):
    calls: list[str] = []

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        calls.append(prompt)
        return {'text': 'should never be called'}

    run_dir = tmp_path / 'my spaced root' / 'intent-20261207T090000Z-abcdef'
    status = asyncio.run(
        compiler.compile_intent(
            text_or_input, run_dir, slug='bad-repo-compile', target=MIMO_TARGET,
            repo=repo, ontology_dir=ONTO, invoke=invoke, rounds=2,
        )
    )
    assert status['state'] == 'failed'
    assert calls == []

    events = footage.read_footage(run_dir)
    assert all(e.get('event') != 'intent.request' for e in events), events
    assert any(e.get('event') == 'intent.failed' for e in events), events

    forbidden = (needle, 'spaced root', str(run_dir), run_dir.as_posix(), str(ONTO), ONTO.as_posix())
    _assert_no_host_paths((run_dir / 'status.json').read_text(encoding='utf-8'), forbidden, 'status.json')
    _assert_no_host_paths((run_dir / 'footage.jsonl').read_text(encoding='utf-8'), forbidden, 'footage.jsonl')


def test_spaced_roots_zero_tail_leakage_across_disk_check_txt_and_all_http_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    spaced_root = tmp_path / 'my spaced root'
    spaced_onto = _copy_ontology(tmp_path / 'my spaced ontology' / 'system-ontology')
    req_desc = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))['description']
    dec_text = (PRELOAD / 'decision.yaml').read_text(encoding='utf-8')
    real_run_cli = compiler._run_cli
    verify_calls = 0

    def fake_run_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120):
        nonlocal verify_calls
        if args and args[0] == 'verify':
            verify_calls += 1
            work = Path(args[args.index('--work-dir') + 1])
            if verify_calls in (1, 3):
                extra = f'\nroot_ref={spaced_root / "shared.lock"}' if verify_calls == 1 else ''
                leaked_stdout = (
                    f'[CHECK] failed reading {work / "decision.yaml"}\n'
                    f'posix={work.as_posix()}/contract.yaml\n'
                    f'repr={work!r}\n'
                    f'onto={spaced_onto / "compiler" / "scripts" / "check_core.py"}\n'
                    f'uri=file:///{spaced_onto.as_posix().lstrip("/").replace(" ", "%20")}/compiler/checks.yaml'
                    f'{extra}'
                )
                (work / 'check.txt').write_text(
                    f'[FORBIDDEN] check_core saw {spaced_onto / "ontology"} and {work}\n',
                    encoding='utf-8',
                )
                if verify_calls == 3:
                    (work / 'contract.yaml').write_text('schema: unverified\n', encoding='utf-8')
                return subprocess.CompletedProcess(args, 1, stdout=leaked_stdout, stderr=f'stderr at {spaced_onto}')
            proc = real_run_cli(args, onto=onto, timeout=timeout)
            if proc.returncode == 0 and (work / 'check.txt').is_file():
                (work / 'check.txt').write_text(
                    (work / 'check.txt').read_text(encoding='utf-8') + f'note: verified under {spaced_onto}\n',
                    encoding='utf-8',
                )
            return proc
        return real_run_cli(args, onto=onto, timeout=timeout)

    monkeypatch.setattr(compiler, '_run_cli', fake_run_cli)

    async def invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': dec_text}

    svc = FactoryIntentService(root=spaced_root, ontology_dir=spaced_onto, invoke=invoke)
    app = FastAPI()
    attach_intent_routes(app, svc)

    forbidden = (
        'my spaced root',
        'spaced root',
        'my spaced ontology',
        'spaced ontology',
        str(spaced_root.resolve()),
        spaced_root.resolve().as_posix(),
        str(spaced_onto.resolve()),
        spaced_onto.resolve().as_posix(),
    )

    with TestClient(app) as client:
        for route in ('/api/factory/intent/environment', '/api/factory/intent/presets'):
            resp = client.get(route)
            assert resp.status_code == 200, resp.text
            _assert_no_host_paths(resp.text, forbidden, f'HTTP {route}')

        comp_resp = client.post(
            '/api/factory/intent/runs',
            json={'text': req_desc, 'target': MUSE_TARGET, 'slug': 'muse-nvfp4-preload'},
            headers=ORIGIN,
        )
        assert comp_resp.status_code == 202, comp_resp.text
        comp_id = comp_resp.json()['id']
        for _ in range(200):
            det = client.get(f'/api/factory/intent/runs/{comp_id}').json()
            if det['status']['state'] in ('succeeded', 'failed'):
                break
            time.sleep(0.05)
        assert det['status']['state'] == 'succeeded', det
        assert verify_calls == 2

        run_dir = (spaced_root / comp_id).resolve()
        for rel in (
            'status.json',
            'intent-record.json',
            'footage.jsonl',
            'check.txt',
            'rounds/1/result.json',
            'rounds/1/check.txt',
            'rounds/2/result.json',
            'rounds/2/check.txt',
            'request.json',
            'ground.yaml',
            'contract.yaml',
            'sheet.txt',
        ):
            fpath = run_dir / rel
            assert fpath.is_file(), f'missing {rel}'
            _assert_no_host_paths(fpath.read_text(encoding='utf-8'), forbidden, f'{comp_id}/{rel}')

        legacy_id = 'intent-20261207T101010Z-112233'
        legacy_dir = spaced_root / legacy_id
        legacy_dir.mkdir(parents=True)
        (legacy_dir / 'status.json').write_text(json.dumps({'state': 'succeeded'}), encoding='utf-8')
        (legacy_dir / 'contract.yaml').write_text(
            yaml.safe_dump({'schema': 'intent.contract/2', 'note': f'legacy {spaced_root / "a"} and {spaced_onto / "b"}'}),
            encoding='utf-8',
        )

        for route in (
            '/api/factory/intent/runs',
            f'/api/factory/intent/runs/{comp_id}',
            f'/api/factory/intent/runs/{comp_id}/footage',
            f'/api/factory/intent/runs/{comp_id}/footage?format=jsonl',
            f'/api/factory/intent/runs/{comp_id}/contract.yaml',
            f'/api/factory/intent/runs/{legacy_id}/contract.yaml',
            f'/api/factory/intent/runs/{legacy_id}',
        ):
            r = client.get(route)
            assert r.status_code == 200, (route, r.text)
            _assert_no_host_paths(r.text, forbidden, f'HTTP {route}')

        # materialize_preset scrubs check.txt and unlinks unverified contract.yaml on failure
        monkeypatch.chdir(tmp_path)
        rel_dir = Path('my spaced root') / 'intent-20261207T102030Z-aabbcc'
        preset_status = compiler.materialize_preset(
            'muse-nvfp4-preload',
            rel_dir,
            ontology_dir=Path('my spaced ontology') / 'system-ontology',
        )
        assert preset_status['state'] == 'failed'
        assert verify_calls == 3
        assert not (rel_dir.resolve() / 'contract.yaml').exists()
        for rel in ('status.json', 'footage.jsonl', 'verify-error.txt', 'check.txt'):
            _assert_no_host_paths((rel_dir.resolve() / rel).read_text(encoding='utf-8'), forbidden, f'preset/{rel}')


def test_go_compile_uncaught_exception_scrubs_spaced_task_and_code_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root = tmp_path / 'runs'
    task_dir = tmp_path / 'my spaced task dir'
    code_dir = tmp_path / 'my spaced code dir'
    task_dir.mkdir()
    code_dir.mkdir()

    async def boom(*args, **kwargs):
        raise RuntimeError(f'crash reading {task_dir / "task.json"} and {code_dir / "engine.cpp"}')

    monkeypatch.setattr(compiler, 'compile_intent', boom)
    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=root, ontology_dir=ONTO))
    with TestClient(app) as client:
        resp = client.post(
            '/api/factory/intent/runs',
            json={'task_dir': str(task_dir), 'code_dir': str(code_dir)},
            headers=ORIGIN,
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()['id']
        for _ in range(100):
            det = client.get(f'/api/factory/intent/runs/{run_id}').json()
            if det['status']['state'] == 'failed':
                break
            time.sleep(0.02)
        assert det['status']['state'] == 'failed'
    status_text = (root / run_id / 'status.json').read_text(encoding='utf-8')
    _assert_no_host_paths(
        status_text,
        ('my spaced task dir', 'my spaced code dir', str(task_dir.resolve()), str(code_dir.resolve())),
        'go_compile fallback status.json',
    )


def test_contract_yaml_routes_through_status_and_returns_404_on_interrupted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root = tmp_path / 'runs'
    run_id = 'intent-20261207T111111Z-deadbe'
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    (run_dir / 'status.json').write_text(json.dumps({'state': 'running', 'planner_compatible': True}), encoding='utf-8')
    (run_dir / 'contract.yaml').write_text('schema: intent.contract/2\n', encoding='utf-8')

    svc = FactoryIntentService(root=root, ontology_dir=ONTO)
    status_calls: list[str] = []
    real_status = svc._status

    def spy_status(intent_id: str, status: dict):
        status_calls.append(intent_id)
        return real_status(intent_id, status)

    monkeypatch.setattr(svc, '_status', spy_status)
    app = FastAPI()
    attach_intent_routes(app, svc)
    with TestClient(app) as client:
        resp = client.get(f'/api/factory/intent/runs/{run_id}/contract.yaml')
        assert resp.status_code == 404, resp.text
        # Must route through _status DURING GET /contract.yaml itself
        assert status_calls == [run_id]

        det = client.get(f'/api/factory/intent/runs/{run_id}').json()
        assert det['status']['state'] == 'interrupted'
        assert det['contract_yaml'] is None

        # Even if disk says state='succeeded', overriding to 'interrupted' via _status yields 404
        (run_dir / 'status.json').write_text(json.dumps({'state': 'succeeded'}), encoding='utf-8')
        monkeypatch.setattr(svc, '_status', lambda iid, st: dict(st, state='interrupted'))
        resp2 = client.get(f'/api/factory/intent/runs/{run_id}/contract.yaml')
        assert resp2.status_code == 404, resp2.text


def test_shipped_preset_marks_schema_only_verification(tmp_path: Path):
    shipped = [p['id'] for p in compiler.presets(ontology_dir=ONTO) if p.get('source') == 'shipped_contract']
    assert shipped, 'Expected at least one shipped_contract preset'
    status = compiler.materialize_preset(shipped[0], tmp_path / 'intent-20261207T121212Z-010203', ontology_dir=ONTO)
    assert status.get('verification') == 'schema_only'


def test_legacy_pre_53_shipped_contract_run_normalizes_to_schema_only_readonly(tmp_path: Path):
    root = tmp_path / 'intent-runs'
    shipped = next(p for p in compiler.presets(ontology_dir=ONTO) if p['id'] == '6-compose-ttft-features')
    contract_yaml = shipped['contract_yaml']

    def _seed(run_id: str, status_doc: dict, record_doc: dict | None) -> Path:
        run_dir = root / run_id
        run_dir.mkdir(parents=True)
        (run_dir / 'status.json').write_text(json.dumps(status_doc, sort_keys=True) + '\n', encoding='utf-8')
        (run_dir / 'contract.yaml').write_text(contract_yaml, encoding='utf-8')
        if record_doc is not None:
            (run_dir / 'intent-record.json').write_text(json.dumps(record_doc), encoding='utf-8')
        return run_dir

    legacy_id = 'intent-20261201T100000Z-aaaa01'
    legacy_null_id = 'intent-20261201T100001Z-aaaa02'
    legacy_empty_id = 'intent-20261201T100002Z-aaaa03'
    example_id = 'intent-20261201T100003Z-bbbb01'
    custom_id = 'intent-20261201T100004Z-bbbb02'
    no_rec_id = 'intent-20261201T100005Z-bbbb03'
    explicit_id = 'intent-20261201T100006Z-cccc01'

    legacy_dir = _seed(
        legacy_id,
        {'state': 'succeeded', 'preset_id': '6-compose-ttft-features', 'planner_compatible': True},
        {'format': 'factory.intent-record/1', 'preset_id': '6-compose-ttft-features', 'source': 'shipped_contract'},
    )
    raw_before = (legacy_dir / 'status.json').read_bytes()
    _seed(legacy_null_id, {'state': 'succeeded', 'planner_compatible': True, 'verification': None}, {'source': 'shipped_contract'})
    _seed(legacy_empty_id, {'state': 'succeeded', 'planner_compatible': True, 'verification': ''}, {'source': 'shipped_contract'})
    _seed(example_id, {'state': 'succeeded', 'planner_compatible': True}, {'source': 'ontology_example'})
    _seed(custom_id, {'state': 'succeeded', 'planner_compatible': True}, {'source': 'custom'})
    _seed(no_rec_id, {'state': 'succeeded', 'planner_compatible': True}, None)
    _seed(explicit_id, {'state': 'succeeded', 'planner_compatible': True, 'verification': 'full'}, {'source': 'shipped_contract'})

    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=root, ontology_dir=ONTO))
    with TestClient(app) as client:
        for rid in (legacy_id, legacy_null_id, legacy_empty_id):
            det = client.get(f'/api/factory/intent/runs/{rid}')
            assert det.status_code == 200, det.text
            assert det.json()['status'].get('verification') == 'schema_only', rid
        for rid in (example_id, custom_id, no_rec_id):
            det = client.get(f'/api/factory/intent/runs/{rid}')
            assert det.status_code == 200, det.text
            assert 'verification' not in det.json()['status'], rid
        det_full = client.get(f'/api/factory/intent/runs/{explicit_id}')
        assert det_full.status_code == 200, det_full.text
        assert det_full.json()['status'].get('verification') == 'full'

        listing = client.get('/api/factory/intent/runs')
        assert listing.status_code == 200, listing.text
        by_id = {item['id']: item for item in listing.json()['runs']}
        for rid in (legacy_id, legacy_null_id, legacy_empty_id):
            assert by_id[rid].get('verification') == 'schema_only', rid
        for rid in (example_id, custom_id, no_rec_id):
            assert 'verification' not in by_id[rid], rid
        assert by_id[explicit_id].get('verification') == 'full'

    assert (legacy_dir / 'status.json').read_bytes() == raw_before


def test_bracketed_ipv6_scp_ground_check_core_and_redaction(tmp_path: Path):
    policy = compiler._repo_policy(ONTO)
    ipv6_rel = 'git@[2001:db8::20]:team/engine.git'
    ipv6_abs = 'git@[2001:db8::20]:/var/git/engine.git'
    ipv6_v4map = 'git@[::ffff:192.0.2.1]:team/engine.git'
    for good in (ipv6_rel, ipv6_abs, 'git@[::1]:team/engine.git', ipv6_v4map):
        assert policy.is_scp_repository(good) is True, good
        assert policy.is_valid_repository(good) is True, good
    for bad in (
        'git@2001:db8::20:team/engine.git',
        'git@[not-ipv6]:team/engine.git',
        'git@[127.0.0.1]:team/engine.git',
        'git@[example.com]:team/engine.git',
        'git@[::1/64]:team/engine.git',
        'git@[fe80::1%eth0]:team/engine.git',
        'git@[]:team/engine.git',
        'git@[2001:db8::20]:C:/mirrors/engine.git',
        'git@[2001:db8::20]:team/engine.git?ref=main',
        'git@[2001:db8::20]:.git',
    ):
        assert policy.is_scp_repository(bad) is False, bad
        assert policy.is_valid_repository(bad) is False, bad

    # Real CLI ground regression with bracketed IPv6 SCP remote + pinned revision
    work = tmp_path / 'ipv6-scp-ground'
    proc = _run_cli(
        'ground',
        '--target', MIMO_TARGET,
        '--text', 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark.',
        '--repo', ipv6_rel,
        '--revision', PINNED_REV,
        '--id', 'ipv6-scp-cli',
        '--out-dir', str(work),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads((work / 'request.json').read_text(encoding='utf-8'))['source']['repository'] == ipv6_rel

    # check_core accepts relative, /var/git absolute, and IPv4-mapped bracketed IPv6 SCP remotes
    base_req = json.loads((PRELOAD / 'request.json').read_text(encoding='utf-8'))
    base_con = yaml.safe_load((PRELOAD / 'contract.yaml').read_text(encoding='utf-8'))
    for idx, repo in enumerate((ipv6_rel, ipv6_abs, ipv6_v4map)):
        cd_entry = {
            'id': 'engine-ipv6',
            'role': 'patched_engine',
            'is_git': True,
            'head_commit': base_req['source']['revision'],
            'branch': 'main',
            'origin_url': repo,
            'dirty': False,
            'changed_files_count': 0,
            'tree_or_diff_sha256': '0' * 64,
        }
        good_req = dict(base_req, source=dict(base_req['source'], repository=repo), workspace_resources={'code_dir': cd_entry})
        good_con = yaml.safe_load(yaml.safe_dump(base_con))
        good_con['subject']['engine']['repository'] = repo
        good_con['subject']['engine']['local_workspace'] = {'resource_id': 'engine-ipv6', 'dirty': False, 'changed_files_count': 0}
        good_con['workspace_resources'] = {'code_dir': cd_entry}
        req_p, con_p, chk_p = tmp_path / f'r{idx}.json', tmp_path / f'c{idx}.yaml', tmp_path / f'k{idx}.txt'
        req_p.write_text(json.dumps(good_req), encoding='utf-8')
        con_p.write_text(yaml.safe_dump(good_con, sort_keys=False), encoding='utf-8')
        res = _run_check_core(req_p, con_p, chk_p)
        chk_out = chk_p.read_text(encoding='utf-8') if chk_p.is_file() else (res.stdout + res.stderr)
        assert '[FORBIDDEN]' not in chk_out, (repo, chk_out)

    # public_value preserves valid bracketed IPv6 SCP tokens and scrubs adjacent host paths
    assert compiler.public_value(ipv6_rel) == ipv6_rel
    assert compiler.public_value(ipv6_abs) == ipv6_abs
    assert compiler.public_value(f'{ipv6_abs}:12') == f'{ipv6_abs}:12'
    assert compiler.public_value(f'{ipv6_rel}:/var/secret') == f'{ipv6_rel}:<local-path>'
    assert compiler.public_value(r'git@[2001:db8::20]:C:\Users\alice\secret') == 'git@[2001:db8::20]:<local-path>'
    paren = compiler.public_value(f'{ipv6_rel}(/home/alice/x)')
    assert paren.startswith(f'{ipv6_rel}(<local-path>')
    assert '/home/alice/x' not in paren
    assert (
        compiler.public_value('git@[2001:db8::20]:/var/git/repo?next=/home/alice/x')
        == 'git@[2001:db8::20]:/var/git/repo?next=<local-path>'
    )
    assert compiler.public_value('git@[not-ipv6]:/var/secret') == 'git@[not-ipv6]:<local-path>'


def test_scp_token_redaction_stops_before_adjacent_host_paths_and_preserves_lineno():
    assert compiler.public_value('git@host:org/repo:/var/secret') == 'git@host:org/repo:<local-path>'
    assert compiler.public_value(r'git@host:org/repo:C:\Users\alice\secret') == 'git@host:org/repo:<local-path>'
    assert compiler.public_value(r'foo@bar:C:\Users\alice\secret') == 'foo@bar:<local-path>'
    paren = compiler.public_value('git@host:org/repo(/home/alice/x)')
    assert paren.startswith('git@host:org/repo(<local-path>')
    assert '/home/alice/x' not in paren
    assert compiler.public_value('git@host:/var/git/repo?next=/home/alice/x') == 'git@host:/var/git/repo?next=<local-path>'
    assert compiler.public_value('git@host:/var/git/llama.cpp') == 'git@host:/var/git/llama.cpp'
    assert compiler.public_value('git@host:/var/git/llama.cpp:12') == 'git@host:/var/git/llama.cpp:12'


def test_repo_policy_loader_falls_back_on_missing_env_dir_without_sys_modules_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv('FACTORY_ONTOLOGY_DIR', str(tmp_path / 'does-not-exist'))
    assert compiler.public_value('err by alice@corp.com') == 'err by <redacted>'
    assert not any(k.startswith('_factory_repo_policy_') for k in sys.modules)


def test_check_core_help_runs_under_safe_path_flag():
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    proc = subprocess.run(
        [sys.executable, '-B', '-P', str(SCRIPTS / 'check_core.py'), '--help'],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
