import subprocess
from pathlib import Path

from jiuwenswarm.factory import lab_build, lab_manager
from jiuwenswarm.factory.store import Store


def _make_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.invalid'], cwd=root, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=root, check=True)
    (root / 'kernel.cu').write_text('int f() { return 1; }\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'kernel.cu'], cwd=root, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'base'], cwd=root, check=True)
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    (root / 'kernel.cu').write_text('int f() { return 2; }\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'kernel.cu'], cwd=root, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'change'], cwd=root, check=True)
    return base


def _put_task(store: Store, task_id: str, *, custody: bool) -> None:
    constraints = {'lab_delivery': 'custody'} if custody else {}
    store.create_task({
        'task_id': task_id,
        'objective': 'Test source bundle include_base default.',
        'constraints': constraints,
        'allowed_effects': ['workspace.read', 'workspace.write'],
        'target': 'bluezone-sm89',
        'budget': {'max_steps': 8},
    })


def test_source_bundle_defaults_include_base_true_for_custody_tasks(tmp_path: Path):
    repo = tmp_path / 'repo'
    base = _make_git_repo(repo)
    store = Store(tmp_path / 'home')
    try:
        _put_task(store, 'custody-task', custody=True)
        mgr = lab_manager.LabManager(store)
        bundled = mgr.source_bundle('custody-task', str(repo), base, recipe='source-only', worktree=False)
        aid = bundled['subject']['identity']['artifact_id']
        art = store.read_artifact('custody-task', aid)
        doc = lab_build.read_bundle(store.home / art['location'])
        assert doc['source'].get('base_bundle'), 'Custody source bundle must include pinned Git base bundle by default'
    finally:
        store.close()


def test_source_bundle_keeps_include_base_false_for_non_custody_tasks(tmp_path: Path):
    repo = tmp_path / 'repo'
    base = _make_git_repo(repo)
    store = Store(tmp_path / 'home')
    try:
        _put_task(store, 'normal-task', custody=False)
        mgr = lab_manager.LabManager(store)
        bundled = mgr.source_bundle(
            'normal-task', str(repo), base, recipe='source-only',
            repository='https://example.invalid/llama.cpp.git', worktree=False,
        )
        aid = bundled['subject']['identity']['artifact_id']
        art = store.read_artifact('normal-task', aid)
        doc = lab_build.read_bundle(store.home / art['location'])
        assert not doc['source'].get('base_bundle')
    finally:
        store.close()
