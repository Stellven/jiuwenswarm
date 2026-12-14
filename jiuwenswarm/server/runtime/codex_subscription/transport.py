"""Bounded stdio transport for the packaged Codex 0.163.0 App Server.

No raw protocol payloads, stderr or credentials are logged. Server requests are
rejected: the M1 chat slice does not yet implement host tools or approvals.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import subprocess
from importlib.metadata import version
from pathlib import Path
from typing import Callable


# Codex app-server turn/start counts Unicode scalar values across text items.
# codex-rs/protocol/src/user_input.rs (including rust-v0.175.0).
MAX_USER_INPUT_TEXT_CHARS = 1 << 20


class CodexError(RuntimeError):
    """Only stable, credential-free error codes cross the product boundary."""


def child_environment(home: Path, source=None) -> dict[str, str]:
    source = os.environ if source is None else source
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL", "PATHEXT", "COMSPEC"}
    env = {k: v for k, v in source.items() if k.upper() in allowed}
    env["CODEX_HOME"] = str(home.resolve())
    return env


AGENT_MARKER = "# jiuwenswarm-codex-agent-mode\n"


def agent_mode_enabled() -> bool:
    return os.environ.get("JIUWENSWARM_CODEX_AGENT") == "1"


AGENT_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}


def _agent_effort_line() -> str:
    """Operator-pinned reasoning effort for the agent profile (JIUWENSWARM_CODEX_AGENT_EFFORT)."""
    effort = os.environ.get("JIUWENSWARM_CODEX_AGENT_EFFORT", "").strip()
    if not effort:
        return ""
    if effort not in AGENT_EFFORTS:
        raise CodexError("INVALID_REASONING_EFFORT")
    return f'model_reasoning_effort = "{effort}"\n'


def agent_mode_config() -> str | None:
    """Opt-in agent profile: workspace-write sandbox, Codex shell/patch tools and
    caller-supplied MCP servers (e.g. the CC catalog). Off by default, so the
    hardened text-only chat profile is unchanged.

    JIUWENSWARM_CODEX_AGENT_MCP names a TOML file holding the [mcp_servers.*]
    tables. The file belongs to the host operator; the model cannot edit it.
    """
    if not agent_mode_enabled():
        return None
    extra_path = os.environ.get("JIUWENSWARM_CODEX_AGENT_MCP", "")
    extra = Path(extra_path).read_text(encoding="utf-8") if extra_path else ""
    return (
        AGENT_MARKER
        + 'forced_login_method = "chatgpt"\n'
        + 'cli_auth_credentials_store = "file"\n'
        + 'model_provider = "openai"\n'
        + 'approval_policy = "never"\n'
        + 'sandbox_mode = "workspace-write"\n'
        + 'web_search = "disabled"\n'
        + _agent_effort_line()
        + '[sandbox_workspace_write]\nnetwork_access = false\n'
        + ('[windows]\nsandbox = "unelevated"\n' if os.name == "nt" else "")
        + '[features]\nshell_tool = true\napply_patch_freeform = true\nunified_exec = false\n'
        + 'apps = false\nplugins = false\nmulti_agent = false\nbrowser_use = false\ncomputer_use = false\n'
        + 'image_generation = false\ngoals = false\nhooks = false\nskill_mcp_dependency_install = false\n'
        + extra.rstrip("\n") + "\n"
    )


class AppServerTransport:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.home = self.root / "codex-home"
        self.cwd = self.root / "chat-workspace"
        self.process = None
        self.listeners: set[Callable] = set()
        self.wire_listeners: set[Callable] = set()
        self.pending = {}
        self._wire_observers = {}
        self.sequence = 0
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._reader = None
        self._ownership_handle = None
        self.runtime_version = None

    def _claim_profile(self):
        handle = (self.root / "app-server.lock").open("a+b")
        try:
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._ownership_handle = handle
        except OSError:
            handle.close()
            raise CodexError("PROFILE_IN_USE") from None

    async def start(self):
        async with self._start_lock:
            if self.process is not None and self.process.returncode is None:
                return
            if self.process is not None:
                await self.close()
            try:
                override = os.environ.get("JIUWENSWARM_CODEX_BIN")
                if override:
                    # Opt-in only; unset by default, so the pinned bundled 0.163.0 is used. It is set
                    # solely by the factory scheduler agent (jiuwenswarm/factory/scheduler_agent.py)
                    # in its own process, from FACTORY_SCHEDULER_CODEX_BIN, to reach a model the pinned
                    # catalog lacks. The app-server protocol is not pinned for that binary; the operator
                    # who sets FACTORY_SCHEDULER_CODEX_BIN owns that check.
                    codex_path = Path(override).expanduser()
                    if not codex_path.is_file():
                        raise CodexError("RUNTIME_VERSION_MISMATCH")
                else:
                    from codex_cli_bin import bundled_codex_path
                    if version("openai-codex-cli-bin") != "0.163.0":
                        raise CodexError("RUNTIME_VERSION_MISMATCH")
                    codex_path = bundled_codex_path()
                self.home.mkdir(parents=True, exist_ok=True)
                self.cwd.mkdir(parents=True, exist_ok=True)
                self._claim_profile()
                # This dedicated home is application-owned. Never load the IDE home.
                config = (
                    'forced_login_method = "chatgpt"\n'
                    'cli_auth_credentials_store = "file"\n'
                    'model_provider = "openai"\n'
                    'approval_policy = "never"\n'
                    'sandbox_mode = "read-only"\n'
                    'web_search = "disabled"\n'
                    '[tools]\nview_image = false\n'
                    '[features]\nshell_tool = false\napps = false\n'
                    'js_repl = false\napply_patch_freeform = false\n'
                    'unified_exec = false\nskill_mcp_dependency_install = false\n'
                    'multi_agent = false\nmulti_agent_v2 = false\n'
                    'browser_use = false\nbrowser_use_external = false\nbrowser_use_full_cdp_access = false\n'
                    'computer_use = false\ncode_mode_host = false\ncode_mode_interrupt = false\n'
                    'image_generation = false\nview_image = false\nin_app_browser = false\n'
                    'plugins = false\nremote_plugin = false\nskill_search = false\n'
                    'sleep_tool = false\ngoals = false\nhooks = false\n'
                    'workspace_dependencies = false\nworktrees = false\nshell_snapshot = false\n'
                    'tool_suggest = false\nunbounded_connection_retries = false\n'
                    '[mcp_servers]\n'
                )
                config_path = self.home / "config.toml"
                agent_config = agent_mode_config()
                if agent_config is not None:
                    config = agent_config
                # Refuse an unexpected user-customized profile rather than silently
                # enabling providers/tools or overwriting their configuration.
                if config_path.exists():
                    previous = config_path.read_text(encoding="utf-8")
                    legacy = config.replace('approval_policy = "never"', 'approval_policy = "untrusted"')
                    # Migrate only our exact earlier tool-free profile. Never
                    # import a user's desktop profile or accept arbitrary edits.
                    older = config[:config.index('multi_agent = false\n')] + '[mcp_servers]\n'
                    older_untrusted = older.replace('approval_policy = "never"', 'approval_policy = "untrusted"')
                    if previous not in {config, legacy, older, older_untrusted} and not previous.startswith(AGENT_MARKER):
                        raise CodexError("PROFILE_CONFIG_CONFLICT")
                config_path.write_text(config, encoding="utf-8")
                kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
                self.process = await asyncio.create_subprocess_exec(
                    str(codex_path), "app-server", "--listen", "stdio://",
                    cwd=self.cwd, env=child_environment(self.home),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024, **kwargs,
                )
                self._reader = asyncio.create_task(self._read(self.process))
                self.runtime_version = None
                initialized = await self.request("initialize", {"clientInfo": {"name": "ai4r", "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
                user_agent = initialized.get('userAgent')
                if isinstance(user_agent, str):
                    reported = re.match(r'^[A-Za-z0-9_-]+/(\d+\.\d+\.\d+(?:[-+][.\w-]+)?)(?: |$)', user_agent, re.ASCII)
                    if reported:
                        self.runtime_version = reported[1]
                await self._send({"method": "initialized"})
            except BaseException as exc:
                await self.close()
                if isinstance(exc, (asyncio.CancelledError, CodexError)):
                    raise
                raise CodexError("RUNTIME_UNAVAILABLE") from None

    async def _send(self, message, *, wire_observer=None):
        async with self._write_lock:
            if not self.process or self.process.returncode is not None:
                error = CodexError("RUNTIME_DISCONNECTED")
                error.before_write = True
                raise error
            try:
                raw = (json.dumps(message) + "\n").encode()
                if wire_observer is not None:
                    wire_observer('out', raw, message)
                self.process.stdin.write(raw)
                await self.process.stdin.drain()
            except (OSError, ConnectionError):
                raise CodexError("RUNTIME_DISCONNECTED") from None

    async def request(self, method, params=None, *, wire_observer=None):
        self.sequence += 1
        ident = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        if wire_observer is not None:
            self._wire_observers[ident] = wire_observer
        try:
            await self._send({"id": ident, "method": method, "params": params or {}}, wire_observer=wire_observer)
            return await asyncio.wait_for(future, 30)
        except asyncio.TimeoutError:
            # A timed-out mutation may have been accepted. Close instead of replay.
            await self.close()
            error = CodexError("DELIVERY_UNKNOWN")
            error.operation = method
            raise error from None
        except CodexError as error:
            error.operation = method
            raise
        finally:
            self.pending.pop(ident, None)
            self._wire_observers.pop(ident, None)

    def _notify(self, method, params):
        for callback in tuple(self.listeners):
            callback(method, params)

    async def _read(self, process):
        failure = 'RUNTIME_DISCONNECTED'
        try:
            while line := await process.stdout.readline():
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("Invalid envelope")
                if "method" in message:
                    for observe in tuple(self.wire_listeners):
                        observe('in', line, message)
                    if "id" in message:
                        # No client-side tool or interaction handler is exposed.
                        # Surface the rejected request to any owned turn so it
                        # cannot be mistaken for a successful text completion.
                        self._notify("transport/unsupported-request", {})
                        await self._send({"id": message["id"], "error": {"code": -32601, "message": "Tools and interactions are unavailable in this milestone."}})
                    else:
                        self._notify(message["method"], message.get("params") or {})
                else:
                    future = self.pending.get(message.get("id"))
                    if future is not None and not future.done():
                        observer = self._wire_observers.get(message.get('id'))
                        if observer is not None:
                            observer('in', line, message)
                        if "error" in message:
                            error = CodexError("RUNTIME_ERROR")
                            problem = message.get('error') or {}
                            detail = str(problem.get('message', '')).lower()
                            error.invalid_parameters = problem.get('code') == -32602
                            data = problem.get('data')
                            input_too_large = (error.invalid_parameters and isinstance(data, dict)
                                               and data.get('input_error_code') == 'input_too_large')
                            # Only a finite classification leaves this private transport.
                            error.diagnostic_class = ('input_too_large' if input_too_large
                                else 'ephemeral_requires_experimental' if 'ephemeral' in detail or 'experimental' in detail
                                else 'configuration_rejected' if 'config' in detail
                                else 'sandbox_rejected' if 'sandbox' in detail or 'permission' in detail
                                else 'model_unavailable' if 'model' in detail and any(x in detail for x in ('support', 'available', 'unknown', 'found'))
                                else 'invalid_protocol_parameters' if error.invalid_parameters
                                else 'authentication' if any(x in detail for x in ('unauthoriz', 'authenticat', 'sign in'))
                                else 'provider_rpc_error')
                            future.set_exception(error)
                        else:
                            future.set_result(message.get("result") or {})
        except CodexError as error:
            failure = str(error)
        except (ValueError, OSError, ConnectionError):
            pass
        finally:
            for future in tuple(self.pending.values()):
                if not future.done():
                    future.set_exception(CodexError(failure))
            self._notify("transport/closed", {})
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()

    async def close(self):
        process = self.process
        if process is None:
            if self._ownership_handle:
                self._ownership_handle.close()
                self._ownership_handle = None
            return
        if process.stdin:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        if self._reader and self._reader is not asyncio.current_task():
            await self._reader
        self.process = None
        if self._ownership_handle:
            self._ownership_handle.close()
            self._ownership_handle = None
