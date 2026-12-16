"""Build admitted Bluezone sources and measure them under a paired Lab lease."""
from pathlib import Path
import re
import shutil
import subprocess

from . import bluezone_resident, bluezone_runtime, bluezone_screen, fresh_bluezone, gui_wave_lab, lab_build
from .gui_wave_isolation import lab_python
from .redact import sanitize


def _deliveries(deliveries, handoff):
    for row, delivery in zip(deliveries, handoff['deliveries'], strict=True):
        if (not lab_build.NAME.fullmatch(row['id']) or row['id'] != delivery['combo_id']
                or row['bundle_sha256'] != delivery['bundle_sha256']
                or any(row['source'][key] != delivery['source'][key] for key in ('base_commit', 'head_tree'))):
            raise ValueError('Bluezone build delivery differs from the wave handoff')
        yield row, delivery


def _stage_build(row, builds, warm_cache, cuda, mode, compiled, *, resident=False):
    """Only an admitted, identical source can share a staged read-only application."""
    key = row['source']['base_commit'], row['source']['head_tree']
    if mode == 'managed' and key in compiled:
        owner, original = compiled[key]
        build = dict(original, reused_from=owner)
    else:
        owner = row['id']
        cache = builds / f'.{owner}'
        cache.mkdir(mode=0o700)
        build = lab_python(
            'jiuwenswarm.factory.gui_wave_lab',
            ('build', row['bundle'], warm_cache, cuda, *([mode] if mode else [])),
            readonly=(row['bundle'], cuda), writable=(warm_cache,), timeout=7200,
        )
        built_app = Path(build['app']).resolve(strict=True)
        if not built_app.is_relative_to(warm_cache.resolve()):
            raise ValueError('Isolated build returned an invalid app directory')
        staged_app = cache / 'app'
        shutil.copytree(built_app, staged_app)
        build['app'] = str(staged_app)
        if resident and mode == 'managed':
            if not re.fullmatch('[a-f0-9]{20}', build.get('slot', '')):
                raise ValueError('Invalid resident build slot')
            slot = (warm_cache / 'slots' / build['slot']).resolve(strict=True)
            if slot != warm_cache.resolve() / 'slots' / build['slot']:
                raise ValueError('Resident build slot outside isolated cache')
            build['resident'] = bluezone_resident.stage_driver(slot, staged_app, cache / 'driver')
    binary = _verified_binary(builds, owner, row, build)
    if mode == 'managed':
        compiled.setdefault(key, (owner, dict(build)))
    return build, binary


def _unique_launches(contenders):
    """Keep the first equivalent launch and retain the other delivery IDs for audit."""
    owners, unique, duplicates = {}, [], []
    for candidate in contenders:
        key = bluezone_screen.delivery_key(candidate)
        if key in owners:
            duplicates.append(dict(id=candidate['id'], status='duplicate_runtime', duplicate_of=owners[key],
                                   stage1_ok=None, parity=None, gpu_results={}))
        else:
            owners[key] = candidate['id']
            unique.append(candidate)
    return unique, duplicates


def _verified_binary(builds, owner, row, build):
    app = builds / f".{owner}" / 'app'
    binary = app / 'llama-server'
    if Path(build['app']) != app or binary.resolve(strict=True) != binary or not binary.is_file():
        raise ValueError('Isolated build returned an invalid executable path')
    if lab_build.sha256_file(binary) != build['executable_sha256']:
        raise ValueError('Isolated build executable differs from its receipt')
    if (build.get('status') != 'succeeded' or build.get('image_built') is not False
            or any(build.get(key) != row['source'][key] for key in ('base_commit', 'head_tree'))):
        raise ValueError('Native build does not match the admitted source')
    return binary


def _contender(row, build, binary, *, managed, resident):
    candidate = dict(row, binary=binary, executable_sha256=build['executable_sha256'])
    if 'measurement_delivery' in row:
        fresh_bluezone.runtime_launch(build['runtime'])
    if managed or 'measurement_delivery' in row:
        bluezone_runtime.verify_libraries(binary, build['runtime_libraries'])
        candidate.update(runtime=build['runtime'], runtime_libraries=build['runtime_libraries'])
    if resident:
        driver = binary.parent / bluezone_resident.DRIVER
        if (driver.is_symlink() or not driver.is_file()
                or lab_build.sha256_file(driver) != build['resident']['driver_sha256']):
            raise ValueError('Resident driver differs from its build receipt')
        candidate['resident'] = build['resident']
    return candidate


def _bind_receipt(row, candidate, build_path):
    row['executable_sha256'] = candidate['executable_sha256']
    if 'measurement_delivery' in row:
        candidate['measurement_delivery'] = dict(row['measurement_delivery'],
                                                 build_sha256=lab_build.sha256_file(build_path))


def restore_contenders(directory, deliveries, handoff):
    """Reopen staged builds for profiling and winner retention, including after replay."""
    from .gui_wave_executor import read_object

    contenders = []
    builds = directory / 'builds'
    resident = handoff.get('resident', False)
    managed = handoff.get('fast_screen', False) or resident
    sources = {}
    for row, delivery in _deliveries(deliveries, handoff):
        key = row['source']['base_commit'], row['source']['head_tree']
        digest = delivery['executable_sha256']
        if digest is None:
            sources[row['id']] = key
            continue
        path = builds / f"{row['id']}.json"
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError('Bluezone build receipt must belong to this wave')
        build = read_object(path)
        if build['executable_sha256'] != digest:
            raise ValueError('Bluezone build executable differs from the wave handoff')
        if 'measurement_delivery' in row and (
                build['delivery'] != sanitize(row['measurement_delivery']) or build['cell'] != list(row['cell'])):
            raise ValueError('Bluezone native build differs from the admitted cell')
        if 'release_scope' in row and build['release_scope'] != sanitize(row['release_scope']):
            raise ValueError('Bluezone native build differs from the release scope')
        if lab_build.sha256_file(row['bundle']) != row['bundle_sha256']:
            raise ValueError('Lab source bundle changed after batch admission')
        owner = build.get('reused_from', row['id'])
        if owner != row['id'] and (not managed or sources.get(owner) != key):
            raise ValueError('Staged application belongs to a different source')
        sources[row['id']] = key
        binary = _verified_binary(builds, owner, row, build)
        if managed and (build['runtime'] != delivery['runtime'] or build.get('resident') != delivery.get('resident')):
            raise ValueError('Bluezone runtime differs from the wave handoff')
        candidate = _contender(row, build, binary, managed=managed, resident=resident)
        _bind_receipt(row, candidate, path)
        contenders.append(candidate)
    return _unique_launches(contenders)[0] if managed else contenders


def run_native(directory, inputs, gpus, deliveries, handoff, *, release=None, fresh=None):
    """Run one native wave synchronously inside the dispatcher's GPU lock context."""
    from .gui_wave_executor import BLUEZONE, read_object, write_json

    measured = fresh is not None
    fast_screen = handoff.get('fast_screen', False)
    resident = handoff.get('resident', False)
    managed = fast_screen or resident
    if managed and (measured or release is not None):
        raise ValueError('Managed runtime options cannot be used for fresh or release qualification')
    mode = 'fresh' if measured else 'managed' if managed else None
    compiled = {}
    cuda = inputs['cuda']
    contenders = []
    failures = []
    head_trees = set()
    builds = directory / 'builds'
    builds.mkdir()
    warm_cache = builds / '.warm-cache'
    warm_cache.mkdir(mode=0o700)
    for row, delivery in _deliveries(deliveries, handoff):
        build_path = builds / f"{row['id']}.json"
        if measured:
            tree = row['source']['head_tree']
            if tree in head_trees:
                failure = {'id': row['id'], 'cell': row['cell'], 'quant': delivery['quant'],
                           'status': 'duplicate_source', 'stage1_ok': False, 'parity': False}
                write_json(build_path, failure)
                failures.append(failure)
                continue
            head_trees.add(tree)
        if lab_build.sha256_file(row['bundle']) != row['bundle_sha256']:
            raise ValueError('Lab source bundle changed after batch admission')
        try:
            build, binary = _stage_build(row, builds, warm_cache, cuda, mode, compiled, resident=resident)
            if managed:
                build['runtime'] = bluezone_screen.merged_runtime(build.get('runtime', {}), delivery['runtime'])
            if measured:
                build.setdefault('runtime', fresh['seed_runtime'])
                build['cell'] = row['cell']
                build['delivery'] = row['measurement_delivery']
            candidate = _contender(row, build, binary, managed=managed, resident=resident)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            failure = {'id': row['id'], 'status': 'build_failed', 'stage1_ok': False, 'parity': False,
                       'error': str(exc)[:600]}
            if measured:
                failure.update(cell=row['cell'], quant=delivery['quant'])
            write_json(build_path, {**failure, 'release_scope': row['release_scope']} if release else failure)
            failures.append(failure)
            continue
        if release:
            build['release_scope'] = row['release_scope']
        write_json(build_path, build)
        _bind_receipt(row, candidate, build_path)
        delivery['executable_sha256'] = candidate['executable_sha256']
        if managed:
            delivery['runtime'] = candidate['runtime']
        if resident:
            delivery['resident'] = candidate['resident']
        contenders.append(candidate)

    duplicates = []
    if managed:
        contenders, duplicates = _unique_launches(contenders)
    write_json(directory / 'wave-handoff.json', handoff)
    board_path = directory / f'{directory.name}-leaderboard.json'

    def leaderboard(results):
        return {'campaign_id': directory.name, 'target': BLUEZONE, 'results': [*results, *duplicates, *failures]}

    options = {}
    if measured:
        options.update(fresh=fresh, checkpoint=lambda rows: write_json(board_path, leaderboard(rows)))
    elif release:
        options['release'] = release
    elif managed:
        options.update(fast_screen=fast_screen, resident=resident)
    results = []
    if contenders or measured:
        results = gui_wave_lab.benchmark(directory, inputs, gpus, contenders, handoff['vram_limit_mib'], **options)
    # A screen can reject the entire wave before either formal tier runs.
    # Retain the actual stock observations without inventing a Tier 1 pair.
    if results and not any(row.get('role') == 'baseline' for row in results):
        lab = directory / 'lab'
        quant = read_object(lab / 'inputs.json')['quant'] if managed else results[0]['quant']
        stock = 'stock-' + quant.lower().replace('_', '-')
        pairs = {}
        if fast_screen:
            screening = read_object(lab / 'screening.json')
            pairs['screen'] = screening['stock']
        if not fast_screen or screening['selected']:
            pairs['tier1'] = read_object(lab / f'{stock}-tier1.json')['results']
        results.append(dict(id=stock, role='baseline', quant=quant,
                            stage1_ok=True if 'tier1' in pairs else None, gpu_results=pairs))
    board = leaderboard(results)
    if release:
        board['scope'] = handoff['scope']
    write_json(board_path, board)
    return board


def qualify_seed(directory, inputs, gpus, handoff, seed):
    from .gui_wave_executor import BLUEZONE, write_json

    rows = gui_wave_lab.benchmark(directory, inputs, gpus, [seed], handoff['vram_limit_mib'],
                                  fresh=handoff['fresh_inputs'])
    board = dict(campaign_id=directory.name, target=BLUEZONE, results=rows)
    write_json(directory / 'wave-handoff.json', handoff)
    write_json(directory / f'{directory.name}-leaderboard.json', board)
    return board
