"""Reuse SafeLoader results while callers continue to read live declarations."""

from functools import lru_cache
import pickle

import yaml


@lru_cache(maxsize=256)
def _parsed(content):
    return pickle.dumps(yaml.safe_load(content), protocol=pickle.HIGHEST_PROTOCOL)


def parse_declaration(content):
    # Only unpickle our own in-memory serialization of SafeLoader values.
    # Each call gets its own object graph, including any YAML aliases.
    return pickle.loads(_parsed(content))


def clear_declaration_cache():
    _parsed.cache_clear()
