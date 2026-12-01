"""Check a sealed historical streaming component and its matched run evidence."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys

from jiuwenswarm.ccv2.ccv2 import contained
from jiuwenswarm.factory.components import _read_component


def check(bundle, inputs):
    rows = []

    def row(name, passed, detail, stage='native CC execution'):
        rows.append(dict(name=name, status='pass' if passed else 'fail', detail=detail, stage=stage))

    try:
        component = _read_component(bundle / 'component.yaml')
        mismatches = []
        for patch in component['patches']:
            path = contained(bundle, patch['file'])
            if hashlib.sha256(path.read_bytes()).hexdigest() != patch['sha256']:
                mismatches.append(patch['file'])
        row('component_patch_identity', not mismatches,
            f"Patch digests disagree for {', '.join(mismatches)}" if mismatches
            else 'The shipped patch bytes match the component descriptor.')
        if not mismatches and 'evidence' in inputs:
            evidence = inputs['evidence']
            stock, candidate = evidence['stock'], evidence['candidate']
            if any(not isinstance(run[field], str) for run in (stock, candidate)
                   for field in ('stderr', 'stdout')):
                raise ValueError('Both runs require their raw stderr and greedy stdout text')
            stage = 'runtime acceptance'
            for index, rule in enumerate(component['engagement_checks'], 1):
                pattern = re.compile(rule['regex'], re.MULTILINE)
                source = rule['source']
                if source == 'stderr':
                    expected = pattern.search(candidate['stderr']) is not None
                    leaked = pattern.search(stock['stderr']) is not None
                elif source == 'threads':
                    observed = (stock['threads'], candidate['threads'])
                    if any(not isinstance(names, list) or any(not isinstance(name, str) for name in names)
                           for names in observed):
                        raise ValueError('Both runs require sampled thread names')
                    leaked, expected = (any(pattern.search(name) for name in names) for names in observed)
                else:
                    raise ValueError(f'Unsupported engagement source {source}')
                row(f'engagement_{index}', expected and not leaked,
                    f"{source}: treatment matched={expected}, stock control matched={leaked}, pattern={rule['regex']}", stage)
            row('stock_output_parity', bool(stock['stdout']) and stock['stdout'] == candidate['stdout'],
                'Compare nonempty raw greedy stdout of the stock and candidate runs.', stage)
    except (OSError, KeyError, TypeError, ValueError) as error:
        row('component_checker_input', False, str(error))
    return dict(done=all(item['status'] == 'pass' for item in rows), checks=rows)


def main():
    packet = json.load(sys.stdin)
    if packet['capability'] != 'verify':
        raise ValueError('Expected the component verify capability')
    bundle = Path(os.environ['CC_BUNDLE_DIR'])
    print(json.dumps(dict(outcome='ok', outputs=check(bundle, packet['inputs'])), allow_nan=False))


if __name__ == '__main__':
    main()
