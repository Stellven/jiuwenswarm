"""Seal a bounded Factory source CC into a standard Bluezone Lab source bundle."""

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from . import engine_experiment as worker, lab_build
from .release import canonical, digest_of
from .source_workbench import replacement_text


CC_SCHEMA = 'factory.engine-source-cc/1'
RECEIPT_SCHEMA = 'factory.engine-source-candidate/1'
BUNDLE_FILE = 'source.tar'
CONFIG_FILE = 'worker-config.json'
RECEIPT_FILE = 'source-candidate.json'
MAX_EDITS = 4
MAX_EDIT_BYTES = 4096
MAX_SOURCE_BYTES = 512 * 1024
SOURCE_PATH = re.compile(
    r'(?:common|src|ggml/src|tools/server)/(?:[a-zA-Z0-9_-]+/)*'
    r'[a-zA-Z0-9_.-]+\.(?:c|cc|cpp|cu|cuh|h|hpp)'
)
# Agent edits are limited to ordinary inference code. Builds and measurements
# also run inside the Bluezone worker sandbox, which enforces runtime isolation.
CAPABILITY = re.compile(
    r'\b(?:system|popen|pclose|exec[lv][a-z]*|posix_spawn[a-z_]*|fork|vfork|syscall|dlopen|dlsym|'
    r'asm|__asm__?|socket|socketpair|connect|bind|listen|accept4?|send(?:to|msg)?|recv(?:from|msg)?|'
    r'getaddrinfo|gethostbyname|curl_[a-z_]+|fopen|freopen|fdopen|fclose|open(?:at|64|at64)?|'
    r'creat|unlink(?:at)?|rename(?:at2?)?|mkdir(?:at)?|rmdir|opendir|readdir|scandir|'
    r'fread|fwrite|fgets|fputs|fprintf|fscanf|tmpfile|mkstemp|mkdtemp|'
    r'ioctl|mknod|mount|unshare|setns|ptrace|process_vm_[a-z_]+|'
    r'ifstream|ofstream|fstream|filebuf|filesystem|File|CreateFile[AW]?|ShellExecute[AW]?|'
    r'getenv|setenv|putenv|environ|wsl|cmd\.exe|powershell|bash)\b'
)
DIRECTIVE = re.compile(r'(?m)^[ \t]*(?:#|%:|\?\?=)')
CONTROL_BYTE = re.compile(rb'[\x00-\x08\x0b-\x1f\x7f]')


def _source_path(path):
    if not isinstance(path, str) or len(path) > 240 or not SOURCE_PATH.fullmatch(path):
        raise ValueError('Source CC path must name a tracked C++ inference source file')
    return path


def _text(value, *, nonempty):
    if not isinstance(value, str) or len(value) > MAX_EDIT_BYTES:
        raise ValueError('Source CC literal exceeds its text limit')
    try:
        raw = value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError('Source CC literals must be UTF-8') from exc
    if len(raw) > MAX_EDIT_BYTES or (nonempty and not raw.strip()) or CONTROL_BYTE.search(raw):
        raise ValueError('Source CC literals must be bounded UTF-8 source text')
    if (DIRECTIVE.search(value) or re.search(r'#|%:|\?\?=|\\[ \t]*\n|\?\?/', value)):
        raise ValueError('Source CC literals cannot contain preprocessor directives or line splices')
    return raw


def _validate_cc(cc):
    if (not isinstance(cc, dict) or cc.keys() - {'cuda_target', 'optimization'} != {'schema', 'parent_head_tree', 'edits'}
            or cc['schema'] != CC_SCHEMA or not worker.valid_digest(cc['parent_head_tree'], lab_build.COMMIT)
            or not isinstance(cc['edits'], list) or not 1 <= len(cc['edits']) <= MAX_EDITS):
        raise ValueError('Invalid bounded engine source CC')
    if 'optimization' in cc:
        from .engine_width import edits
        expected = edits(cc['optimization'])
        actual = [{k: v for k, v in edit.items() if k != 'before_sha256'} for edit in cc['edits']]
        if 'cuda_target' in cc or actual != expected:
            raise ValueError('Unexpected edits in the qualified optimization')
    if 'cuda_target' in cc:
        from .engine_cuda_op_probe import OP
        target = cc['cuda_target']
        if (not isinstance(target, dict) or set(target) != {'op', 'shape'}
                or not isinstance(target['op'], str) or not OP.fullmatch(target['op'])
                or not isinstance(target['shape'], list) or len(target['shape']) != 4
                or any(type(n) is not int or not 1 <= n < 2**40 for n in target['shape'])
                or len(cc['edits']) != 1):
            raise ValueError('Invalid CUDA source target')
    paths = set()
    for edit in cc['edits']:
        if not isinstance(edit, dict) or edit.keys() != {'path', 'before_sha256', 'before', 'after'}:
            raise ValueError('Source CC edits require exact path, file SHA-256 and before/after literals')
        path = _source_path(edit['path'])
        if path in paths or not worker.valid_digest(edit['before_sha256']):
            raise ValueError('Source CC edit paths must be unique and pinned by SHA-256')
        paths.add(path)
        before = _text(edit['before'], nonempty=True)
        after = _text(edit['after'], nonempty=False)
        if before == after or CAPABILITY.search(edit['after']):
            raise ValueError('Source CC must change inference code within its capability scope')


def _parent_config(path, pin):
    path = Path(path)
    raw = path.read_bytes()
    if not worker.valid_digest(pin) or sha256(raw).hexdigest() != pin:
        raise ValueError('Source CC parent worker configuration differs from its enrollment pin')
    metadata = worker.object_json(raw)
    config = worker.load_config(path, {
        'config_sha256': pin,
        'case_id': metadata.get('case_id'),
        'factory_id': metadata.get('factory_id'),
    })
    return config


def _git(repo, *args, data=None):
    # The operator's git config, hooks, filters and remote helpers do not take
    # part in CC admission. The isolated index never checks out a working tree.
    env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'WINDIR') if name in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='', LC_ALL='C')
    completed = subprocess.run(
        ['git', '-C', str(repo), *args], input=data, capture_output=True, env=env, timeout=120,
        **({'stdin': subprocess.DEVNULL} if data is None else {}),
    )
    if completed.returncode != 0:
        raise ValueError(f'Unable to verify engine source with git {args[0]}')
    return completed.stdout


@contextmanager
def _parent_source(config):
    parent = Path(config['bundle'])
    worker.verify_inputs(config, ('bundle',))
    with TemporaryDirectory(prefix='engine-source-parent-') as scratch:
        root = Path(scratch)
        files = root / 'bundle'
        files.mkdir()
        with tarfile.open(parent) as archive:
            members = archive.getmembers()
            if (len({member.name for member in members}) != len(members)
                    or any(not member.isfile() or not lab_build.NAME.fullmatch(member.name) for member in members)):
                raise ValueError('Source CC parent bundle must contain unique regular Lab bundle members')
        manifest = lab_build._unpack(parent, files)
        worker.verify_inputs(config, ('bundle',))
        source = manifest['source']
        if source['head_tree'] != config['head_tree']:
            raise ValueError('Source CC parent bundle and enrolled source tree differ')
        base = source['base_commit']
        shipped = source.get('base_bundle')
        if not shipped:
            raise ValueError('Source CC requires a parent bundle with its Git base shipped for offline admission')
        for spec in (source, *manifest['deps']):
            for key in ('patch', 'base_bundle'):
                if key in spec:
                    item = spec[key]
                    if (files / item['name']).stat().st_size != item['size']:
                        raise ValueError('Lab source member size differs from its parent manifest')
        repo = root / 'git'
        repo.mkdir()
        _git(repo, 'init', '--bare', '--template=')
        refs = _git(repo, 'bundle', 'unbundle', str(files / shipped['name'])).splitlines()
        if f'{base} {shipped["ref"]}'.encode() not in refs:
            raise ValueError('The shipped source bundle differs from its base commit pin')
        _git(repo, 'read-tree', base)
        patch = files / source['patch']['name']
        if patch.stat().st_size:
            _git(repo, 'apply', '--cached', '--whitespace=nowarn', str(patch))
        tree = _git(repo, 'write-tree').decode().strip()
        if tree != source['head_tree']:
            raise ValueError('The shipped source does not reconstruct its enrolled Git tree')
        yield repo, manifest, files


def _read_file(repo, tree, name):
    entry = f'{tree}:{name}'
    rows = _git(repo, 'ls-tree', '-z', tree, '--', name).split(b'\0')
    if len(rows) != 2:
        raise ValueError('Source CC path must be present in the parent tree')
    meta, path = rows[0].split(b'\t', 1)
    if not meta.startswith(b'100644 blob ') or path != name.encode():
        raise ValueError('Source CC path must be a tracked regular non-executable source file')
    if int(_git(repo, 'cat-file', '-s', entry)) > MAX_SOURCE_BYTES:
        raise ValueError('Source CC file exceeds its read limit')
    raw = _git(repo, 'cat-file', 'blob', entry)
    if CONTROL_BYTE.search(raw):
        raise ValueError('Source CC file must contain UTF-8 text')
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError('Source CC file must contain UTF-8 text') from exc
    return raw


def source_context(parent_config_path, path, *, parent_config_sha256):
    """Return text and pins from an operator-selected path in the enrolled parent."""
    path = _source_path(path)
    config = _parent_config(parent_config_path, parent_config_sha256)
    with _parent_source(config) as (repo, _, _):
        raw = _read_file(repo, config['head_tree'], path)
    return dict(path=path, before_sha256=sha256(raw).hexdigest(), content=raw.decode('utf-8'),
                parent_head_tree=config['head_tree'])


def _line_span(raw, offset, end):
    start = raw.rfind(b'\n', 0, offset) + 1
    stop = raw.find(b'\n', end)
    return raw[start:len(raw) if stop < 0 else stop]


def _apply_edit(repo, parent_tree, edit, branch=None):
    path = edit['path']
    raw = _read_file(repo, parent_tree, path)
    if sha256(raw).hexdigest() != edit['before_sha256']:
        raise ValueError(f'Source CC parent file differs from its SHA-256 pin: {path}')
    before = edit['before'].encode('utf-8')
    after = edit['after'].encode('utf-8')
    index = raw.find(before)
    if index < 0 or raw.find(before, index + 1) >= 0:
        raise ValueError(f'Source CC before literal must occur exactly once: {path}')
    changed = replacement_text(raw.decode('utf-8'), [
        {'old': edit['before'], 'new': edit['after']},
    ]).encode('utf-8')
    if len(changed) > MAX_SOURCE_BYTES:
        raise ValueError(f'Source CC file exceeds its write limit: {path}')
    original_lines = _line_span(raw, index, index + len(before)).decode()
    changed_lines = _line_span(changed, index, index + len(after)).decode()
    line_start = raw.rfind(b'\n', 0, index) + 1
    preceding = raw[raw.rfind(b'\n', 0, max(0, line_start - 1)) + 1:max(0, line_start - 1)]
    if (preceding.rstrip().endswith((b'\\', b'??/'))
            or DIRECTIVE.search(original_lines) or DIRECTIVE.search(changed_lines)
            or any(CAPABILITY.search(line) for line in changed_lines.splitlines()
                   if line not in original_lines.splitlines())):
        raise ValueError(f'Source CC would modify a directive or a capability-bearing line: {path}')
    if branch:
        from .engine_cuda_branch import instrument
        changed = instrument(raw.decode(), changed.decode(), branch['cc_sha256']).encode()
        if len(changed) > MAX_SOURCE_BYTES:
            raise ValueError('CUDA diagnostic exceeds the source write limit')
    blob = _git(repo, 'hash-object', '-w', '--stdin', data=changed).decode().strip()
    _git(repo, 'update-index', '--cacheinfo', f'100644,{blob},{path}')
    return dict(path=path, before_sha256=edit['before_sha256'], after_sha256=sha256(changed).hexdigest())


def _write_bundle(path, manifest, files):
    (files / 'source.json').write_bytes(canonical(manifest).encode())
    with tarfile.open(path, 'w', format=tarfile.USTAR_FORMAT) as archive:
        for member in sorted(files.iterdir()):
            info = tarfile.TarInfo(member.name)
            info.size = member.stat().st_size
            with member.open('rb') as data:
                archive.addfile(info, data)


def _candidate_location(parent_config_path, parent, directory):
    retained = {Path(parent_config_path).resolve(), *(Path(parent[key]) for key in worker.INPUTS)}
    outputs = {(directory / name).resolve() for name in (BUNDLE_FILE, CONFIG_FILE, RECEIPT_FILE)}
    if retained & outputs:
        raise ValueError('Source candidate outputs overlap enrolled parent inputs')
    retained_directories = (Path(parent['root']) / 'jobs', Path(parent['cache']))
    for name in ('worker', 'cache'):
        path = directory / name
        if path.is_symlink() or any(path.is_relative_to(older) or older.is_relative_to(path)
                                    for older in retained_directories):
            raise ValueError('Source candidate worker storage overlaps its parent worker storage')


def _prepare(parent_config_path, cc, directory, staging, parent_pin):
    _validate_cc(cc)
    parent = _parent_config(parent_config_path, parent_pin)
    _candidate_location(parent_config_path, parent, directory)
    parent_tree = parent['head_tree']
    if cc['parent_head_tree'] != parent_tree:
        raise ValueError('Source CC does not name the enrolled parent tree')
    with _parent_source(parent) as (repo, manifest, files):
        source = manifest['source']
        branch = None
        if 'cuda_target' in cc:
            if 'cuda_op_probe' not in parent or not cc['edits'][0]['path'].endswith('.cu'):
                raise ValueError('Ranked CUDA edits require a native probe and a CUDA dispatcher')
            branch = dict(cc['cuda_target'], cc_sha256=digest_of(cc))
        changes = [_apply_edit(repo, parent_tree, edit, branch) for edit in cc['edits']]
        tree = _git(repo, 'write-tree').decode().strip()
        if tree == parent_tree:
            raise ValueError('Source CC did not produce a new source tree')
        patch = _git(repo, 'diff', '--cached', '--binary', '--full-index', '--no-renames',
                     '--no-ext-diff', '--no-textconv', source['base_commit'], '--')
        patch_file = files / source['patch']['name']
        # Do not replace a dependency's data if a malformed parent manifest reuses a member name.
        if any(row.get(key, {}).get('name') == patch_file.name
               for row in [source, *manifest['deps']] for key in ('patch', 'base_bundle')
               if row is not source or key != 'patch'):
            raise ValueError('Parent source patch member must be unique')
        patch_file.write_bytes(patch)
        source['patch'].update(sha256=sha256(patch).hexdigest(), size=len(patch))
        source['head_tree'] = tree
        _write_bundle(staging / BUNDLE_FILE, manifest, files)
    bundle_pin = lab_build.sha256_file(staging / BUNDLE_FILE)
    config = {
        **parent, 'head_tree': tree, 'bundle_sha256': bundle_pin, 'bundle': str(directory / BUNDLE_FILE),
        'root': str(directory / 'worker'), 'cache': str(directory / 'cache'),
    }
    # A source candidate may never inherit an approval to reuse its parent executable.
    config.pop('prebuilt_sha256', None)
    if 'optimization' in cc:
        config['optimization'] = cc['optimization']
    if branch:
        config['cuda_branch'] = branch
    config_bytes = canonical(config).encode() + b'\n'
    (staging / CONFIG_FILE).write_bytes(config_bytes)
    return dict(
        schema=RECEIPT_SCHEMA, cc_sha256=digest_of(cc), parent_config_sha256=parent_pin,
        parent_bundle_sha256=parent['bundle_sha256'], parent_head_tree=parent_tree, bundle_sha256=bundle_pin,
        head_tree=tree, config_sha256=sha256(config_bytes).hexdigest(), edits=changes,
    )


def _verify_outputs(directory, expected):
    path = directory / RECEIPT_FILE
    if path.is_symlink() or not path.is_file():
        raise ValueError('Source candidate receipt must be a regular file')
    receipt = worker.object_json(path.read_bytes())
    if receipt != expected:
        raise ValueError('Stored source candidate receipt differs from the exact replay')
    for name, digest in ((BUNDLE_FILE, 'bundle_sha256'), (CONFIG_FILE, 'config_sha256')):
        path = directory / name
        if path.is_symlink() or not path.is_file() or lab_build.sha256_file(path) != receipt[digest]:
            raise ValueError(f'Stored source candidate {name} differs from the exact replay')
    return receipt


def seal_candidate(parent_config_path, source_cc, directory, *, parent_config_sha256):
    """Admit a CC against the enrolled parent and publish its immutable local inputs."""
    directory = Path(directory).resolve()
    worker.private_directory(directory)
    with worker.lock(directory / '.source-candidate.lock'):
        with TemporaryDirectory(prefix='.staging-', dir=directory) as scratch:
            staging = Path(scratch)
            receipt = _prepare(parent_config_path, source_cc, directory, staging, parent_config_sha256)
            if (directory / RECEIPT_FILE).exists():
                return _verify_outputs(directory, receipt)
            for name in (BUNDLE_FILE, CONFIG_FILE):
                path = staging / name
                path.chmod(0o400)
                with path.open('rb') as stream:
                    os.fsync(stream.fileno())
                path.replace(directory / name)
            worker.atomic_json(directory / RECEIPT_FILE, receipt)
            return receipt


def verify_candidate(parent_config_path, source_cc, directory, *, parent_config_sha256):
    """Reconstruct the candidate from independently pinned parent bytes and the exact CC."""
    directory = Path(directory).resolve()
    with TemporaryDirectory(prefix='engine-source-verify-') as scratch:
        receipt = _prepare(parent_config_path, source_cc, directory, Path(scratch), parent_config_sha256)
    return _verify_outputs(directory, receipt)
