"""Append a bounded, reproducible set of approved neighbors to a runtime catalog."""

from itertools import islice, zip_longest
import json
import re
import sys

from . import engine_generation as generator
from .ccs.speculative_decode_suite.run import configuration
from .release import digest_of
from .scheduler import engine_recipe_choices


MAX_NEW_OPTIONS = 8
MAX_REQUEST_BYTES = 512 * 1024
_SWITCH = re.compile(r'(?:LLAMA|GGML)_[A-Z0-9_]{1,95}')
_AXIS_SWITCHES = {**generator.SWITCHES, 'graph_chunk': ('GGML_CUDA_GRAPH_CHUNK_SIZE',)}


def _ordered_values(axis, current):
    domain = generator.DOMAINS[axis]
    neighbors = sorted((value for value in domain if value != current),
                       key=lambda value: (abs(value - current), value))
    if len(domain) < 8:
        return neighbors
    # Start a large numeric family with a useful move across its observed
    # scale. Keep closer and larger alternatives available on later rounds.
    width = (max(domain) - min(domain) + 1) // 4
    representative = next((value for value in neighbors if abs(value - current) >= width), neighbors[0])
    return [representative, *(value for value in neighbors if value != representative)]


def _launch(recipe, pinned):
    spec = recipe['speculation']
    settings = configuration(spec['mode'], spec['batch'], lookup=spec['lookup'], exact=spec['exact'])
    return generator.launch(spec, settings, pinned)


def _option_name(axis, recipe, used):
    slug = axis.replace('_', '-')
    pin = digest_of(recipe)
    for length in (16, 32, 64):
        name = f'opt-{slug}-{pin[:length]}'
        if name not in used:
            return name
    raise ValueError('Existing runtime names collide with a generated recipe identity')


def build_menu(parent, axes, runtime_options, pinned_switches=None):
    engine_recipe_choices(parent)
    if not parent['speculation'] or parent['speculation']['mode'] != 'ngram-mod':
        raise ValueError('Runtime optimization requires the confirmed ngram-mod parent recipe')
    if (not isinstance(axes, list) or not axes or
            any(not isinstance(axis, str) or axis not in generator.DOMAINS for axis in axes)
            or len(axes) != len(set(axes))):
        raise ValueError('Expected distinct approved native runtime axes')
    if pinned_switches is None:
        pinned_switches = []
    if (not isinstance(pinned_switches, list) or
            any(not isinstance(switch, str) or not _SWITCH.fullmatch(switch) for switch in pinned_switches)
            or len(pinned_switches) != len(set(pinned_switches))):
        raise ValueError('Expected distinct enrolled worker switch names')
    pinned = set(pinned_switches)
    _launch(parent, pinned)

    if not isinstance(runtime_options, list) or not runtime_options:
        raise ValueError('Expected a nonempty enrolled runtime catalog')
    names, seen = set(), set()
    for item in runtime_options:
        if (not isinstance(item, dict) or item.keys() != {'name', 'recipe'}
                or not isinstance(item['name'], str) or not item['name'].strip()):
            raise ValueError('Runtime options must contain a name and exact native recipe')
        engine_recipe_choices(item['recipe'])
        pin = generator.key(item['recipe'])
        if item['name'] in names or pin in seen:
            raise ValueError('Enrolled runtime option names and recipes must be distinct')
        names.add(item['name'])
        seen.add(pin)
    if generator.key(parent) not in seen:
        raise ValueError('The confirmed runtime parent is outside the enrolled catalog')

    baseline = parent['speculation']
    families = []
    launch0 = _launch(parent, pinned)
    for axis in axes:
        if pinned.intersection(_AXIS_SWITCHES.get(axis, ())):
            continue
        current = baseline.get(axis, baseline.get('tuning', {}).get(axis, generator.DOMAINS[axis][0]))
        candidates = []
        for value in _ordered_values(axis, current):
            recipe = generator.mutate(parent, {axis: value})
            if recipe is None:
                continue
            pin = generator.key(recipe)
            if pin in seen:
                continue
            engine_recipe_choices(recipe)
            if _launch(recipe, pinned) == launch0:
                continue
            seen.add(pin)
            candidates.append((axis, recipe))
        if candidates:
            families.append(candidates)

    options = list(runtime_options)
    ranked = (member for round_ in zip_longest(*families) for member in round_ if member is not None)
    for axis, recipe in islice(ranked, MAX_NEW_OPTIONS):
        name = _option_name(axis, recipe, names)
        names.add(name)
        options.append({'name': name, 'recipe': recipe})
    return {'runtime_options': options}


if __name__ == '__main__':
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if not raw or len(raw) > MAX_REQUEST_BYTES:
        raise ValueError('Runtime optimization input is empty or over its bounded size')
    print(json.dumps(build_menu(**json.loads(raw)), allow_nan=False))
