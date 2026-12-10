"""Offline checks for a host-staged, two-rank Lamport transport experiment."""

import hashlib
import os
from pathlib import Path
import re
import subprocess
import json
import sys



class ValidationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def run_checks(*checks):
    findings = []
    for check, inputs in checks:
        try:
            detail = check(inputs)
        except (ValueError, TypeError, KeyError, OSError, OverflowError) as error:
            status = 'fail'
            # Expected validation errors are fixed messages. Do not echo paths,
            # payloads, source text, or subprocess output into agent receipts.
            detail = error.args[0] if isinstance(error, ValidationError) else 'Invalid or unreadable evidence'
        else:
            status = 'pass'
        findings.append(dict(name=check.__name__, status=status, stage='native CC execution', detail=detail))
    return dict(done=all(row['status'] == 'pass' for row in findings), checks=findings)


def main():
    try:
        packet = json.loads(sys.stdin.buffer.read(32 * 1024 * 1024 + 1))
        outputs = TOOLS[packet['capability']](packet['inputs'])
    except (ValueError, TypeError, KeyError):
        reply = dict(outcome='error', error=dict(code='INVALID_INPUT', message='Invalid capability request'))
    else:
        reply = dict(outcome='ok', outputs=outputs)
    print(json.dumps(reply, allow_nan=False))


def check_gate(gate, name, enabled, baseline):
    require(gate['env'] == name and gate['unset'] == baseline and gate['0'] == baseline
            and gate['1'] == enabled and gate['invalid'] == baseline,
            'Gate must enable only for 1 and select the baseline on unset, 0, and invalid values')


def patch_scope(inputs):
    """Check a text diff against the owned checkout without applying it."""
    checkout = Path(inputs['checkout']).resolve(strict=True)

    def git(*args, patch=None):
        try:
            proc = subprocess.run(
                ['git', '--no-optional-locks', '-C', str(checkout), *args],
                input=patch, capture_output=True, timeout=15,
            )
        except subprocess.TimeoutExpired as error:
            raise ValidationError('Git patch check timed out') from error
        require(proc.returncode == 0, 'Git rejected the patch or checkout')
        return proc.stdout

    require(Path(os.fsdecode(git('rev-parse', '--show-toplevel')).rstrip('\n')) == checkout,
            'Checkout must be the Git root')
    allowed = inputs['allowed_paths']
    require(isinstance(allowed, list) and 0 < len(allowed) <= 32 and all(
        isinstance(path, str) and path and not path.startswith('/')
        and not {'.', '..', '.git', ''}.intersection(path.split('/'))
        and '\\' not in path and all(character.isprintable() for character in path)
        for path in allowed
    ), 'Supply 1–32 exact task-owned relative paths')
    budget = inputs['max_changed_lines']
    require(type(budget) is int and 1 <= budget <= 5000, 'Changed line limit must be in 1–5000')
    with Path(inputs['diff_path']).open('rb') as source:
        patch = source.read(512 * 1024 + 1)
    require(0 < len(patch) <= 512 * 1024 and b'\x00' not in patch, 'Expected a text patch up to 512 KiB')
    require(not re.search(
        rb'^(?:GIT binary patch|Binary files |(?:rename|copy) (?:from|to) |'
        rb'index [^\n]+ (?:120000|160000)$|(?:old mode|new mode) |(?:new file mode|deleted file mode) (?!100(?:644|755)$))',
        patch, re.MULTILINE,
    ), 'Binary, rename, copy, and special mode changes are outside the patch scope')

    stats = git('apply', '--numstat', '-z', '-', patch=patch)
    rows = stats.rstrip(b'\x00').split(b'\x00') if stats else []
    require(0 < len(rows) <= len(allowed), 'Patch must touch a bounded, nonempty path set')
    paths = set()
    changed = 0
    for row in rows:
        added, removed, path = row.split(b'\t', 2)
        name = os.fsdecode(path)
        require(added.isdigit() and removed.isdigit() and name in allowed and name not in paths,
                'Patch contains a binary, duplicate, or out-of-scope path')
        changed += int(added) + int(removed)
        paths.add(name)
    require(0 < changed <= budget, 'Patch exceeds the changed line budget or has no text changes')
    git('apply', '--check', '--whitespace=error', '-', patch=patch)
    return f'{len(paths)} files, {changed} changed lines, SHA-256 {hashlib.sha256(patch).hexdigest()}'


GATE = 'AI4R_CROSS_GPU_LAMPORT_P2P'
ATTR = 'cudaLaunchAttributeProgrammaticStreamSerialization'
# Each rank owns one outgoing SPSC lane. Flags live in host-coherent memory.
STEPS = {
    'reserve': (0, 'acquire'),
    'write': (0, 'none'),
    'publish': (0, 'release'),
    'observe': (1, 'acquire'),
    'read': (1, 'none'),
    'reclaim': (1, 'release'),
}


def topology(inputs):
    config = inputs['config']
    nodes = config['nodes']
    require(isinstance(nodes, list) and len(nodes) == 2
            and all(isinstance(node, str) and node.strip() for node in nodes)
            and nodes[0] != nodes[1], 'Two distinct node IDs are required')
    require(config['arch'] == 'sm_121' and config['nic'] == 'ConnectX-7'
            and config['transport'] == 'roce_host_staged', 'Expected the host-staged SM121 RoCE profile')
    require(type(config['capacity']) is int and 1 <= config['capacity'] <= 256,
            'Each rank needs 1–256 ring slots')
    require(config['mode'] in ('spsc', 'all_reduce'), 'Unsupported ring mode')
    require(type(config['pdl']) is bool, 'Declare whether this candidate uses PDL')
    return 'Two-rank host-staged topology and ring configuration checked'


def gate_selection(inputs):
    check_gate(inputs['gate'], GATE, 'lamport', 'stock')
    return 'Gate selections match the stock and experimental routes'


def launch_order(inputs):
    record = inputs['launch']
    if inputs['config']['pdl'] is False:
        require(record is None, 'PDL launch evidence must be null when PDL is disabled')
        return 'PDL disabled by configuration'
    require(record['attribute'] == ATTR and record['serialization_allowed'] is True,
            'Expected the enabled PDL launch attribute on the consumer')
    for key in ('device', 'stream'):
        producer = record['producer'][key]
        consumer = record['consumer'][key]
        require(type(producer) is str and producer and producer == consumer,
                'PDL requires both kernels on the same device and stream')
    require(record['producer']['signal'] == 'cudaTriggerProgrammaticLaunchCompletion'
            and record['consumer']['wait'] == 'cudaGridDependencySynchronize',
            'Expected explicit primary trigger and secondary dependency synchronization')
    wait, read = record['consumer']['wait_seq'], record['consumer']['dependent_read_seq']
    require(type(wait) is int and type(read) is int and 0 <= wait < read,
            'The dependent read must follow the grid dependency wait')
    return 'Local PDL launch and dependency order checked'


def ring_order(inputs):
    config = inputs['config']
    capacity = config['capacity']
    require(type(capacity) is int and 1 <= capacity <= 256, 'Invalid ring capacity')
    trace = inputs['trace']
    require(isinstance(trace, list) and 0 < len(trace) <= 32768, 'Supply 1–32768 ring events')
    next_epoch = [{step: 0 for step in STEPS} for _ in range(2)]
    slots = [{}, {}]
    for index, event in enumerate(trace, 1):
        epoch, lane, rank, slot = (event[key] for key in ('epoch', 'lane', 'rank', 'slot'))
        step = event['step']
        message = f'Invalid rank, slot, epoch, state or fence at ring event {index}'
        require(all(type(value) is int for value in (epoch, lane, rank, slot)) and lane in (0, 1)
                and 0 <= epoch < 2**64 and slot == epoch % capacity and step in STEPS, message)
        direction, order = STEPS[step]
        require(rank == (lane ^ direction) and event['order'] == order and epoch == next_epoch[lane][step], message)
        previous = slots[lane].get(slot, ('reclaim', epoch - capacity))
        predecessor = {
            'reserve': ('reclaim', epoch - capacity),
            'write': ('reserve', epoch),
            'publish': ('write', epoch),
            'observe': ('publish', epoch),
            'read': ('observe', epoch),
            'reclaim': ('read', epoch),
        }[step]
        require(previous == predecessor, message)
        if step in ('reserve', 'observe'):
            # None represents the initial free flag. Subsequent observations must match
            # the exact generation, including at the first slot reuse.
            flag = event['flag_epoch']
            expected = predecessor[1] if predecessor[1] >= 0 else None
            require(type(flag) is type(expected) and flag == expected, message)
        if step == 'publish':
            require(event['transport_complete'] is True, 'Publish must follow payload transport completion')
        slots[lane][slot] = step, epoch
        next_epoch[lane][step] += 1
    completed = [lane['reclaim'] for lane in next_epoch]
    require(all(count > capacity for count in completed)
            and all(len(set(lane.values())) == 1 for lane in next_epoch),
            'Both lanes must exercise wraparound and drain all outstanding epochs')

    if config['mode'] == 'all_reduce':
        check_reductions(inputs['reductions'], completed)
    return f'{completed[0]} and {completed[1]} epochs checked across both lanes'


def check_reductions(rows, completed):
    require(isinstance(rows, list) and len(rows) == completed[0] == completed[1],
            'Each completed epoch needs corresponding all-reduce samples on both ranks')
    for epoch, row in enumerate(rows):
        operands, results = row['inputs'], row['outputs']
        require(type(row['epoch']) is int and row['epoch'] == epoch
                and isinstance(operands, list) and isinstance(results, list)
                and len(operands) == len(results) == 2, 'Missing all-reduce inputs or rank outputs')
        require(all(isinstance(vector, list) and 0 < len(vector) <= 4096
                    and all(type(value) is int for value in vector) for vector in operands + results)
                and len({len(vector) for vector in operands + results}) == 1,
                'All-reduce samples must be equally sized integer vectors')
        expected = [left + right for left, right in zip(*operands)]
        require(all(vector == expected for vector in results), f'All-reduce sum differs at epoch {epoch}')


TOOLS = {
    'preflight': lambda inputs: run_checks((topology, inputs)),
    'check_patch': lambda inputs: run_checks((patch_scope, inputs)),
    'verify': lambda inputs: run_checks((topology, inputs), (gate_selection, inputs),
                                        (launch_order, inputs), (ring_order, inputs)),
}


if __name__ == '__main__':
    main()
