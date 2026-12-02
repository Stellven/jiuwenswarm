"""Validate the proposed post-images against the task-owned checkout in a private index."""
import json
import os
from pathlib import Path
import sys
import tempfile

from jiuwenswarm.factory.node_check import working_diff
from jiuwenswarm.factory.source_workbench import MAX_FILE_BYTES, MAX_PATHS, Workbench, _parts
from jiuwenswarm.factory.store import FactoryError, Store


def verify(workbench, inputs):
    if Path(inputs['checkout']).resolve() != workbench.root.resolve():
        raise ValueError('Candidate checkout differs from the task-owned workbench')
    with tempfile.TemporaryDirectory() as scratch:
        index = Path(scratch) / 'index'
        scratch_git = Path(scratch) / 'objects.git'
        workbench.git('init', '--bare', '--quiet', str(scratch_git))
        (scratch_git / 'objects/info/alternates').write_text(str(workbench.common_git_dir / 'objects') + '\n')
        head = workbench.git('rev-parse', 'HEAD').strip()

        def git(*args, **kwargs):
            return workbench.git('--git-dir', str(scratch_git), '--work-tree', str(workbench.root),
                                 *args, index=index, **kwargs)

        git('read-tree', head)
        patch = Path(inputs['diff_path']).read_bytes() if 'diff_path' in inputs else working_diff(workbench.root)
        git('apply', '--cached', '--whitespace=nowarn', '-', data=patch)
        paths = git('diff', '--cached', '--no-renames', '--name-only', '-z', head)
        paths = paths.split('\0')[:-1]
        if not 0 < len(paths) <= MAX_PATHS:
            raise ValueError(f'Expected 1 to {MAX_PATHS} changed workbench paths')
        for path in paths:
            _parts(path)
            entry = git('ls-files', '--stage', '-z', '--', path)
            if not entry:
                raise ValueError(f'{path}: deletion is outside the workbench write/edit operations')
            mode, blob, _ = entry.split(' ', 2)
            if mode not in ('100644', '100755') or int(git('cat-file', '-s', blob)) > MAX_FILE_BYTES:
                raise ValueError(f'{path} is not a bounded regular source file')
            git('cat-file', 'blob', blob)  # Decodes the exact post-image as UTF-8.
        return f'{len(paths)} source files against {head}: {paths}'


if __name__ == '__main__':
    row = dict(name='owned_change', stage='native CC execution')
    try:
        inputs = json.load(sys.stdin)['inputs']
        task = os.environ['FACTORY_TASK_ID']
        with Store(os.environ['FACTORY_HOME']) as store:
            detail = verify(Workbench(store.scoped(task), task, checkout=inputs['checkout']), inputs)
        row.update(status='pass', detail=detail)
    except (KeyError, OSError, ValueError, FactoryError) as exc:
        row.update(status='fail', detail=str(exc))
        if isinstance(exc, FileNotFoundError) and exc.filename == 'git':
            row['missing_tool'] = 'git'
    print(json.dumps(dict(outcome='ok', outputs=dict(done=row['status'] == 'pass', checks=[row]))))
