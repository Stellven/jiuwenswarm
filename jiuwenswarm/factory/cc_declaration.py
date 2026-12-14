"""Reuse SafeLoader results while callers continue to read live declarations."""

from functools import lru_cache
import pickle

import yaml

from jiuwenswarm.ccv2.ccv2 import UniqueLoader, validate_profile_bindings


@lru_cache(maxsize=256)
def _parsed(content):
    declaration = yaml.load(content, Loader=UniqueLoader)
    if isinstance(declaration, dict) and 'profile_bindings' in declaration:
        validate_profile_bindings(declaration['profile_bindings'])
    return pickle.dumps(declaration, protocol=pickle.HIGHEST_PROTOCOL)


def parse_declaration(content):
    # Only unpickle our own in-memory serialization of SafeLoader values.
    # Each call gets its own object graph, including any YAML aliases.
    return pickle.loads(_parsed(content))


def clear_declaration_cache():
    _parsed.cache_clear()
