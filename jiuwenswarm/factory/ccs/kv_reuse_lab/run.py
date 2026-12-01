"""Native CC v2 entrypoint for CPU reference operations and factory evidence."""
import json
import sys

import prefix_store
import reference
import verification

OPERATIONS = {'prefix': 'prefix', 'allocator': 'replay', 'estimate': 'estimate'}
FACTORY_CHECKS = {
    'verify_pins': ('pinned_inputs', 'Verified the AQB image, prefill plan, pack and trial evidence pins'),
    'plan': ('prefix_plan', 'Verified phase 0 refusal and phase 0b engagement, legal diff and device budget'),
    'verify_factory_stage': ('factory_stage', 'Verified the built image layers, executable, pack and launch config'),
}


def run(capability, inputs):
    if capability == 'verify':
        return verification.verify()
    if capability == 'verify_cpu_fixture':
        import cpu_fixture

        result = cpu_fixture.verify(inputs['evidence'])
        checks = [dict(name=f'{mode}_cache_log', stage='fixture',
                       status='fail' if mode == 'configured' and row['cached_tokens'] == 0 else 'pass',
                       detail=f"Checked the recorded {mode} request logs against the shared prefix "
                              f"of {result['shared_prefix_tokens']} tokens; observed {row['cached_tokens']} reused tokens.")
                  for mode, row in result['configurations'].items()]
        return {'done': all(row['status'] == 'pass' for row in checks), 'checks': checks, 'result': result}
    if capability == 'verify_runtime_stage':
        from jiuwenswarm.factory.demo.muse_r9_runtime import verify_runtime_stage

        result = verify_runtime_stage(inputs['measurements'], policy=inputs.get('policy'))
        outputs = dict(done=result['done'], checks=result['checks'], result=result)
        if result['stage_reached']:
            outputs['stage_reached'] = result['stage_reached']
        return outputs
    if capability in FACTORY_CHECKS:
        name, detail = FACTORY_CHECKS[capability]
        result = getattr(prefix_store, capability)(**inputs)
        checks = [dict(name=capability, status='pass', stage='native CC execution', detail=detail)]
        return {'done': True, 'checks': checks, name: result}
    return {'result': getattr(reference, OPERATIONS[capability])(inputs['spec'])}


def main():
    try:
        packet = json.load(sys.stdin)
        output = {'outcome': 'ok', 'outputs': run(packet['capability'], packet['inputs'])}
    except (ValueError, KeyError, TypeError, IndexError, OverflowError, OSError, StopIteration) as error:
        output = {'outcome': 'error', 'error': {'code': 'INVALID_REFERENCE_INPUT', 'message': str(error)}}
    print(json.dumps(output, allow_nan=False))


if __name__ == '__main__':
    main()
