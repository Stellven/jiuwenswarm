"""Cross-platform fresh-laptop preflight & auto-discovery for Software Factory (#473).

Discovers required runtime prerequisites across Windows, Linux, and macOS without
hardcoded host usernames or opaque failures:
1. Java 11+ runtime (``FACTORY_JAVA``, ``JAVA_HOME``, ``PATH``, bundled JRE / DevEco / standard JVM roots)
2. ``tla2tools.jar`` (``FACTORY_TLA2TOOLS``, repo-relative bundled paths, standard tool paths)
3. ``system-ontology`` root (``FACTORY_ONTOLOGY_DIR``, repo-relative / packaged ontology with ``compiler/intent_compile.py``)
4. Model / Codex bridge endpoint (``FACTORY_MODEL_URL``, ``FACTORY_AGENT_OPENAI_BASE_URL``,
   ``FACTORY_REVIEW_OPENAI_BASE_URL``, ``OPENAI_BASE_URL``, ``CODEX_BASE_URL``, ``CODEX_BRIDGE_URL``)
   using a fast non-blocking reachability probe.

Returns a structured ``factory.preflight/1`` readiness report with plain-English,
actionable remediation instructions for every missing, invalid, or unreachable prerequisite.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request as UrlRequest, urlopen

PREFLIGHT_SCHEMA = 'factory.preflight/1'
MIN_JAVA_MAJOR = 11
DEFAULT_JAVA_PROBE_TIMEOUT_S = 3.0
DEFAULT_ENDPOINT_TIMEOUT_S = 1.5

_MODEL_ENDPOINT_ENV_KEYS: tuple[str, ...] = (
    'FACTORY_MODEL_URL',
    'FACTORY_AGENT_OPENAI_BASE_URL',
    'FACTORY_REVIEW_OPENAI_BASE_URL',
    'OPENAI_BASE_URL',
    'CODEX_BASE_URL',
    'CODEX_BRIDGE_URL',
    'FACTORY_CODEX_BRIDGE_URL',
)

_MODEL_CMD_ENV_KEYS: tuple[str, ...] = (
    'FACTORY_INTENT_CMD',
    'FACTORY_PLANNER_CMD',
)


def _repo_root(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _normalize_platform(platform_name: str | None = None) -> str:
    raw = (platform_name or sys.platform or '').strip().lower()
    if raw.startswith('win'):
        return 'windows'
    if raw.startswith('darwin') or raw == 'macos':
        return 'darwin'
    return 'linux'


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace('+00:00', 'Z')


def _java_remediation(plat: str, *, found_major: int | None = None) -> str:
    prefix = (
        f'Detected Java {found_major}, but TLC formal verification requires Java {MIN_JAVA_MAJOR}+. '
        if found_major is not None
        else f'Java {MIN_JAVA_MAJOR}+ was not found automatically. '
    )
    if plat == 'windows':
        return (
            prefix
            + 'Install Temurin/OpenJDK 21 (e.g. `winget install EclipseAdoptium.Temurin.21.JDK`), '
            + 'restart your terminal, or set `$env:FACTORY_JAVA = "C:\\Program Files\\Eclipse Adoptium\\jdk-21\\bin\\java.exe"` '
            + '(or `JAVA_HOME`).'
        )
    if plat == 'darwin':
        return (
            prefix
            + 'Install OpenJDK 21 (`brew install openjdk@21`) and add it to `PATH`, '
            + 'or export `FACTORY_JAVA=/opt/homebrew/opt/openjdk@21/bin/java` (or `JAVA_HOME`).'
        )
    return (
        prefix
        + 'Install OpenJDK 17+ (`sudo apt install openjdk-21-jre-headless` or equivalent) and add `java` to `PATH`, '
        + 'or export `FACTORY_JAVA=/usr/lib/jvm/<jdk>/bin/java` (or `JAVA_HOME`).'
    )


def _tla_remediation(plat: str) -> str:
    env_hint = (
        '$env:FACTORY_TLA2TOOLS = "C:\\path\\to\\tla2tools.jar"'
        if plat == 'windows'
        else 'export FACTORY_TLA2TOOLS=/path/to/tla2tools.jar'
    )
    return (
        'Download `tla2tools.jar` from https://github.com/tlaplus/tlaplus/releases and save it to '
        '`third_party/tlaplus/tla2tools.jar` in this repository, or set '
        f'`{env_hint}`.'
    )


def _ontology_remediation(plat: str) -> str:
    env_hint = (
        '$env:FACTORY_ONTOLOGY_DIR = "C:\\path\\to\\system-ontology"'
        if plat == 'windows'
        else 'export FACTORY_ONTOLOGY_DIR=/path/to/system-ontology'
    )
    return (
        'Restore the `system-ontology/` directory (containing `compiler/intent_compile.py`) in this repository, '
        f'or point to an existing checkout with `{env_hint}`.'
    )


def _endpoint_remediation(plat: str, *, reason: str = 'unconfigured', host_port: str | None = None, http_status: int | None = None) -> str:
    env_hint = (
        '$env:FACTORY_MODEL_URL = "http://127.0.0.1:18768/v1"'
        if plat == 'windows'
        else 'export FACTORY_MODEL_URL=http://127.0.0.1:18768/v1'
    )
    if reason == 'auth_failed':
        return (
            f'Model endpoint at {host_port or "configured host"} rejected credentials (HTTP {http_status}). '
            'Check your API key (`FACTORY_AGENT_API_KEY`, `FACTORY_REVIEW_API_KEY`, or `OPENAI_API_KEY`) '
            'or refresh your Codex bridge session.'
        )
    if reason == 'invalid_url':
        return (
            'Model endpoint URL must start with `http://` or `https://` and include a valid host. '
            f'Set `{env_hint}` (or `FACTORY_AGENT_OPENAI_BASE_URL` / `OPENAI_BASE_URL`), '
            'or configure it in Connect Lab.'
        )
    if reason == 'unreachable':
        return (
            f'Could not reach the model endpoint at {host_port or "configured host"}. '
            'Verify the model server or local Codex bridge is running and reachable over your network/VPN, '
            f'or update `{env_hint}` (or Connect Lab).'
        )
    return (
        'No model endpoint or local Codex bridge is configured. '
        f'Set `{env_hint}` (or `FACTORY_AGENT_OPENAI_BASE_URL` / `OPENAI_BASE_URL`), '
        'start your local Codex bridge, or open Connect Lab in the top bar to save a model endpoint.'
    )


def _parse_java_major(output: bytes | str) -> int | None:
    text = output.decode('utf-8', errors='replace') if isinstance(output, bytes) else str(output)
    prop = re.search(r'(?m)^\s*java\.specification\.version\s*=\s*(?:1\.)?([0-9]{1,3})\s*$', text)
    if prop:
        return int(prop.group(1))
    quoted = re.search(r'(?:java|openjdk)\s+version\s+"(?:1\.)?([0-9]{1,3})(?:[.+-_"][^"]*)?"', text, re.IGNORECASE)
    if quoted:
        return int(quoted.group(1))
    bare = re.search(r'(?:openjdk|java)\s+(?:1\.)?([0-9]{1,3})(?:\.[0-9]+)?', text, re.IGNORECASE)
    if bare:
        return int(bare.group(1))
    return None


def _default_java_version_probe(java_path: str, env: Mapping[str, str], timeout_s: float) -> tuple[bool, int | None, str | None]:
    try:
        proc = subprocess.run(
            [java_path, '-XshowSettings:properties', '-version'],
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, None, 'Timed out probing Java version'
    except OSError as exc:
        return False, None, f'Could not execute Java binary ({type(exc).__name__})'
    combined = (proc.stderr or b'') + b'\n' + (proc.stdout or b'')
    major = _parse_java_major(combined)
    if proc.returncode != 0 and major is None:
        return False, None, f'Java exited with status {proc.returncode}'
    if major is None:
        return False, None, 'Could not parse Java major version'
    return major >= MIN_JAVA_MAJOR, major, None


def _default_java_search_roots(plat: str, env: Mapping[str, str], repo: Path) -> list[Path]:
    exe = 'java.exe' if plat == 'windows' else 'java'
    candidates: list[Path] = [
        repo / 'third_party' / 'jre' / 'bin' / exe,
        repo / 'tools' / 'jre' / 'bin' / exe,
        repo / 'tools' / 'jdk' / 'bin' / exe,
    ]
    glob_specs: list[tuple[Path, str]] = []
    if plat == 'windows':
        program_files = Path(env.get('ProgramFiles') or 'C:/Program Files')
        local_app_data = Path(env.get('LOCALAPPDATA')) if env.get('LOCALAPPDATA') else None
        glob_specs.extend([
            (program_files / 'Java', f'*/bin/{exe}'),
            (program_files / 'Eclipse Adoptium', f'*/bin/{exe}'),
            (program_files / 'AdoptOpenJDK', f'*/bin/{exe}'),
            (program_files / 'Microsoft', f'jdk*/bin/{exe}'),
            (program_files / 'Amazon Corretto', f'*/bin/{exe}'),
            (program_files / 'Zulu', f'*/bin/{exe}'),
            (program_files / 'Huawei' / 'DevEco Studio', f'jbr/bin/{exe}'),
            (program_files / 'Huawei', f'*/jbr/bin/{exe}'),
            (program_files / 'JetBrains', f'*/jbr/bin/{exe}'),
            (program_files / 'Android' / 'Android Studio', f'jbr/bin/{exe}'),
        ])
        if local_app_data is not None:
            glob_specs.append((local_app_data / 'Programs', f'*/jbr/bin/{exe}'))
    elif plat == 'darwin':
        glob_specs.extend([
            (Path('/Library/Java/JavaVirtualMachines'), f'*/Contents/Home/bin/{exe}'),
            (Path('/opt/homebrew/opt'), f'openjdk*/bin/{exe}'),
            (Path('/usr/local/opt'), f'openjdk*/bin/{exe}'),
            (Path('/Applications/DevEco-Studio.app/Contents/jbr/Contents/Home/bin'), exe),
            (Path('/Applications/Android Studio.app/Contents/jbr/Contents/Home/bin'), exe),
        ])
    else:
        glob_specs.extend([
            (Path('/usr/lib/jvm'), f'*/bin/{exe}'),
            (Path('/usr/local/lib/jvm'), f'*/bin/{exe}'),
            (Path('/opt/java'), f'*/bin/{exe}'),
            (Path('/opt/jdk'), f'*/bin/{exe}'),
            (Path('/opt'), f'deveco*/jbr/bin/{exe}'),
        ])

    for base, pattern in glob_specs:
        try:
            if not base.is_dir():
                continue
            for match in sorted(base.glob(pattern), reverse=True):
                candidates.append(match)
        except OSError:
            continue
    return candidates


def discover_java(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    repo_root: str | Path | None = None,
    search_roots: Sequence[str | Path] | None = None,
    probe_version: bool = True,
    version_probe: Callable[[str, Mapping[str, str], float], tuple[bool, int | None, str | None]] | None = None,
    timeout_s: float = DEFAULT_JAVA_PROBE_TIMEOUT_S,
) -> dict[str, Any]:
    """Auto-discover a working Java 11+ binary across env vars, PATH, and standard OS JVM roots."""
    resolved_env = os.environ if env is None else env
    plat = _normalize_platform(platform_name)
    repo = _repo_root(repo_root)
    exe = 'java.exe' if plat == 'windows' else 'java'

    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(source: str, raw: str | Path | None) -> None:
        if raw is None:
            return
        text = str(raw).strip()
        if not text:
            return
        norm = os.path.normcase(text)
        if norm not in seen:
            seen.add(norm)
            candidates.append((source, text))

    factory_java = (resolved_env.get('FACTORY_JAVA') or '').strip()
    if factory_java:
        # Match tla_check.py: an explicit FACTORY_JAVA override takes sole precedence
        # so preflight never reports false-green when the override itself is broken.
        _add('env:FACTORY_JAVA', Path(factory_java).expanduser())
    else:
        java_home = (resolved_env.get('JAVA_HOME') or '').strip()
        if java_home:
            home_path = Path(java_home).expanduser()
            _add('env:JAVA_HOME', home_path / 'bin' / exe)
            if plat == 'windows':
                _add('env:JAVA_HOME', home_path / 'bin' / 'java')

        path_env = resolved_env.get('PATH')
        if path_env:
            which_java = shutil.which('java', path=path_env)
            if which_java:
                _add('PATH', which_java)

        if search_roots is not None:
            for raw_root in search_roots:
                p = Path(raw_root).expanduser()
                if p.is_file():
                    _add('auto_discovered', p)
                elif p.is_dir():
                    for rel in (
                        Path('bin') / exe,
                        Path('bin') / 'java',
                        Path('jbr') / 'bin' / exe,
                        Path('Contents') / 'Home' / 'bin' / 'java',
                    ):
                        cand = p / rel
                        if cand.is_file():
                            _add('auto_discovered', cand)
                    try:
                        for sub in sorted(p.iterdir(), reverse=True):
                            if not sub.is_dir():
                                continue
                            for rel in (
                                Path('bin') / exe,
                                Path('bin') / 'java',
                                Path('jbr') / 'bin' / exe,
                                Path('Contents') / 'Home' / 'bin' / 'java',
                            ):
                                cand = sub / rel
                                if cand.is_file():
                                    _add('auto_discovered', cand)
                    except OSError:
                        pass
        else:
            for cand in _default_java_search_roots(plat, resolved_env, repo):
                _add('auto_discovered', cand)

    prober = version_probe or _default_java_version_probe
    too_old: tuple[str, str, int] | None = None
    explicit_error: str | None = None

    for source, cand_str in candidates:
        cand_path = Path(cand_str)
        if not cand_path.is_file():
            if source == 'env:FACTORY_JAVA':
                explicit_error = 'FACTORY_JAVA points to a path that does not exist.'
            continue
        if not probe_version:
            return {
                'id': 'java',
                'label': f'Java {MIN_JAVA_MAJOR}+ Runtime',
                'status': 'ok',
                'ok': True,
                'required': True,
                'source': source,
                'resolved': str(cand_path),
                'version': None,
                'summary': f'Java binary found via {source}.',
                'remediation': None,
                'error_code': None,
            }
        ok, major, err = prober(str(cand_path), resolved_env, timeout_s)
        if ok:
            ver_label = f'Java {major}' if major is not None else 'Java 11+'
            return {
                'id': 'java',
                'label': f'Java {MIN_JAVA_MAJOR}+ Runtime',
                'status': 'ok',
                'ok': True,
                'required': True,
                'source': source,
                'resolved': str(cand_path),
                'version': str(major) if major is not None else None,
                'summary': f'{ver_label} ready ({source}).',
                'remediation': None,
                'error_code': None,
            }
        if major is not None and major < MIN_JAVA_MAJOR and too_old is None:
            too_old = (source, str(cand_path), major)
        elif source == 'env:FACTORY_JAVA' and err:
            explicit_error = f'FACTORY_JAVA could not be verified: {err}.'

    if too_old is not None:
        source, cand_str, major = too_old
        return {
            'id': 'java',
            'label': f'Java {MIN_JAVA_MAJOR}+ Runtime',
            'status': 'invalid',
            'ok': False,
            'required': True,
            'source': source,
            'resolved': cand_str,
            'version': str(major),
            'summary': f'Found Java {major} ({source}), but Java {MIN_JAVA_MAJOR}+ is required for TLC.',
            'remediation': _java_remediation(plat, found_major=major),
            'error_code': 'planner_java_unavailable',
        }

    return {
        'id': 'java',
        'label': f'Java {MIN_JAVA_MAJOR}+ Runtime',
        'status': 'missing' if not explicit_error else 'invalid',
        'ok': False,
        'required': True,
        'source': 'env:FACTORY_JAVA' if explicit_error else 'none',
        'resolved': None,
        'version': None,
        'summary': explicit_error or f'Java {MIN_JAVA_MAJOR}+ runtime not found on PATH or standard JVM locations.',
        'remediation': _java_remediation(plat),
        'error_code': 'planner_java_unavailable',
    }


def _default_tla_search_roots(plat: str, env: Mapping[str, str], repo: Path) -> list[tuple[str, Path]]:
    home = Path(env.get('HOME') or env.get('USERPROFILE') or Path.home()).expanduser()
    items: list[tuple[str, Path]] = [
        ('repo_relative', repo / 'third_party' / 'tlaplus' / 'tla2tools.jar'),
        ('repo_relative', repo / 'tools' / 'tla2tools.jar'),
        ('repo_relative', repo / 'tools' / 'tlaplus' / 'tla2tools.jar'),
        ('repo_relative', repo / 'jiuwenswarm' / 'factory' / 'tla' / 'tla2tools.jar'),
        ('auto_discovered', home / '.local' / 'share' / 'tlaplus' / 'tla2tools.jar'),
        ('auto_discovered', home / '.tlaplus' / 'tla2tools.jar'),
    ]
    if plat == 'windows':
        pf = Path(env.get('ProgramFiles') or 'C:/Program Files')
        items.extend([
            ('auto_discovered', pf / 'TLA+ Toolbox' / 'tla2tools.jar'),
            ('auto_discovered', pf / 'tlaplus' / 'tla2tools.jar'),
        ])
    elif plat == 'darwin':
        items.extend([
            ('auto_discovered', Path('/opt/homebrew/share/tlaplus/tla2tools.jar')),
            ('auto_discovered', Path('/usr/local/share/tlaplus/tla2tools.jar')),
            ('auto_discovered', Path('/Applications/TLA+ Toolbox.app/Contents/Eclipse/tla2tools.jar')),
        ])
    else:
        items.extend([
            ('auto_discovered', Path('/usr/share/java/tla2tools.jar')),
            ('auto_discovered', Path('/usr/local/share/tlaplus/tla2tools.jar')),
            ('auto_discovered', Path('/opt/tlaplus/tla2tools.jar')),
        ])
    return items


def discover_tla2tools(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    repo_root: str | Path | None = None,
    search_roots: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Auto-discover ``tla2tools.jar`` via ``FACTORY_TLA2TOOLS``, repo-relative paths, or tool roots."""
    resolved_env = os.environ if env is None else env
    plat = _normalize_platform(platform_name)
    repo = _repo_root(repo_root)

    candidates: list[tuple[str, Path]] = []
    explicit_raw = (resolved_env.get('FACTORY_TLA2TOOLS') or '').strip()
    if explicit_raw:
        # Explicit FACTORY_TLA2TOOLS takes sole precedence to match tla_check.py.
        candidates.append(('env:FACTORY_TLA2TOOLS', Path(explicit_raw).expanduser()))
    elif search_roots is not None:
        for raw in search_roots:
            p = Path(raw).expanduser()
            if p.suffix.lower() == '.jar':
                candidates.append(('auto_discovered', p))
            else:
                candidates.append(('auto_discovered', p / 'tla2tools.jar'))
                candidates.append(('auto_discovered', p / 'third_party' / 'tlaplus' / 'tla2tools.jar'))
    else:
        candidates.extend(_default_tla_search_roots(plat, resolved_env, repo))

    empty_found: tuple[str, Path] | None = None
    explicit_missing = False
    for source, path in candidates:
        try:
            if path.is_file():
                if path.stat().st_size > 0:
                    return {
                        'id': 'tla2tools',
                        'label': 'TLA+ Model Checker (tla2tools.jar)',
                        'status': 'ok',
                        'ok': True,
                        'required': True,
                        'source': source,
                        'resolved': str(path.resolve()),
                        'version': None,
                        'summary': f'tla2tools.jar ready ({source}).',
                        'remediation': None,
                        'error_code': None,
                    }
                if empty_found is None:
                    empty_found = (source, path)
            elif source == 'env:FACTORY_TLA2TOOLS':
                explicit_missing = True
        except OSError:
            if source == 'env:FACTORY_TLA2TOOLS':
                explicit_missing = True

    if empty_found is not None:
        source, path = empty_found
        return {
            'id': 'tla2tools',
            'label': 'TLA+ Model Checker (tla2tools.jar)',
            'status': 'invalid',
            'ok': False,
            'required': True,
            'source': source,
            'resolved': str(path),
            'version': None,
            'summary': 'Found tla2tools.jar, but the file is empty (0 bytes).',
            'remediation': _tla_remediation(plat),
            'error_code': 'planner_tlc_unavailable',
        }

    return {
        'id': 'tla2tools',
        'label': 'TLA+ Model Checker (tla2tools.jar)',
        'status': 'missing',
        'ok': False,
        'required': True,
        'source': 'env:FACTORY_TLA2TOOLS' if explicit_missing else 'none',
        'resolved': None,
        'version': None,
        'summary': (
            'FACTORY_TLA2TOOLS points to a missing tla2tools.jar file.'
            if explicit_missing
            else 'tla2tools.jar was not found in third_party/tlaplus/ or standard tool directories.'
        ),
        'remediation': _tla_remediation(plat),
        'error_code': 'planner_tlc_unavailable',
    }


def discover_ontology(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Auto-discover ``system-ontology`` root containing ``compiler/intent_compile.py``."""
    resolved_env = os.environ if env is None else env
    plat = _normalize_platform(platform_name)
    repo = _repo_root(repo_root)

    candidates: list[tuple[str, Path]] = []
    explicit_raw = (resolved_env.get('FACTORY_ONTOLOGY_DIR') or '').strip()
    if explicit_raw:
        # Explicit FACTORY_ONTOLOGY_DIR takes sole precedence to match intent_compiler.py.
        candidates.append(('env:FACTORY_ONTOLOGY_DIR', Path(explicit_raw).expanduser()))
    else:
        candidates.append(('repo_relative', repo / 'system-ontology'))
        candidates.append(('repo_relative', Path(__file__).resolve().parent / 'system_ontology'))

    incomplete_dir: tuple[str, Path] | None = None
    explicit_missing = False
    for source, root_path in candidates:
        try:
            if root_path.is_dir():
                cli = root_path / 'compiler' / 'intent_compile.py'
                if cli.is_file():
                    return {
                        'id': 'ontology',
                        'label': 'System Ontology Root',
                        'status': 'ok',
                        'ok': True,
                        'required': True,
                        'source': source,
                        'resolved': str(root_path.resolve()),
                        'version': None,
                        'summary': f'System Ontology compiler ready ({source}).',
                        'remediation': None,
                        'error_code': None,
                    }
                if incomplete_dir is None:
                    incomplete_dir = (source, root_path)
            elif source == 'env:FACTORY_ONTOLOGY_DIR':
                explicit_missing = True
        except OSError:
            if source == 'env:FACTORY_ONTOLOGY_DIR':
                explicit_missing = True

    if incomplete_dir is not None:
        source, root_path = incomplete_dir
        return {
            'id': 'ontology',
            'label': 'System Ontology Root',
            'status': 'invalid',
            'ok': False,
            'required': True,
            'source': source,
            'resolved': str(root_path),
            'version': None,
            'summary': 'System Ontology directory exists but is missing compiler/intent_compile.py.',
            'remediation': _ontology_remediation(plat),
            'error_code': 'intent_ontology_not_ready',
        }

    return {
        'id': 'ontology',
        'label': 'System Ontology Root',
        'status': 'missing',
        'ok': False,
        'required': True,
        'source': 'env:FACTORY_ONTOLOGY_DIR' if explicit_missing else 'none',
        'resolved': None,
        'version': None,
        'summary': (
            'FACTORY_ONTOLOGY_DIR does not exist.'
            if explicit_missing
            else 'system-ontology directory was not found in this workspace.'
        ),
        'remediation': _ontology_remediation(plat),
        'error_code': 'intent_ontology_not_ready',
    }


def _select_model_endpoint(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    for key in _MODEL_ENDPOINT_ENV_KEYS:
        val = (env.get(key) or '').strip()
        if val:
            return f'env:{key}', val.rstrip('/')
    return None, None


def probe_model_endpoint(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    probe_network: bool = True,
    timeout_s: float = DEFAULT_ENDPOINT_TIMEOUT_S,
    opener: Callable[..., Any] | None = None,
    codex_bridge_url: str | None = None,
) -> dict[str, Any]:
    """Check model endpoint / Codex bridge configuration and fast non-blocking reachability."""
    resolved_env = os.environ if env is None else env
    plat = _normalize_platform(platform_name)

    source, url = _select_model_endpoint(resolved_env)
    if not url and codex_bridge_url:
        source, url = 'codex_bridge', codex_bridge_url.strip().rstrip('/')
    if not url:
        for cmd_key in _MODEL_CMD_ENV_KEYS:
            if (resolved_env.get(cmd_key) or '').strip():
                return {
                    'id': 'model_endpoint',
                    'label': 'Model / Agent Endpoint',
                    'status': 'ok',
                    'ok': True,
                    'required': True,
                    'source': f'env:{cmd_key}',
                    'resolved': cmd_key,
                    'version': None,
                    'summary': f'Custom model command configured via {cmd_key}.',
                    'remediation': None,
                    'error_code': None,
                }
        codex_home = (resolved_env.get('CODEX_HOME') or '').strip()
        if codex_home:
            auth_file = Path(codex_home).expanduser() / 'auth.json'
            if auth_file.is_file() and auth_file.stat().st_size > 0:
                return {
                    'id': 'model_endpoint',
                    'label': 'Model / Agent Endpoint',
                    'status': 'ok',
                    'ok': True,
                    'required': True,
                    'source': 'codex_subscription',
                    'resolved': 'codex:CODEX_HOME',
                    'version': None,
                    'summary': 'Codex subscription credentials found via CODEX_HOME.',
                    'remediation': None,
                    'error_code': None,
                }
        return {
            'id': 'model_endpoint',
            'label': 'Model / Agent Endpoint',
            'status': 'unconfigured',
            'ok': False,
            'required': True,
            'source': 'none',
            'resolved': None,
            'version': None,
            'summary': 'No model endpoint is configured (FACTORY_MODEL_URL / FACTORY_AGENT_OPENAI_BASE_URL / OPENAI_BASE_URL).',
            'remediation': _endpoint_remediation(plat, reason='unconfigured'),
            'error_code': 'model_endpoint_unavailable',
        }

    try:
        parsed = urlsplit(url)
    except ValueError:
        parsed = None

    if parsed is None or parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        return {
            'id': 'model_endpoint',
            'label': 'Model / Agent Endpoint',
            'status': 'invalid',
            'ok': False,
            'required': True,
            'source': source or 'env',
            'resolved': None,
            'version': None,
            'summary': f'Invalid model endpoint URL configured via {source}.',
            'remediation': _endpoint_remediation(plat, reason='invalid_url'),
            'error_code': 'model_endpoint_unavailable',
        }

    host_port = f'{parsed.hostname}:{parsed.port}' if parsed.port else parsed.hostname
    safe_url = f'{parsed.scheme}://{host_port}{parsed.path or ""}'
    if not probe_network:
        return {
            'id': 'model_endpoint',
            'label': 'Model / Agent Endpoint',
            'status': 'ok',
            'ok': True,
            'required': True,
            'source': source or 'env',
            'resolved': safe_url,
            'version': None,
            'summary': f'Model endpoint configured at {host_port} ({source}).',
            'remediation': None,
            'error_code': None,
        }

    http_open = opener or urlopen
    api_key = (
        resolved_env.get('FACTORY_AGENT_API_KEY')
        or resolved_env.get('FACTORY_REVIEW_API_KEY')
        or resolved_env.get('OPENAI_API_KEY')
        or ''
    ).strip()
    if not api_key:
        for file_key in ('FACTORY_AGENT_API_KEY_FILE', 'FACTORY_REVIEW_API_KEY_FILE', 'OPENAI_API_KEY_FILE'):
            raw_path = (resolved_env.get(file_key) or '').strip()
            if not raw_path:
                continue
            try:
                token_path = Path(raw_path).expanduser()
                if token_path.is_file():
                    api_key = token_path.read_text(encoding='utf-8').strip()
                    if api_key:
                        break
            except OSError:
                continue
    headers = {'Accept': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'

    probe_urls = [f'{url}/models']
    if parsed.path and parsed.path not in {'', '/'}:
        origin = f'{parsed.scheme}://{host_port}'
        probe_urls.extend([f'{origin}/healthz', f'{origin}/health', origin])
    else:
        probe_urls.extend([f'{url}/healthz', f'{url}/health', url])

    deadline = time.monotonic() + max(0.2, float(timeout_s))
    last_http_status: int | None = None
    last_reason = 'unreachable'

    for probe_url in probe_urls:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            last_reason = 'timed_out'
            break
        req = UrlRequest(probe_url, headers=headers, method='GET')
        try:
            with http_open(req, timeout=min(remaining, float(timeout_s))) as resp:
                status_code = getattr(resp, 'status', 200)
                if 200 <= status_code < 400:
                    return {
                        'id': 'model_endpoint',
                        'label': 'Model / Agent Endpoint',
                        'status': 'ok',
                        'ok': True,
                        'required': True,
                        'source': source or 'env',
                        'resolved': safe_url,
                        'version': None,
                        'summary': f'Model endpoint reachable at {host_port} ({source}).',
                        'remediation': None,
                        'error_code': None,
                    }
        except HTTPError as exc:
            last_http_status = exc.code
            if exc.code in {401, 403}:
                return {
                    'id': 'model_endpoint',
                    'label': 'Model / Agent Endpoint',
                    'status': 'invalid',
                    'ok': False,
                    'required': True,
                    'source': source or 'env',
                    'resolved': safe_url,
                    'version': None,
                    'summary': f'Model endpoint at {host_port} rejected authentication (HTTP {exc.code}).',
                    'remediation': _endpoint_remediation(plat, reason='auth_failed', host_port=host_port, http_status=exc.code),
                    'error_code': 'model_endpoint_unavailable',
                }
            if exc.code in {404, 405}:
                continue
            last_reason = f'HTTP {exc.code}'
            break
        except (URLError, TimeoutError, OSError) as exc:
            reason_obj = getattr(exc, 'reason', exc)
            last_reason = str(reason_obj or type(exc).__name__)
            break

    detail_note = (
        f'timed out after {timeout_s:.1f}s'
        if 'timed out' in last_reason.lower() or last_reason == 'timed_out'
        else f'returned HTTP {last_http_status}'
        if last_http_status is not None
        else 'refused or unreachable'
    )
    return {
        'id': 'model_endpoint',
        'label': 'Model / Agent Endpoint',
        'status': 'unreachable',
        'ok': False,
        'required': True,
        'source': source or 'env',
        'resolved': safe_url,
        'version': None,
        'summary': f'Model endpoint at {host_port} is unreachable ({detail_note}).',
        'remediation': _endpoint_remediation(plat, reason='unreachable', host_port=host_port),
        'error_code': 'model_endpoint_unavailable',
    }


def run_preflight(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    repo_root: str | Path | None = None,
    java_search_roots: Sequence[str | Path] | None = None,
    tla_search_roots: Sequence[str | Path] | None = None,
    probe_java_version: bool = True,
    java_version_probe: Callable[[str, Mapping[str, str], float], tuple[bool, int | None, str | None]] | None = None,
    probe_network: bool = True,
    timeout_s: float = DEFAULT_ENDPOINT_TIMEOUT_S,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run all fresh-laptop readiness probes concurrently and return ``factory.preflight/1``."""
    resolved_env = os.environ if env is None else env
    plat = _normalize_platform(platform_name)
    now = time.time()

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='factory-preflight') as pool:
        f_java = pool.submit(
            discover_java,
            resolved_env,
            platform_name=plat,
            repo_root=repo_root,
            search_roots=java_search_roots,
            probe_version=probe_java_version,
            version_probe=java_version_probe,
            timeout_s=max(DEFAULT_JAVA_PROBE_TIMEOUT_S, timeout_s),
        )
        f_tla = pool.submit(
            discover_tla2tools,
            resolved_env,
            platform_name=plat,
            repo_root=repo_root,
            search_roots=tla_search_roots,
        )
        f_onto = pool.submit(
            discover_ontology,
            resolved_env,
            platform_name=plat,
            repo_root=repo_root,
        )
        f_endpoint = pool.submit(
            probe_model_endpoint,
            resolved_env,
            platform_name=plat,
            probe_network=probe_network,
            timeout_s=timeout_s,
            opener=opener,
        )
        checks = [f_java.result(), f_tla.result(), f_onto.result(), f_endpoint.result()]

    blocking = [c for c in checks if c['required'] and not c['ok']]
    remediations = [
        {
            'id': c['id'],
            'code': c['error_code'],
            'title': c['label'],
            'status': c['status'],
            'message': c['summary'],
            'action': c['remediation'] or c['summary'],
        }
        for c in checks
        if not c['ok']
    ]
    all_ok = len(blocking) == 0
    summary = (
        'All fresh-install prerequisites (Java 11+, tla2tools.jar, System Ontology, model endpoint) are ready.'
        if all_ok
        else 'Action required before running waves: ' + '; '.join(c['label'] for c in blocking) + '.'
    )
    return {
        'schema': PREFLIGHT_SCHEMA,
        'ok': all_ok,
        'status': 'ready' if all_ok else 'action_required',
        'platform': plat,
        'checked_at': now,
        'checked_at_iso': _iso_utc(now),
        'summary': summary,
        'blocking_issues': blocking,
        'checks': checks,
        'remediations': remediations,
    }


def remediation_for_error(
    error_code_or_text: str | None,
    *,
    platform_name: str | None = None,
) -> str | None:
    """Map prerequisite failure codes or raw errors to plain-English actionable remediation."""
    text = str(error_code_or_text or '').strip().lower()
    if not text:
        return None
    plat = _normalize_platform(platform_name)
    if 'planner_java_unavailable' in text or 'factory_java' in text or 'java 11' in text:
        return _java_remediation(plat)
    if 'planner_tlc_unavailable' in text or 'factory_tla2tools' in text or 'tla2tools' in text:
        return _tla_remediation(plat)
    if 'intent_ontology_not_ready' in text or 'factory_ontology_dir' in text or 'system-ontology' in text:
        return _ontology_remediation(plat)
    if (
        'model_endpoint_unavailable' in text
        or 'factory_agent_openai_base_url' in text
        or 'factory_model_url' in text
        or 'openai_base_url' in text
    ):
        return _endpoint_remediation(plat, reason='unconfigured')
    if 'wave_executor_not_configured' in text:
        return (
            'No managed WaveExecutor is configured for this Cockpit server. '
            'Restart Cockpit with `--allow-writes` and configure `FACTORY_CONTINUOUS_RUN_ROOT` / '
            '`FACTORY_CONTINUOUS_RUN_EXECUTOR`, or run in intent-only mode with Studio intent service wired.'
        )
    return None
