"""Opt-in native weight reuse for isolated Bluezone managed waves."""

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time

from . import bluezone_screen as screen
from .bluezone_runtime import verify_libraries
from .gui_wave_isolation import lab_command
from .lab_build import sha256_file

DRIVER = 'bluezone-resident'
# Only the server's common_init_result borrows weights. The library must keep
# its own (temporary) common_model_load for model fitting / metadata queries.
EXPORTS = '{ global: __wrap_llama_*; _Z23common_init_from_params*; _ZN18common_init_resultD*; local: *; };'


def link_driver(slot, app, dest):
    """Run only in the isolated build. Nothing is patched in the original application."""
    obj = slot / 'build/common/CMakeFiles/llama-common.dir/common.cpp.o'
    src = Path(__file__).with_suffix('.cpp')
    if sha256_file(slot / 'build/bin/libllama-common.so.1') != sha256_file(app / 'libllama-common.so.1'):
        raise ValueError('Resident build slot no longer matches the staged library')
    wrapped = ('llama_model_load_from_file', 'llama_model_free', 'llama_init_from_model', 'llama_free')
    libraries = ('libllama-server-impl.so', 'libllama-common.so.1', 'libllama.so.1', 'libggml.so.1',
                 'libggml-base.so.1', 'libggml-cpu.so.1')
    with tempfile.TemporaryDirectory() as tmp:
        symbols = Path(tmp) / 'exports.map'
        symbols.write_text(EXPORTS)
        result = subprocess.run([
            'nice', '-n', '12', 'g++', '-std=c++17', '-O2', '-pthread', '-I', slot / 'src/include',
            '-I', slot / 'src/ggml/include', src, obj, f'-Wl,--version-script={symbols}',
            *(f'-Wl,--wrap={symbol}' for symbol in wrapped), '-Wl,--allow-shlib-undefined',
            '-L', app, *(f'-l:{lib}' for lib in libraries), '-o', dest / DRIVER,
        ], capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise RuntimeError(f'Resident adapter link failed: {result.stderr[-500:]}')
    return dict(driver_sha256=sha256_file(dest / DRIVER), source_sha256=sha256_file(src),
                object_sha256=sha256_file(obj))


def stage_driver(slot, app, dest):
    """Use an empty output directory. Never give the compiler a writable candidate app."""
    from .gui_wave_isolation import lab_python

    dest.mkdir(mode=0o700)
    receipt = lab_python('jiuwenswarm.factory.gui_wave_lab', ('link-resident', slot, app, dest),
                         readonly=(slot, app), writable=(dest,), timeout=150)
    file = dest / DRIVER
    if (file.is_symlink() or not file.is_file() or sha256_file(file) != receipt['driver_sha256']
            or receipt['source_sha256'] != sha256_file(Path(__file__).with_suffix('.cpp'))):
        raise ValueError('Resident launcher differs from the isolated build')
    file.rename(app / DRIVER)
    return receipt


def group_key(candidate):
    # The mask, input GGUF, CUDA directory and lease are fixed for the session pool.
    # Granite caches the speculative batch cap in server-context.cpp. Never change
    # environment variables in-process, even when the argv can change safely.
    runtime = candidate.get('runtime', {})
    _, switches = screen.launch(runtime)
    return (str(candidate['binary']), candidate['executable_sha256'], candidate['resident']['driver_sha256'],
            tuple(sorted(candidate['runtime_libraries'].items())), tuple(sorted(switches.items())),
            runtime.get('speculation', {}).get('mode'))


def _read(stream, timeout, limit):
    deadline = time.monotonic() + timeout
    data = bytearray()
    while len(data) < limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise RuntimeError('Resident worker timed out')
        block = os.read(stream.fileno(), min(limit - len(data), 65536))
        if not block:
            raise RuntimeError('Resident worker ended without a receipt')
        data.extend(block)
        if b'\n' in block:
            if not data.endswith(b'\n') or data.count(b'\n') != 1:
                raise ValueError('Unexpected resident protocol message')
            return json.loads(data)
    raise ValueError('Oversize resident receipt')


def _close(process):
    if process is None:
        return
    try:
        process.stdin.close()
        code = process.wait(timeout=8)
        if code:
            detail = process.stderr.read(4096).decode(errors='replace')[-420:] if process.stderr else ''
            raise RuntimeError(f'Resident worker exit={code} {detail}')
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        if process.stderr:
            process.stderr.close()


def validate_visit(receipt, visit):
    if not isinstance(receipt, dict):
        raise ValueError('Missing resident lifecycle receipt')
    ms = receipt.get('load_ms')
    if (any(type(receipt.get(k)) is not int for k in ('loads', 'contexts', 'resets'))
            or receipt['loads'] != 1 or receipt['contexts'] != visit or receipt['resets'] != visit
            or type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0 or (ms > 0) != (visit == 1)):
        raise ValueError('Resident weights or context lifecycle disagrees with this visit')


def verified_residency(candidate, row, *, screened):
    """Require a pinned driver and a new, released context for each paired visit."""
    pin = candidate.get('resident')
    driver = pin.get('driver_sha256') if isinstance(pin, dict) else None
    if not isinstance(driver, str) or not re.fullmatch('[0-9a-f]{64}', driver):
        return False
    seen = set()
    stages = (screen.SCREEN, 'tier1', 'tier2') if screened else ('tier1', 'tier2')
    for stage in stages:
        for sample in row['gpu_results'].get(stage, ()):
            info = sample.get('resident')
            if not isinstance(info, dict) or info.get('driver_sha256') != driver:
                return False
            session, visit = info.get('session'), info.get('contexts')
            if any(type(i) is not int or i < 1 for i in (session, visit)):
                return False
            try:
                validate_visit(info, visit)
            except ValueError:
                return False
            seen.add((sample['gpu'], session, visit))
    return len(seen) == 2 * len(stages)


def isolated(binary, model, cuda, gpu):
    """One disposable namespace, one GPU, one immutable set of launch-time switches."""
    from . import gui_wave_lab as lab

    driver = binary.parent / DRIVER
    host = '127.0.0.2'
    endpoint = f'http://{host}:{lab.PORT}'
    inputs = dict(model=model, cuda=cuda)
    engine, env = None, None
    try:
        for visit, line in enumerate(sys.stdin, 1):
            request = json.loads(line)
            tier = request['tier']
            if tier not in (screen.SCREEN, 1, 2):
                raise ValueError('Invalid resident tier')
            args, current = lab._server(binary, inputs, gpu, host, request['runtime'])
            if any(not s or '\n' in s or '\r' in s or '\0' in s for s in args):
                raise ValueError('Invalid resident argument')
            if engine is None:
                env = current
                engine = subprocess.Popen([driver, model], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            if current != env:
                raise ValueError('Changing a resident environment requires a new process')
            start = time.monotonic()
            engine.stdin.write(('visit\n' + '\n'.join(args[1:]) + '\n\n').encode())
            engine.stdin.flush()
            lab._ready(engine, endpoint, interval=0.025)
            ready = time.monotonic() - start
            samples = lab._measure_stage(endpoint, tier, tier == screen.SCREEN, record_drafts=True)
            engine.stdin.write(b'finish\n')
            engine.stdin.flush()
            receipt = _read(engine.stdout, 20, 4096)
            validate_visit(receipt, visit)
            receipt['ready_seconds'] = ready
            print(json.dumps(dict(samples=samples, receipt=receipt)), flush=True)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)[-450:]}), flush=True)
        raise
    finally:
        _close(engine)


class _Card:
    """Keep at most one candidate model on this device across the entire wave."""

    def __init__(self):
        self.process = self.key = None
        self.log = None
        self.sessions = self.visit = 0

    def close(self):
        process, self.process, self.key = self.process, None, None
        try:
            _close(process)
        finally:
            if self.log:
                self.log.close()
                self.log = None

    def measure(self, candidate, inputs, gpu, device, tier):
        binary = candidate['binary']
        key = group_key(candidate)
        if key != self.key:
            self.close()
            driver = binary.parent / DRIVER
            verify_libraries(binary, candidate['runtime_libraries'])
            if (driver.is_symlink() or sha256_file(driver) != candidate['resident']['driver_sha256']
                    or sha256_file(binary) != candidate['executable_sha256']):
                raise ValueError('Resident executable differs from its build')
            args = lab_command('jiuwenswarm.factory.gui_wave_lab',
                               ('resident', binary, inputs['model'], inputs['cuda'], gpu),
                               readonly=(binary.parent, inputs['model'], inputs['cuda']),
                               devices=(f'/dev/nvidia{device}', '/dev/nvidiactl', '/dev/nvidia-uvm'))
            self.log = tempfile.TemporaryFile()
            self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.log)
            self.key, self.visit = key, 0
            self.sessions += 1
        try:
            self.visit += 1
            message = dict(tier=tier, runtime=candidate.get('runtime', {}))
            self.process.stdin.write((json.dumps(message) + '\n').encode())
            self.process.stdin.flush()
            try:
                data = _read(self.process.stdout, 2100, 2 << 20)
            finally:
                # A resident driver multiplexes candidates. Keep only this visit's output.
                if self.log and inputs.get('server_log'):
                    self.log.seek(0)
                    try:
                        with inputs['server_log'].open('xb') as output:
                            shutil.copyfileobj(self.log, output)
                    except FileExistsError:
                        if sys.exc_info()[0] is None:
                            raise
                    finally:
                        self.log.seek(0)
                        self.log.truncate()
            if not isinstance(data, dict) or 'error' in data:
                raise RuntimeError(str(data)[-500:])
            receipt = data.get('receipt')
            validate_visit(receipt, self.visit)
            return data['samples'], dict(receipt, session=self.sessions,
                                         driver_sha256=candidate['resident']['driver_sha256'])
        except Exception:
            # A broken session must never contribute another sample.
            try:
                self.close()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            raise


class Sessions:
    def __init__(self, gpus):
        self.cards = {gpu: _Card() for gpu in gpus}

    def order(self, candidates):
        groups = {}
        for candidate in candidates:
            groups.setdefault(group_key(candidate), []).append(candidate)
        # Carry the most recent compatible build straight into the next stage.
        current = next(iter(self.cards.values())).key
        return [*groups.pop(current, []), *(row for group in groups.values() for row in group)]


@contextmanager
def sessions(gpus, enabled):
    from contextlib import ExitStack

    with ExitStack() as stack:
        group = Sessions(gpus) if enabled else None
        if group:
            for card in group.cards.values():
                stack.callback(card.close)
        yield group
