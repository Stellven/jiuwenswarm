"""Run locally configured experiment tools on a POSIX lab host.

A caller selects a tool by name and supplies a JSON object. The tool receives
that object on stdin and runs in a fresh evidence directory. Its exit status
indicates command success; workload-specific scoring belongs to the tool.
"""

import json
import math
import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from typing import Literal


@dataclass(frozen=True)
class RunResult:
    tool: str
    status: Literal["succeeded", "failed", "timed_out"]
    returncode: int | None
    elapsed_seconds: float
    directory: Path


class LabAgent:
    def __init__(self, tools: Mapping[str, Sequence[str]], evidence_root: Path):
        self._tools = {}
        for name, argv in tools.items():
            if isinstance(argv, (str, bytes)) or not argv or not all(
                isinstance(arg, str) and "\x00" not in arg for arg in argv
            ) or not argv[0]:
                raise ValueError(f"Expected an executable and optional arguments for {name!r}")
            self._tools[name] = tuple(argv)
        self._root = Path(evidence_root).resolve()

    def run(self, tool: str, inputs: dict, *, timeout_seconds: float) -> RunResult:
        """Save input.json, stdout.log and stderr.log and return the execution outcome."""
        if tool not in self._tools:
            raise ValueError(f"Unknown lab tool: {tool!r}")
        if not isinstance(inputs, dict):
            raise ValueError("Tool inputs must be a JSON object")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite")
        payload = json.dumps(inputs, allow_nan=False).encode("utf-8")
        self._root.mkdir(parents=True, exist_ok=True)
        directory = Path(mkdtemp(prefix="run-", dir=self._root))
        request = directory / "input.json"
        request.write_bytes(payload)
        start = time.monotonic()
        with request.open("rb") as stdin, (directory / "stdout.log").open("wb") as stdout, (
            directory / "stderr.log"
        ).open("wb") as stderr:
            try:
                process = subprocess.Popen(
                    self._tools[tool], stdin=stdin, stdout=stdout, stderr=stderr,
                    cwd=directory, start_new_session=True,
                )
            except OSError as exc:
                stderr.write(str(exc).encode("utf-8", errors="replace"))
                return RunResult(tool, "failed", None, time.monotonic() - start, directory)
            try:
                code = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                code = process.wait()
                status = "timed_out"
            else:
                status = "succeeded" if code == 0 else "failed"
        return RunResult(tool, status, code, time.monotonic() - start, directory)
