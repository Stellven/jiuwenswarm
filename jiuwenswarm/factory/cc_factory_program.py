"""The CC Factory's bounded, pure JSON fixture program and native CCv2 entry point."""
from __future__ import annotations

import json
import math
import operator
from pathlib import Path
import sys

MAX_JSON = 16384
ARITHMETIC = {'add': operator.add, 'sub': operator.sub, 'mul': operator.mul,
              'div': operator.truediv, 'floor_div': operator.floordiv,
              'mod': operator.mod, 'min': min, 'max': max}
PROGRAM_SPEC = (
    'A program is a JSON expression. Use {"get":[path, segments]} to read the argument (empty path '
    'reads the entire argument), {"value":json} for constants, {"array":[expressions]}, '
    '{"object":{"key":expression}}, or an arithmetic expression {operator:[left,right]}. '
    'Operators are add, sub, mul, div, floor_div, mod, min, max. Paths use strings on objects and '
    'nonnegative integer indices on arrays. Arithmetic operates only on bounded finite numbers.'
)


def canonical(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(raw.encode('utf-8')) > MAX_JSON:
        raise ValueError('Fixture JSON exceeds the 16 KiB limit')
    return raw


def _numeric(value):
    if type(value) not in (float, int) or abs(value) > 2**53 or not math.isfinite(value):
        raise ValueError('Fixture arithmetic requires a finite number of magnitude at most 2**53')
    return value


def evaluate(program, argument):
    canonical(program)
    canonical(argument)
    remaining = 128

    def visit(expression, depth=0):
        nonlocal remaining
        remaining -= 1
        if depth > 12 or remaining < 0 or not isinstance(expression, dict) or len(expression) != 1:
            raise ValueError('Invalid or over-budget fixture expression')
        name, spec = next(iter(expression.items()))
        if name == 'value':
            return spec
        if name == 'get' and isinstance(spec, list) and len(spec) <= 12:
            value = argument
            for key in spec:
                if isinstance(value, dict) and isinstance(key, str):
                    value = value[key]
                elif isinstance(value, list) and type(key) is int and 0 <= key < len(value):
                    value = value[key]
                else:
                    raise ValueError('Invalid fixture argument path')
            return value
        if name == 'array' and isinstance(spec, list):
            return [visit(item, depth + 1) for item in spec]
        if name == 'object' and isinstance(spec, dict):
            return {key: visit(item, depth + 1) for key, item in spec.items()}
        if name in ARITHMETIC and isinstance(spec, list) and len(spec) == 2:
            left, right = (_numeric(visit(item, depth + 1)) for item in spec)
            return _numeric(ARITHMETIC[name](left, right))
        raise ValueError('Unsupported fixture expression: ' + name)

    try:
        result = visit(program)
        canonical(result)
        return result
    except (KeyError, ArithmeticError) as exc:
        raise ValueError('Fixture expression could not evaluate: ' + str(exc)) from None


def main():
    try:
        packet = json.loads(sys.stdin.read(65537))
        inputs = packet['inputs']
        capability = packet['capability']
        if capability == 'replay_fixture':
            expression = inputs['program']
        else:
            tools = json.loads(Path(__file__).with_name('TOOLS.json').read_text(encoding='utf-8'))
            expression = tools[capability]
        output = evaluate(expression, inputs['argument'])
        result = {'outcome': 'ok', 'outputs': {'result': output}}
    except (TypeError, ValueError, RecursionError) as exc:
        result = {'outcome': 'error', 'error': {'code': 'INVALID_FIXTURE', 'message': str(exc)[:300]}}
    print(json.dumps(result, allow_nan=False))


if __name__ == '__main__':
    main()
