"""Opt-in, in-process CPU sampling for the private Linux engine worker."""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
from tempfile import TemporaryDirectory
from typing import NamedTuple


SCHEMA = 'ai4r-cpu-samples-v1'
NATIVE_SOURCE = Path(__file__).with_name('native') / 'engine_cpu_sampler.c'
PHASES = ('time_to_first_token', 'token_stream')
_HEADER = struct.Struct('<8sII')
_SAMPLE = struct.Struct('<QQII')
_MAX_SAMPLES = 262_144
_MAX_MAPS = 1024 * 1024
_MAX_ADDRESSES = 32_768
_MIN_MEASURED_SAMPLES = 12
_MODULE = re.compile(r'[A-Za-z0-9_+.-]{1,108}\Z')
_SOURCE_PART = re.compile(r'[A-Za-z0-9_+-][A-Za-z0-9_.+-]{0,99}\Z')
_WORKLOAD = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}\Z')
_SYMBOL_CONTROLS = re.compile(r'[\x00-\x1f\x7f-\x9f]')


class _Window(NamedTuple):
    workload: str
    repeat: int
    start_ns: int
    first_token_ns: int
    end_ns: int


class _Site(NamedTuple):
    module: str
    function: str | None = None
    file: str | None = None
    line: int | None = None


class _Mapping(NamedTuple):
    start: int
    end: int
    bias: int
    path: Path


@dataclass(frozen=True)
class _Snapshot:
    timestamp_ns: int
    mappings: tuple[_Mapping, ...]
    starts: tuple[int, ...]

    def lookup(self, pc):
        index = bisect_right(self.starts, pc) - 1
        if index >= 0 and pc < self.mappings[index].end:
            return self.mappings[index]
        return None


def compile_cpu_profiler(directory: Path) -> Path:
    """Compile the one bundled sampler into an operator-owned private directory."""
    directory = directory.resolve(strict=True)
    target = directory / 'engine_cpu_sampler.so'
    with TemporaryDirectory(dir=directory) as staging:
        result = Path(staging) / target.name
        subprocess.run(
            ['/usr/bin/cc', '-O2', '-shared', '-fPIC', '-o', str(result),
             str(NATIVE_SOURCE.resolve(strict=True)), '-ldl', '-pthread', '-lrt'],
            env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}, stdin=subprocess.DEVNULL,
            capture_output=True, check=True, timeout=45,
        )
        result.replace(target)
    return target


def cpu_profiler_env(library: Path, base: Path) -> dict[str, str]:
    """Opt in only the engine child to files in its private mount namespace."""
    if not library.is_absolute() or library.name != 'engine_cpu_sampler.so' or not base.is_absolute():
        raise ValueError('CPU sampling requires absolute private library and output paths')
    if any(character.isspace() for character in str(library)) or ':' in str(library):
        raise ValueError('CPU sampling preload path contains a loader delimiter')
    return {'LD_PRELOAD': str(library), 'AI4R_CPU_PROFILE': str(base)}


def _read_regular(path, maximum):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ValueError('CPU profile input is not a bounded regular file')
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError('CPU profile input exceeds its byte limit')
    return raw


def _snapshots(raw):
    snapshots = []
    timestamp, mappings = None, []
    for line in raw.decode('utf-8', errors='replace').splitlines():
        if line.startswith('snapshot '):
            timestamp, mappings = int(line[9:]), []
        elif line == 'end' and timestamp is not None:
            ordered = tuple(sorted(mappings))
            if ordered and (not snapshots or timestamp > snapshots[-1].timestamp_ns):
                snapshots.append(_Snapshot(timestamp, ordered, tuple(row.start for row in ordered)))
            timestamp = None
        elif timestamp is not None:
            start, end, bias, path = line.split(maxsplit=3)
            start, end, bias = (int(value, 16) for value in (start, end, bias))
            if not 0 <= bias <= start < end < 2**64 or not path.startswith('/'):
                raise ValueError('Invalid executable range in CPU profile')
            mappings.append(_Mapping(start, end, bias, Path(path)))
    return snapshots


def _windows(windows):
    ordered = sorted((_Window(*row) for row in windows), key=lambda row: row.start_ns)
    previous_end, identities = 0, set()
    for row in ordered:
        identity = (row.workload, row.repeat)
        if (not isinstance(row.workload, str) or not _WORKLOAD.fullmatch(row.workload)
                or type(row.repeat) is not int or row.repeat < 0 or identity in identities
                or any(type(time) is not int for time in row[2:])
                or not previous_end <= row.start_ns < row.first_token_ns <= row.end_ns < 2**64):
            raise ValueError('Invalid or overlapping CPU sample workload windows')
        identities.add(identity)
        previous_end = row.end_ns
    return ordered


def _is_private_image(image, app):
    # Only the admitted executable and libraries alongside it contribute
    # source hints. External libraries remain visible by basename.
    if image.parent != app or (image.name != 'llama-server' and not re.fullmatch(
            r'[A-Za-z0-9_+.-]+\.so(?:\.[A-Za-z0-9_+.-]+)?', image.name)):
        return False
    if not image.is_file() or image.is_symlink():
        return False
    with image.open('rb') as stream:
        return stream.read(4) == b'\x7fELF'


def _location(location):
    match = re.fullmatch(r'(.*):([0-9]+)(?: \(discriminator [0-9]+\))?', location)
    if match is None or not 0 < int(match[2]) < 10_000_000:
        return None, None
    parts = tuple(part for part in Path(match[1]).parts if _SOURCE_PART.fullmatch(part))
    if not parts or '?' in match[1]:
        return None, None
    # Keep project-relative suffixes without disclosing private build paths.
    for anchor in ('ggml', 'common', 'tools', 'examples', 'src', 'include', 'vendor', 'native'):
        if anchor in parts[:-1]:
            parts = parts[parts.index(anchor):]
            break
    else:
        parts = parts[-1:]
    suffix = '/'.join(parts)
    return (suffix, int(match[2])) if len(suffix) <= 220 else (None, None)


def _symbols(counts, app):
    groups = defaultdict(list)
    for key, _ in counts.most_common(_MAX_ADDRESSES):
        image, offset = key
        if image is not None and offset is not None:
            groups[image].append(offset)
    symbols = {}
    for image, addresses in groups.items():
        try:
            if not _is_private_image(image, app):
                continue
            listing = subprocess.run(
                ['/usr/bin/addr2line', '-f', '-C', '-e', str(image)],
                input=''.join(f'0x{address:x}\n' for address in addresses),
                encoding='utf-8', errors='replace', capture_output=True,
                env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}, check=True, timeout=8,
            ).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            continue
        if len(listing) != 2 * len(addresses):
            continue
        for index, address in enumerate(addresses):
            name = listing[2 * index]
            if name == '??' or not name or _SYMBOL_CONTROLS.search(name):
                continue
            file, line = _location(listing[2 * index + 1])
            symbols[image, address] = _Site(image.name, name[:160], file, line)
    return symbols


def _group_counts(counts, symbols, interval, limit):
    totals = Counter()
    hottest_lines = defaultdict(Counter)
    for (image, address), count in counts.items():
        module = image.name if image is not None and _MODULE.fullmatch(image.name) else 'unmapped'
        site = symbols.get((image, address), _Site(module))
        key = (site.module, site.function, site.file)
        totals[key] += count
        if site.line is not None:
            hottest_lines[key][site.line] += count
    total = counts.total()
    unresolved = sum(value for key, value in totals.items() if key[1] is None)
    hotspots = []
    for key, count in sorted(totals.items(), key=lambda item: (
            -item[1], *(part or '' for part in item[0])))[:limit]:
        module, function, file = key
        lines = hottest_lines.get(key)
        line = min(lines, key=lambda value: (-lines[value], value)) if lines else None
        hotspots.append(dict(
            module=module, function=function, file=file, line=line,
            samples=count, share=round(count / total, 6), estimated_cpu_ms=round(count * interval / 1000, 3),
        ))
    return dict(sample_count=total, unresolved_count=unresolved, hotspots=hotspots)


def _sample_windows(raw, ordered, snapshots):
    starts = [row.start_ns for row in ordered]
    snapshot_times = [snapshot.timestamp_ns for snapshot in snapshots]
    windows = defaultdict(Counter)
    threads = set()
    missed_ticks = 0
    for timestamp, pc, tid, overruns in _SAMPLE.iter_unpack(raw):
        index = bisect_right(starts, timestamp) - 1
        if index < 0 or timestamp >= ordered[index].end_ns:
            continue
        row = ordered[index]
        phase = PHASES[timestamp >= row.first_token_ns]
        snapshot_index = bisect_right(snapshot_times, timestamp) - 1
        mapping = snapshots[snapshot_index].lookup(pc) if snapshot_index >= 0 else None
        key = (mapping.path, pc - mapping.bias) if mapping else (None, None)
        windows[row.workload, row.repeat, phase][key] += 1
        threads.add(tid)
        missed_ticks += overruns
    return windows, threads, missed_ticks


def summarize_cpu_profile(base: Path, windows, binary_directory: Path) -> dict:
    """Attribute leaf CPU samples to serial workload time windows and pinned images.

    Each window is (workload_id, repeat_index, start_ns, first_token_ns, end_ns)
    from the worker's CLOCK_MONOTONIC clock. Unsymbolized samples stay in every
    denominator. The estimate describes CPU execution and excludes GPU execution.
    """
    ordered = _windows(windows)
    try:
        raw = _read_regular(Path(f'{base}.samples'), _HEADER.size + _MAX_SAMPLES * _SAMPLE.size)
        maps = _read_regular(Path(f'{base}.maps'), _MAX_MAPS)
        magic, interval, limit = _HEADER.unpack_from(raw)
        records = raw[_HEADER.size:]
        if (magic != b'AI4RCPU1' or not 1000 <= interval <= 100_000 or limit != _MAX_SAMPLES
                or len(records) % _SAMPLE.size):
            raise ValueError('Invalid CPU sample file')
        snapshots = _snapshots(maps)
    except (OSError, ValueError, struct.error):
        return dict(schema=SCHEMA, status='unavailable', window_sample_count=0, hotspots=[], workloads={},
                    reason='The private engine did not produce a usable CPU sample trace.')

    observed, threads, missed_ticks = _sample_windows(records, ordered, snapshots)
    frequency = Counter()
    by_phase = defaultdict(Counter)
    for (workload, _repeat, phase), counts in observed.items():
        frequency.update(counts)
        by_phase[workload, phase].update(counts)
    app = binary_directory.resolve(strict=True)
    symbols = _symbols(frequency, app)
    aggregate = _group_counts(frequency, symbols, interval, 12)
    workloads = {}
    for row in ordered:
        output = workloads.setdefault(row.workload, dict(repeats=0, observed_repeats=0, repetitions=[]))
        counts = {phase: observed[row.workload, row.repeat, phase].total() for phase in PHASES}
        output['repeats'] += 1
        output['observed_repeats'] += any(counts.values())
        output['repetitions'].append(dict(index=row.repeat, phase_sample_counts=counts))
    for name, workload in workloads.items():
        workload['phases'] = {
            phase: _group_counts(by_phase[name, phase], symbols, interval, 4) for phase in PHASES
        }
    sample_count = aggregate['sample_count']
    symbolized = sample_count - aggregate['unresolved_count']
    saturated = len(records) // _SAMPLE.size >= limit
    status = 'measured' if symbolized >= _MIN_MEASURED_SAMPLES and not saturated else 'insufficient'
    return dict(
        schema=SCHEMA, status=status, method='linux-thread-cpu-clock-pc',
        interval_us=interval, window_sample_count=sample_count, resolved_count=symbolized,
        unresolved_count=aggregate['unresolved_count'], dropped_timer_ticks=missed_ticks,
        sampled_thread_count=len(threads), saturated=saturated, hotspots=aggregate['hotspots'], workloads=workloads,
    )
