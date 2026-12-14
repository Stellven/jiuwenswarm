"""Offline checks for split-serving configuration and KV handoff evidence."""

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


GATE = 'AI4R_PD_DISAGGREGATION'
FALLBACK_REASONS = {'link_down', 'kv_timeout', 'kv_integrity'}


def topology(inputs):
    cfg = inputs['config']
    prefill, decode = cfg['prefill'], cfg['decode']
    for role in (prefill, decode):
        require(isinstance(role['node'], str) and role['node'].strip(), 'Each role needs a node ID')
        require(role['arch'] == 'sm_121' and type(role['replicas']) is int and role['replicas'] == 1,
                'This topology uses one worker of each role on SM121')
        require(re.fullmatch(r'[0-9a-f]{64}', role['model_sha256']) and
                isinstance(role['kv_format'], str) and role['kv_format'].strip(),
                'Both roles need a model SHA-256 and a versioned KV format')
    require(prefill['node'] != decode['node'], 'Prefill and decode must use distinct nodes')
    require(all(prefill[key] == decode[key] for key in ('model_sha256', 'kv_format')),
            'Prefill and decode must agree on the model and KV format')
    require(cfg['transport'] in ('roce_host_staged', 'tcp'), 'Expected a staged RoCE or TCP transport')
    require(type(cfg['max_inflight']) is int and 1 <= cfg['max_inflight'] <= 256,
            'KV credits must be bounded to 1–256')
    for key in ('timeout_ms', 'ttft_slo_ms', 'itl_slo_ms'):
        require(type(cfg[key]) is int and cfg[key] > 0, 'Declare positive timeout, TTFT and ITL budgets')
    require(cfg['fallback_node'] in (prefill['node'], decode['node']),
            'Fallback must name one of the two nodes')
    check_gate(inputs['gate'], GATE, 'disaggregated', 'colocated')
    return 'Role separation, KV compatibility, SLO configuration and gate checked'


def transfer_trace(inputs):
    cfg, events = inputs['config'], inputs['events']
    require(isinstance(events, list) and 0 < len(events) <= 4096, 'Supply 1–4096 handoff events')
    active, seen = {}, set()
    completed, backpressured, fallbacks = 0, 0, set()
    for index, event in enumerate(events, 1):
        request, step = event['request'], event['step']
        detail = f'Invalid KV lifecycle at event {index}'
        require(isinstance(request, str) and 0 < len(request) <= 128, detail)
        if step == 'offer':
            require(request not in seen and len(active) < cfg['max_inflight'], detail)
            require(event['node'] == cfg['prefill']['node']
                    and event['model_sha256'] == cfg['prefill']['model_sha256']
                    and event['kv_format'] == cfg['prefill']['kv_format'], detail)
            require(re.fullmatch(r'[0-9a-f]{64}', event['sha256']) and
                    type(event['bytes']) is int and 0 < event['bytes'] <= 1024 * 1024, detail)
            active[request] = ('offered', event['sha256'], event['bytes'])
            seen.add(request)
        elif step == 'backpressure':
            require(request not in seen and len(active) == cfg['max_inflight']
                    and event['action'] == 'retry', detail)
            backpressured += 1
        elif step == 'receive':
            state, digest, size = active[request]
            require(state == 'offered' and event['node'] == cfg['decode']['node'], detail)
            encoded = event['payload_hex']
            require(isinstance(encoded, str) and len(encoded) <= 2 * 1024 * 1024
                    and len(encoded) > 0 and len(encoded) % 2 == 0
                    and re.fullmatch(r'[0-9a-fA-F]+', encoded), detail)
            payload = bytes.fromhex(encoded)
            valid = len(payload) == size and hashlib.sha256(payload).hexdigest() == digest
            active[request] = ('received' if valid else 'corrupt', digest, size)
        elif step == 'ack':
            state, digest, size = active[request]
            require(state == 'received' and event['sha256'] == digest
                    and event['node'] == cfg['decode']['node'], detail)
            active[request] = ('acked', digest, size)
        elif step == 'decode':
            require(active[request][0] == 'acked' and event['node'] == cfg['decode']['node'], detail)
            del active[request]
            completed += 1
        elif step == 'fallback':
            state = active[request][0]
            reason = event['reason']
            require(reason in FALLBACK_REASONS
                    and (state == 'corrupt' if reason == 'kv_integrity' else state in ('offered', 'received'))
                    and event['node'] == cfg['fallback_node'] and event['kv'] == 'recomputed'
                    and event['emitted_tokens'] is False and event['completed'] is True, detail)
            if reason == 'kv_timeout':
                elapsed = event['elapsed_ms']
                require(type(elapsed) is int and elapsed >= cfg['timeout_ms'], detail)
            del active[request]
            fallbacks.add(reason)
        else:
            raise ValidationError(detail)
    require(not active and completed and backpressured and fallbacks == FALLBACK_REASONS,
            'Trace must drain all credits and cover split success, backpressure and all fallback reasons')
    return f'{completed} split completions, {backpressured} credit denials, and all fallback reasons checked'


TOOLS = {
    'preflight': lambda inputs: run_checks((topology, inputs)),
    'check_patch': lambda inputs: run_checks((patch_scope, inputs)),
    'verify': lambda inputs: run_checks((topology, inputs), (transfer_trace, inputs)),
}


if __name__ == '__main__':
    main()
