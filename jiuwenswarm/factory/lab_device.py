"""Bounded GPU observations from a command worker, independent of command duration."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading

from .lab_mailbox import REQUEST_ID, now

DEVICE_TTL_S = 20
HEARTBEAT_S = 5
GPU_PROFILES = {'bluezone-sm89', 'spark-gb10'}
GPU_BUSY = object()
_FIELDS = {'gpu_uuid', 'observed_at', 'free_vram_bytes', 'busy', 'lease_owner'}
_UUID = re.compile(r'GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
# Recognize the existing operator-safe preflight output. Compiled workloads pin
# the SHA-256 of the whole benchmark adapter, including its preflight function.
BLUEZONE_LOCK_BUSY = re.compile(rf'native_gpu_not_ready: Bluezone GPU is already reserved \({_UUID.pattern}\)')


def observation_time(device):
    """Validate the public fields before accepting a worker or remote health response."""
    if not isinstance(device, dict) or device.keys() - {'profile', 'available_unified_bytes'} != _FIELDS:
        raise ValueError('Invalid Lab device observation')
    if 'profile' in device and (not isinstance(device['profile'], str) or device['profile'] not in GPU_PROFILES):
        raise ValueError('Invalid Lab device observation')
    owner, free, stamp = device['lease_owner'], device['free_vram_bytes'], device['observed_at']
    if 'available_unified_bytes' in device:
        shared = device['available_unified_bytes']
        if (device.get('profile') != 'spark-gb10' or free is not None
                or type(shared) is not int or not 0 <= shared < 2**63):
            raise ValueError('Invalid Lab unified-memory observation')
    if (not isinstance(device['gpu_uuid'], str) or not _UUID.fullmatch(device['gpu_uuid'])
            or type(device['busy']) is not bool
            or (owner is not None and (not isinstance(owner, str) or not REQUEST_ID.fullmatch(owner)
                                       or not device['busy']))
            or (free is not None and (type(free) is not int or not 0 <= free < 2**63))
            or not isinstance(stamp, str)
            or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)', stamp)):
        raise ValueError('Invalid Lab device observation')
    return datetime.fromisoformat(stamp.replace('Z', '+00:00'))


def _query(field, uuid):
    select = ['--id', uuid] if uuid else []
    return subprocess.check_output(
        ['nvidia-smi', *select, field, '--format=csv,noheader,nounits'],
        text=True, stderr=subprocess.DEVNULL, timeout=2,
    ).strip()


def _gb10_available(uuid, meminfo=Path('/proc/meminfo')):
    """Read the OS estimate only for verified GB10 unified memory."""
    try:
        if _query('--query-gpu=name', uuid) != 'NVIDIA GB10':
            return None
        match = re.search(r'^MemAvailable:\s+([0-9]+) kB$', meminfo.read_text(), re.MULTILINE)
        if match and 0 <= (available := int(match[1]) << 10) < 2**63:
            return available
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def memory_headroom(device):
    """Device bytes, or the GB10 shared-memory estimate when reported."""
    free = device.get('free_vram_bytes')
    return free if free is not None else device.get('available_unified_bytes')


def sample(profile, owner):
    """Accept exactly one physical GPU, pinned by the operator on multi-GPU hosts."""
    stamp = now()
    pin = os.environ.get('FACTORY_LAB_NATIVE_GPU_DEVICE')
    if pin is not None and not _UUID.fullmatch(pin):
        return None
    # Spark's container adapter exposes all GPUs. Only Bluezone pins the runtime
    # and holds the same physical lease when a host has more than one device.
    selected = pin if profile == 'bluezone-sm89' else None
    rows = _query('--query-gpu=uuid,memory.free,utilization.gpu', selected).splitlines()
    if len(rows) != 1:
        return None
    uuid, free, utilization = (field.strip() for field in rows[0].split(','))
    if not _UUID.fullmatch(uuid) or (pin and uuid != pin):
        return None
    free_bytes = None if free in {'N/A', '[N/A]'} else int(free) << 20
    if free_bytes is not None and not 0 <= free_bytes < 2**63:
        return None
    busy = bool(owner or utilization != '0' or _query('--query-compute-apps=pid', uuid))
    if not busy and (profile == 'bluezone-sm89' or os.environ.get('FACTORY_GPU_LOCK_DIR')):
        from .gui_wave_isolation import gpu_locks
        try:
            with gpu_locks([uuid]):
                pass
        except (ValueError, RuntimeError) as exc:
            if not isinstance(exc.__cause__, BlockingIOError):
                return None
            busy = True
    result = dict(gpu_uuid=uuid, observed_at=stamp, free_vram_bytes=free_bytes, busy=busy, lease_owner=owner)
    if profile == 'spark-gb10' and free_bytes is None:
        if (available := _gb10_available(uuid)) is not None:
            result['available_unified_bytes'] = available
    return result


_PAIRED_VERIFICATION_EXTENSION = 'factory.activation-parity-prefix'


def _is_compiled_delivery(package):
    if not isinstance(package, dict):
        return False
    origin = package.get('origin')
    if isinstance(origin, dict) and origin.get('v2_request_id'):
        return True
    lab_task = package.get('lab_task')
    task_extensions = lab_task.get('extensions') if isinstance(lab_task, dict) else None
    return isinstance(task_extensions, dict) and 'factory.lab-package-v2' in task_extensions


def is_bluezone_report_only_import(package):
    """Return True only for direct Bluezone IFBench evidence-bundle imports that need no GPU."""
    if not isinstance(package, dict):
        return False
    contract = package.get('contract')
    document = contract.get('document') if isinstance(contract, dict) else None
    extensions = document.get('extensions') if isinstance(document, dict) else None
    if not isinstance(extensions, dict):
        return False
    if _PAIRED_VERIFICATION_EXTENSION in extensions:
        return False
    if extensions.get('factory.sol-execbench') is not None:
        return False
    if _is_compiled_delivery(package):
        return False
    lab_task = package.get('lab_task')
    task_extensions = lab_task.get('extensions') if isinstance(lab_task, dict) else None
    if isinstance(task_extensions, dict) and 'factory.kernel-profile' in task_extensions:
        return False
    release = package.get('release')
    release_doc = release.get('document') if isinstance(release, dict) else None
    engine = release_doc.get('engine') if isinstance(release_doc, dict) else None
    requires = engine.get('requires') if isinstance(engine, dict) else None
    if isinstance(requires, dict) and requires.get('native_cuda_series') is not None:
        return False
    ifbench = extensions.get('factory.ifbench')
    if not isinstance(ifbench, dict):
        return False
    if ifbench.get('config') or ifbench.get('profile_set'):
        return False
    bundle = ifbench.get('bundle')
    return isinstance(bundle, str) and bool(bundle.strip())


def _dispatch_body(profile, thread, package=None):
    body = next((m['body'] for m in thread['messages'] if m['type'] == 'request'), {})
    # Direct mailbox deliveries have no Manager assignment. Use the same
    # physical pin as the native child for both readiness and the final lease,
    # except for verified report-only IFBench evidence imports that need no GPU.
    if profile == 'bluezone-sm89' and 'dispatch_gpu_uuid' not in body and 'dispatch_min_free_vram_bytes' not in body:
        if is_bluezone_report_only_import(package):
            return body
        if device := os.environ.get('FACTORY_LAB_NATIVE_GPU_DEVICE'):
            return dict(body, dispatch_gpu_uuid=device)
    return body


def dispatch_problem(profile, thread, package=None):
    """Recheck a Manager assignment locally, including after a worker restart."""
    body = _dispatch_body(profile, thread, package)
    if 'dispatch_gpu_uuid' not in body and 'dispatch_min_free_vram_bytes' not in body:
        return None
    assigned = body.get('dispatch_gpu_uuid')
    if profile not in GPU_PROFILES or not isinstance(assigned, str) or not _UUID.fullmatch(assigned):
        return 'Invalid physical GPU assignment'
    minimum = body.get('dispatch_min_free_vram_bytes', 0)
    if 'dispatch_min_free_vram_bytes' in body and (type(minimum) is not int or minimum < 1):
        return 'Invalid GPU memory requirement'
    try:
        device = sample(profile, None)
    except (OSError, subprocess.SubprocessError, ValueError):
        device = None
    if not device or device['gpu_uuid'] != assigned:
        return 'Assigned physical GPU is unavailable on this worker'
    if device['busy']:
        return GPU_BUSY  # Another job may temporarily occupy the requested memory.
    if minimum and (memory_headroom(device) or 0) < minimum:
        return 'Assigned GPU has insufficient or unknown free memory'
    return None


@contextmanager
def command_lease(profile, thread, package=None):
    """Reserve a queued command's GPU before launch. Bluezone's adapter reuses this lock."""
    assigned = _dispatch_body(profile, thread, package).get('dispatch_gpu_uuid')
    if not assigned or (profile == 'spark-gb10' and not os.environ.get('FACTORY_GPU_LOCK_DIR')):
        yield None, {}
        return
    from .gui_wave_isolation import GpuLeaseBusy, gpu_locks
    with ExitStack() as stack:
        try:
            fd, = stack.enter_context(gpu_locks([assigned]))
        except GpuLeaseBusy:
            yield GPU_BUSY, {}
            return
        except (ValueError, RuntimeError):
            yield 'Assigned GPU lock is unavailable', {}
            return
        yield None, {'bluezone_fd': fd} if profile == 'bluezone-sm89' else {}


@contextmanager
def device_heartbeat(agent):
    """Sample during long commands too. Only a successful poll may advertise an idle worker."""
    from .lab_http import RemoteError

    changed = threading.Event()
    stopped = threading.Event()
    paused = object()
    owner = paused

    def observe(request_id=paused):
        nonlocal owner
        owner = request_id
        changed.set()

    def publish():
        while not stopped.is_set():
            changed.wait(HEARTBEAT_S if isinstance(owner, str) else None)
            changed.clear()
            if stopped.is_set():
                return
            lease = owner
            if lease is paused:
                continue
            try:
                device = sample(agent.profile, lease)
                if device and lease == owner and not stopped.is_set():
                    agent.mailbox.publish_device(dict(device, profile=agent.profile))
            except RemoteError as exc:
                if exc.status in {403, 404, 405, 501}:
                    return  # Older mailboxes and Manager gateways do not accept device reports.
            except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError):
                # A probe failure or unreachable mailbox must let the old reading expire.
                continue

    thread = threading.Thread(target=publish, name='lab-device', daemon=True)
    thread.start()
    try:
        yield observe
    finally:
        stopped.set()
        changed.set()
        thread.join(timeout=1)
