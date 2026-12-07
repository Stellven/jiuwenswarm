"""Pinned planner compiler versions. Only the local admission service writes this directory."""
from __future__ import annotations

from contextlib import closing
import hashlib
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile

COMPILER = Path(__file__).with_name('plan_compile.py')
SOURCE_PATH = 'jiuwenswarm/factory/plan_compile.py'
BUILTIN = 'builtin'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def registry():
    value = os.environ.get('FACTORY_PLANNER_RELEASES')
    return Path(value).resolve() if value else None


@lru_cache(maxsize=1)
def host_revision():
    digest = hashlib.sha256()
    for file in sorted(COMPILER.parent.glob('*.py')):
        digest.update(file.name.encode() + b'\0' + hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def head(root):
    if root is None:
        return 0, BUILTIN
    with closing(sqlite3.connect((root / 'versions.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT revision FROM host WHERE id=1').fetchone() != (host_revision(),):
            raise ValueError('Planner host changed; initialize a release directory for the new host')
        row = db.execute('SELECT seq, version FROM activations ORDER BY seq DESC LIMIT 1').fetchone()
    return row or (0, BUILTIN)


def initialize(root):
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / 'versions.sqlite')) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS host(id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS versions(version TEXT PRIMARY KEY, source BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS activations(
                seq INTEGER PRIMARY KEY, version TEXT NOT NULL, parent TEXT NOT NULL,
                receipt TEXT NOT NULL UNIQUE, action TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trials(receipt TEXT PRIMARY KEY, evidence TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS parent_graphs(cache_key TEXT PRIMARY KEY, result TEXT NOT NULL);
        """)
        db.execute('INSERT OR IGNORE INTO host VALUES(1,?)', (host_revision(),))
        db.commit()


def activate(root, expected, source, receipt, *, rollback=False, evidence=None):
    """Compare and swap even across rollback-to-parent; retrying a receipt is idempotent."""
    version = BUILTIN if source is None else sha(source)
    with closing(sqlite3.connect(root / 'versions.sqlite', isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT revision FROM host WHERE id=1').fetchone() != (host_revision(),):
            raise ValueError('Planner compiler and release registry use different hosts')
        prior = db.execute('SELECT seq,version,parent,action FROM activations WHERE receipt=?', (receipt,)).fetchone()
        action = 'rollback' if rollback else 'admit'
        if prior:
            if prior[1:] != (version, expected[1], action) or prior[0] != expected[0] + 1:
                raise ValueError('Conflicting planner receipt')
            return prior[0], version
        last = db.execute('SELECT seq,version,parent,action FROM activations ORDER BY seq DESC LIMIT 1').fetchone()
        if tuple(expected) != (last[:2] if last else (0, BUILTIN)):
            raise ValueError('Active planner changed during evaluation')
        if rollback and (not last or last[2] != version or last[3] != 'admit'):
            raise ValueError('Rollback must select the parent of the active admission')
        if expected[1] == version or (not rollback and source is None):
            raise ValueError('Planner version did not change')
        if not rollback and db.execute("SELECT 1 FROM activations WHERE parent=? AND action='rollback'",
                                       (version,)).fetchone():
            raise ValueError('This compiler was rolled back; propose a new version')
        if source is not None:
            db.execute('INSERT OR IGNORE INTO versions VALUES(?,?)', (version, source))
        seq = db.execute('INSERT INTO activations(version,parent,receipt,action) VALUES(?,?,?,?)',
                         (version, expected[1], receipt, action)).lastrowid
        if evidence is not None:
            db.execute('INSERT INTO trials VALUES(?,?)', (receipt, json.dumps(evidence, allow_nan=False)))
        db.commit()
        return seq, version


def source_for(root, version):
    if version == BUILTIN:
        return COMPILER.read_bytes()
    if root is None or not re.fullmatch('[a-f0-9]{64}', version):
        raise ValueError('Unknown planner version')
    with closing(sqlite3.connect((root / 'versions.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT revision FROM host WHERE id=1').fetchone() != (host_revision(),):
            raise ValueError('Pinned planner belongs to a different host revision')
        row = db.execute('SELECT source FROM versions WHERE version=?', (version,)).fetchone()
    if row is None or sha(row[0]) != version:
        raise ValueError('Pinned planner compiler is missing or corrupt')
    return row[0]


def pinned(version):
    if version == BUILTIN:
        return None
    return source_for(registry(), version)


# Only compiler data crosses this boundary. The trusted host runs static checks and TLC.
# The candidate has no network, host PID namespace, credentials, writable checkout or registry.
_WORKER = """
import json, sys
sys.path[:0] = ['/app', '/site']
from jiuwenswarm.factory import plan_compile
args = json.load(sys.stdin)
try:
    result = {'compiled': plan_compile.compile_plan_with_resolution(**args)}
except plan_compile.CompileError as exc:
    result = {'problems': exc.problems}
print(json.dumps(result, allow_nan=False))
"""


def isolated_compile(source, ir, selection, task_input, catalog):
    from .plan_compile import CompileError
    if len(source) > 512 * 1024:
        raise ValueError('Planner compiler exceeds source limit')
    base = Path(sys.base_prefix).resolve()
    python = Path(sys.executable).resolve()
    site = sysconfig.get_path('purelib')
    with tempfile.TemporaryDirectory(prefix='factory-planner-') as folder:
        module = Path(folder) / 'candidate.py'
        module.write_bytes(source)
        command = ['bwrap', '--unshare-all', '--die-with-parent', '--new-session', '--cap-drop', 'ALL',
                   '--clearenv', '--ro-bind', '/usr', '/usr']
        for lib in ('/lib', '/lib64'):
            if Path(lib).exists():
                command.extend(['--ro-bind', lib, lib])
        if not base.is_relative_to('/usr') and base != Path('/'):
            command.extend(['--ro-bind', str(base), str(base)])
        command.extend(['--ro-bind', site, '/site', '--ro-bind', str(COMPILER.parent), '/app/jiuwenswarm/factory',
                        '--ro-bind', str(COMPILER.parents[1] / 'ccv2'), '/app/jiuwenswarm/ccv2',
                        '--ro-bind', str(module), '/app/jiuwenswarm/factory/plan_compile.py',
                        '--dev', '/dev', '--proc', '/proc', '--chdir', '/app',
                        '/usr/bin/prlimit', '--cpu=20', '--as=536870912', '--fsize=8388608', '--nofile=64',
                        '--nproc=32', '--', str(python), '-ISB', '-X', 'pycache_prefix=/unused', '-c', _WORKER])
        data = json.dumps(dict(ir=ir, selection=selection, task_input=task_input, catalog=catalog)).encode()
        with tempfile.TemporaryFile() as output:
            completed = subprocess.run(command, input=data, stdout=output, stderr=subprocess.DEVNULL, timeout=30)
            if completed.returncode:
                raise ValueError('Isolated planner compilation failed (status %d)' % completed.returncode)
            output.seek(0)
            reply = json.load(output)
    if 'problems' in reply:
        raise CompileError(reply['problems'])
    return reply['compiled']
