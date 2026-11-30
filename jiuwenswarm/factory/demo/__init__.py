"""Demo and test support for the Muse runs (R9 to R11). Not part of the factory core.

The core never imports this package. Modules here plug into the core through jiuwenswarm/factory/extensions.py
when a task lists them in ``constraints.extension_modules`` (or the operator sets FACTORY_EXTENSIONS). The
checked-in run contracts here are found by ``contract.load`` through the extension contract directory.
See README.md for each module, what it produces and who consumes it.
"""
from pathlib import Path

from ..extensions import register_contract_dir

HERE = Path(__file__).resolve().parent
CONTRACTS = HERE / 'contracts'
TASKS = HERE / 'tasks'

register_contract_dir(CONTRACTS)
