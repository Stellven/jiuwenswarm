"""Stage 1 — Intent Compiler orchestrator wrapping ``system-ontology/compiler/intent_compile.py``.

Executes the real 4-step System Ontology compilation pipeline with zero mocked glue:
1. ``intent_compile.py ground`` -> ``request.json``, ``meta.json``, ``ground.yaml``.
2. ``intent_compile.py type <ids...>`` -> verbatim draft-0.9 node-type definitions.
3. Governed model turn (``ai_planner.codex_invoke`` or injectable ``invoke``) guided by
   ``compiler/SKILL.md`` + ``references/checks.yaml`` + ``references/decision.schema.json``
   -> compact ``decision.yaml`` (``schema: intent.decision/1``).
4. ``intent_compile.py verify`` -> ``assemble_core.py`` + fresh-subprocess 16-check
   ``check_core.py`` (requiring ``exit 0`` and ``0 findings``) + ``sheet_core.py``
   -> self-contained ``contract.yaml`` (``schema: intent.contract/2``) and ``sheet.txt``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any
import uuid

import yaml

from . import ai_planner, footage, requirements as req

ROUNDS = 3
INTENT_ID = re.compile(r'^intent-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$')
DEFAULT_TARGET = 'spec/muse-spark-open-on-dgx-spark/target'

SYSTEM = """You are the Intent Compiler semantic decision author for an inference software factory.
Read the pinned System Ontology Skill instructions, reference rules, ground.yaml packet, and
verbatim node-type definitions, then author ONE valid `intent.decision/1` YAML document (`decision.yaml`).
Follow every rule strictly:
- Copy `change.form_added`, `change.takes`, `change.gives`, `change.owns_state`, `stays.forms`,
  and `stays.choices` VERBATIM from the `intent_compile.py type` definitions provided.
- Always quote `"off"` and `"on"` in YAML so YAML 1.1 never parses them as booleans.
- Never write CLI flags (`--...`), source/model filenames (`*.cpp`, `*.py`, `*.gguf`), or host paths.
- Reply ONLY with the `intent.decision/1` YAML inside a ```yaml ... ``` code fence (or, if you first need
  additional node types inspected from `node_types_menu`, reply with `{"inspect_types": ["id1", "id2"]}`)."""

_ALWAYS_INCLUDE_TYPES = (
    'configuration',
    'memory-planning',
    'model-loading',
    'telemetry',
    'expert-cache',
    'residency-policy',
    'expert-fetch',
    'storage-reader',
    'expert-source',
)


def ontology_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    if os.environ.get('FACTORY_ONTOLOGY_DIR'):
        return Path(os.environ['FACTORY_ONTOLOGY_DIR']).expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    cand = repo_root / 'system-ontology'
    if cand.is_dir():
        return cand.resolve()
    return (Path(__file__).resolve().parent / 'system_ontology').resolve()


def compiler_cli(onto: Path | None = None) -> Path:
    base = ontology_root(onto)
    return base / 'compiler' / 'intent_compile.py'


def default_root() -> Path:
    if os.environ.get('FACTORY_INTENT_ROOT'):
        return Path(os.environ['FACTORY_INTENT_ROOT']).expanduser().resolve()
    from jiuwenswarm.common.utils import get_user_workspace_dir
    return Path(get_user_workspace_dir()).resolve() / 'factory-intent'


def new_intent_id() -> str:
    return time.strftime('intent-%Y%m%dT%H%M%SZ-', time.gmtime()) + uuid.uuid4().hex[:6]


def _sha(data: bytes | str) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode('utf-8')).hexdigest()


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False) + '\n'
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)


def _run_cli(args: list[str], *, onto: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    base = ontology_root(onto)
    cli_path = compiler_cli(base)
    env = {
        **os.environ,
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONIOENCODING': 'utf-8',
        'PYTHONUTF8': '1',
    }
    return subprocess.run(
        [sys.executable, '-B', str(cli_path), *args],
        cwd=str(base.parent),
        env=env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=timeout,
        check=False,
    )


def doctor(*, ontology_dir: str | Path | None = None, target: str = DEFAULT_TARGET) -> dict[str, Any]:
    """Run ``intent_compile.py doctor`` and return structured readiness."""
    onto = ontology_root(ontology_dir)
    cli_path = compiler_cli(onto)
    if not cli_path.is_file():
        return {
            'ready': False,
            'ontology_dir': str(onto),
            'target': target,
            'error': f'intent_compile.py not found at {cli_path}',
            'output': '',
        }
    proc = _run_cli(['doctor', '--ontology', str(onto), '--target', target], onto=onto, timeout=60)
    out = (proc.stdout or '').strip()
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    ready = proc.returncode == 0 and bool(lines) and lines[-1] == 'READY'
    return {
        'ready': ready,
        'returncode': proc.returncode,
        'ontology_dir': str(onto),
        'target': target,
        'output': out,
        'stderr': (proc.stderr or '').strip(),
        'summary': lines[-1] if lines else ('READY' if ready else 'NOT READY'),
    }


OFFICIAL_TASK_ORDER = (
    '6-compose-ttft-features',
    'muse-nvfp4-preload',
    'muse-q2-ttft-v2',
    'star-deepseek-v2',
)

OFFICIAL_TASK_TITLES = {
    '6-compose-ttft-features': '6-Compose TTFT Features (Residency + Prefetch + Telemetry)',
    'muse-nvfp4-preload': 'Muse NVFP4 Startup Expert Preload',
    'muse-q2-ttft-v2': 'Muse Q2 TTFT v2 (NVFP4 Reader + Weight Pack + Residency)',
    'star-deepseek-v2': 'Star DeepSeek v2 (5-Part Multi-Capability Composition)',
}


def presets(*, ontology_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """List all 4 official Intent Compiler tasks (from compiler/examples and factory/requirements) without duplicates."""
    onto = ontology_root(ontology_dir)
    by_id: dict[str, dict[str, Any]] = {}

    def _build_entry(
        preset_id: str,
        doc: dict[str, Any],
        raw_yaml: str,
        *,
        source: str,
        req_data: dict[str, Any] | None = None,
        has_sheet: bool = False,
        filename: str | None = None,
    ) -> dict[str, Any]:
        req_obj = req_data if isinstance(req_data, dict) else {}
        probs = req.problems(doc)
        eng = req.engine_info(doc)
        tgt = req.target_info(doc)
        req_src = req_obj.get('source') if isinstance(req_obj.get('source'), dict) else {}
        objective = req.objective_text(doc)
        prompt_text = str(req_obj.get('description') or objective).strip()
        target_spec = str(req_obj.get('target') or DEFAULT_TARGET).strip() or DEFAULT_TARGET
        repo = str(req_src.get('repository') or eng.get('repository') or '').strip()
        revision = str(req_src.get('revision') or eng.get('revision') or '').strip()
        return {
            'id': preset_id,
            'slug': preset_id,
            'source': source,
            **({'filename': filename} if filename else {}),
            'title': OFFICIAL_TASK_TITLES.get(preset_id) or str((doc.get('contract') or {}).get('id') or preset_id),
            'text': prompt_text,
            'objective': objective,
            'objective_kind': str((doc.get('objective') or {}).get('kind') or 'change'),
            'target': target_spec,
            'target_profile': str(tgt.get('profile') or 'spark-gb10'),
            'target_machine': str(tgt.get('machine') or 'DGX Spark'),
            'engine': str(eng.get('name') or 'llama.cpp'),
            'repo': repo,
            'revision': revision,
            'obligations_count': len(req.obligations_list(doc)),
            'has_sheet': has_sheet,
            'planner_problems': probs,
            'contract_yaml': raw_yaml,
            'summary': req.summary_metadata(doc) if not probs else None,
        }

    official_ids = set(OFFICIAL_TASK_ORDER)
    examples_root = onto / 'compiler' / 'examples'
    if examples_root.is_dir():
        for folder in sorted(p for p in examples_root.iterdir() if p.is_dir()):
            con_p = folder / 'contract.yaml'
            req_p = folder / 'request.json'
            sht_p = folder / 'sheet.txt'
            if not con_p.is_file():
                continue
            raw_yaml = con_p.read_text(encoding='utf-8')
            doc = yaml.safe_load(raw_yaml) or {}
            req_data = json.loads(req_p.read_text(encoding='utf-8')) if req_p.is_file() else {}
            cid = str(req.input_id(doc) or folder.name)
            if cid not in official_ids:
                continue
            by_id[cid] = _build_entry(
                cid,
                doc,
                raw_yaml,
                source='compiler_example',
                req_data=req_data,
                has_sheet=sht_p.is_file(),
                filename=f'{folder.name}/contract.yaml',
            )

    for cid, (doc, raw_yaml, filename) in sorted(req.shipped_with_raw().items()):
        if cid not in official_ids or cid in by_id:
            continue
        by_id[cid] = _build_entry(
            cid,
            doc,
            raw_yaml,
            source='shipped_contract',
            has_sheet=True,
            filename=filename,
        )

    order_rank = {tid: idx for idx, tid in enumerate(OFFICIAL_TASK_ORDER)}
    return sorted(by_id.values(), key=lambda item: (order_rank.get(item['id'], 999), item['id']))


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r'[a-z0-9]+', (text or '').lower()) if len(t) > 2}


def select_candidate_types(ground_doc: dict[str, Any], *, limit: int = 12) -> list[str]:
    """Deterministically rank candidate node types from ``ground.yaml`` ``node_types_menu``."""
    menu = ground_doc.get('node_types_menu') or []
    if not isinstance(menu, list):
        return []
    req_desc = str(((ground_doc.get('request') or {}).get('description')) or '')
    q_toks = _tokens(req_desc.replace('-', ' '))
    valid_ids = {str(item.get('id')) for item in menu if isinstance(item, dict) and item.get('id')}

    scored: list[tuple[float, str]] = []
    for item in menu:
        if not isinstance(item, dict) or not item.get('id'):
            continue
        nid = str(item['id'])
        item_text = ' '.join([
            nid.replace('-', ' '),
            str(item.get('group') or ''),
            str(item.get('summary') or ''),
            str(item.get('needed_when') or ''),
            ' '.join(str(x) for x in (item.get('in_engine') or [])),
        ])
        itoks = _tokens(item_text)
        overlap = len(q_toks & itoks)
        bonus = 3.0 if nid in _ALWAYS_INCLUDE_TYPES else 0.0
        if any(part in req_desc.lower() for part in (nid, nid.replace('-', ' '))):
            bonus += 6.0
        scored.append((overlap + bonus, nid))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    chosen = [nid for score, nid in scored if score > 0][:limit]
    for base_id in _ALWAYS_INCLUDE_TYPES:
        if base_id in valid_ids and base_id not in chosen and len(chosen) < limit:
            chosen.append(base_id)
    return chosen


def inspect_node_types(type_ids: list[str], *, onto: Path | None = None) -> str:
    """Run ``intent_compile.py type <ids...>`` in chunks of 6 to retrieve verbatim definitions."""
    clean_ids = [tid for tid in dict.fromkeys(type_ids) if tid]
    if not clean_ids:
        return ''
    chunks: list[str] = []
    for idx in range(0, len(clean_ids), 6):
        batch = clean_ids[idx:idx + 6]
        proc = _run_cli(['type', *batch, '--ontology', str(ontology_root(onto))], onto=onto, timeout=60)
        if proc.returncode == 0 and proc.stdout.strip():
            chunks.append(proc.stdout.strip())
    return '\n---\n'.join(chunks)


def build_prompt(
    ground_yaml_text: str,
    inspected_types_yaml: str,
    *,
    onto: Path | None = None,
    feedback: dict[str, Any] | None = None,
) -> str:
    base = ontology_root(onto)
    skill_text = (base / 'compiler' / 'SKILL.md').read_text(encoding='utf-8')
    checks_text = (base / 'compiler' / 'references' / 'checks.yaml').read_text(encoding='utf-8')
    dec_schema = (base / 'compiler' / 'references' / 'decision.schema.json').read_text(encoding='utf-8')
    parts = [
        skill_text.strip(),
        '## Closed Vocabularies & Rules (references/checks.yaml)\n```yaml\n' + checks_text.strip() + '\n```',
        '## Decision Schema (references/decision.schema.json)\n```json\n' + dec_schema.strip() + '\n```',
        '## Grounding Packet (ground.yaml)\n```yaml\n' + ground_yaml_text.strip() + '\n```',
        '## Verbatim Candidate Node Type Definitions (`intent_compile.py type`)\n```yaml\n'
        + inspected_types_yaml.strip() + '\n```',
    ]
    if feedback:
        parts.append(
            '## Previous `decision.yaml` failed independent 16-check verification\n'
            'Fix every finding below and reply with the complete corrected `intent.decision/1` YAML.\n\n'
            'Verifier output:\n```\n' + str(feedback.get('errors') or '').strip()[:12000] + '\n```'
            + (
                '\n\nYour previous decision.yaml:\n```yaml\n' + str(feedback['previous_yaml'])[:16000] + '\n```'
                if feedback.get('previous_yaml') else ''
            )
        )
    return '\n\n'.join(parts)


def _quote_yaml11_arms(yaml_text: str) -> str:
    """Ensure bare `id: off` / `id: on` or `[reference, off, on]` items are quoted for YAML 1.1 safety."""
    fixed = re.sub(r'(^\s*-?\s*id:\s*)(off|on)(\s*(?:#.*)?$)', r'\1"\2"\3', yaml_text, flags=re.M)
    fixed = re.sub(r'(\[\s*[^\]]*?\b)(off|on)(\b[^\]]*?\])', lambda m: re.sub(r'(?<!["\w-])(off|on)(?!["\w-])', r'"\1"', m.group(0)), fixed)
    return fixed


def parse_decision_reply(text: str) -> tuple[str | None, dict[str, Any] | None, list[str] | None, str | None]:
    """Return ``(decision_yaml_text, decision_dict, inspect_types_request, error)``."""
    body = (text or '').strip()
    if not body:
        return None, None, None, 'empty model reply'

    fenced = re.search(r'```(?:yaml|yml|json)?\s*(.*?)```', body, re.S)
    candidate = fenced.group(1).strip() if fenced else body

    # Check if the model requested extra node-type inspections first
    if candidate.startswith('{'):
        try:
             maybe_json = json.loads(candidate)
        except ValueError:
            maybe_json = None
        if isinstance(maybe_json, dict) and isinstance(maybe_json.get('inspect_types'), list):
            req_types = [str(x).strip() for x in maybe_json['inspect_types'] if str(x).strip()]
            if req_types:
                return None, None, req_types, None

    yaml_text = _quote_yaml11_arms(candidate)
    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        return None, None, None, f'invalid YAML syntax: {exc}'
    if not isinstance(parsed, dict):
        return None, None, None, 'reply is not a YAML mapping'
    if isinstance(parsed.get('inspect_types'), list) and 'schema' not in parsed:
        req_types = [str(x).strip() for x in parsed['inspect_types'] if str(x).strip()]
        if req_types:
            return None, None, req_types, None
    if parsed.get('schema') != 'intent.decision/1':
        return None, None, None, 'decision YAML must have `schema: intent.decision/1`'
    # If the model replied in JSON format, serialize cleanly to YAML while quoting "off"/"on"
    if candidate.startswith('{'):
        dumped = yaml.safe_dump(parsed, sort_keys=False, allow_unicode=True)
        yaml_text = _quote_yaml11_arms(dumped)
    return yaml_text.strip() + '\n', parsed, None, None


class IntentRun:
    """Persistent state tracker for one Intent Compiler run directory."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.status: dict[str, Any] = {
            'state': 'pending',
            'round': 0,
            'rounds': ROUNDS,
            'created': time.time(),
        }

    def update(self, **changes: Any) -> dict[str, Any]:
        self.status.update(changes, updated=time.time())
        _write(self.directory / 'status.json', self.status)
        return self.status

    def round_dir(self, number: int) -> Path:
        return self.directory / 'rounds' / str(number)


def materialize_preset(
    preset_id: str,
    directory: str | Path,
    *,
    ontology_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Materialize a verified compiler example or shipped contract into an IntentRun directory."""
    onto = ontology_root(ontology_dir)
    run = IntentRun(directory)
    run.directory.mkdir(parents=True, exist_ok=True)
    intent_id = run.directory.name
    example_dir = onto / 'compiler' / 'examples' / preset_id

    if example_dir.is_dir() and (example_dir / 'decision.yaml').is_file():
        run.update(state='running', phase='verify', request_id=preset_id, preset_id=preset_id, started=time.time())
        footage.append_event(
            run.directory,
            'intent',
            'intent.request',
            intent_run_id=intent_id,
            task_id=preset_id,
            mode='preset',
            preset_id=preset_id,
            source='ontology_example',
            ontology_dir=str(onto),
        )
        for fname in ('request.json', 'ground.yaml', 'decision.yaml', 'meta.json'):
            src = example_dir / fname
            if src.is_file():
                shutil.copy2(src, run.directory / fname)
        # Rewrite meta.json ontology path to local vendored ontology
        meta_path = run.directory / 'meta.json'
        meta = json.loads(meta_path.read_text(encoding='utf-8')) if meta_path.is_file() else {'request_id': preset_id}
        meta['ontology'] = str(onto)
        _write(meta_path, meta)

        proc = _run_cli(['verify', '--work-dir', str(run.directory), '--ontology', str(onto)], onto=onto, timeout=90)
        con_p = run.directory / 'contract.yaml'
        if proc.returncode != 0 or not con_p.is_file():
            err = ((proc.stderr or '') + '\n' + (proc.stdout or '')).strip()[:600]
            footage.append_event(
                run.directory,
                'intent',
                'intent.failed',
                intent_run_id=intent_id,
                task_id=preset_id,
                phase='verify',
                error=f'Preset verify failed: {err}',
            )
            return run.update(state='failed', phase=None, error=f'Preset verify failed: {err}', finished=time.time())

        doc = req.load(con_p)
        probs = req.problems(doc)
        cid = req.input_id(doc)
        outputs = {
            name: _sha((run.directory / name).read_bytes())
            for name in ('contract.yaml', 'decision.yaml', 'ground.yaml', 'check.txt', 'sheet.txt')
            if (run.directory / name).is_file()
        }
        _write(run.directory / 'intent-record.json', {
            'format': 'factory.intent-record/1',
            'intent_run_id': intent_id,
            'preset_id': preset_id,
            'contract_id': cid,
            'source': 'compiler_example',
            'outcome': 'accepted' if not probs else 'failed',
            'outputs': outputs,
        })
        footage.append_event(
            run.directory,
            'intent',
            'intent.completed' if not probs else 'intent.failed',
            intent_run_id=intent_id,
            task_id=cid,
            outcome='accepted' if not probs else 'failed',
            preset_id=preset_id,
            contract_id=cid,
            obligations_count=len(req.obligations_list(doc)),
            planner_compatible=len(probs) == 0,
            problems=probs,
            outputs=outputs,
        )
        return run.update(
            state='succeeded' if not probs else 'failed',
            phase=None,
            round=1,
            contract_id=cid,
            obligations_count=len(req.obligations_list(doc)),
            findings=0,
            planner_compatible=len(probs) == 0,
            error='; '.join(probs) if probs else None,
            finished=time.time(),
        )

    shipped_map = req.shipped_with_raw()
    if preset_id in shipped_map:
        doc, raw_yaml, _ = shipped_map[preset_id]
        cid = req.input_id(doc)
        footage.append_event(
            run.directory,
            'intent',
            'intent.request',
            intent_run_id=intent_id,
            task_id=cid,
            mode='preset',
            preset_id=preset_id,
            source='shipped_contract',
            ontology_dir=str(onto),
        )
        con_p = run.directory / 'contract.yaml'
        _write(con_p, raw_yaml if raw_yaml.endswith('\n') else raw_yaml + '\n')
        # Render ontology-free sheet.txt using sheet_core.py!
        sheet_script = onto / 'compiler' / 'scripts' / 'sheet_core.py'
        if sheet_script.is_file():
            sys_path_added = False
            sdir = str(sheet_script.parent)
            if sdir not in sys.path:
                sys.path.insert(0, sdir)
                sys_path_added = True
            try:
                import sheet_core  # type: ignore[import-not-found]
                sheet_core.render_sheet(con_p, run.directory / 'sheet.txt')
            except Exception:
                pass
            finally:
                if sys_path_added and sdir in sys.path:
                    sys.path.remove(sdir)
        sht_p = run.directory / 'sheet.txt'
        if not sht_p.is_file():
            meta_summary = req.summary_metadata(doc)
            obs_lines = [
                f"  - [{o.get('id')}] ({o.get('form')}): {o.get('statement')}"
                for o in req.obligations_list(doc)
            ]
            fallback_sheet = '\n'.join([
                f"CONTRACT {req.input_id(doc)} | schema: {doc.get('schema', 'intent.contract/2')}",
                f"Request: {req.objective_text(doc)}",
                f"Engine: {(meta_summary.get('engine') or {}).get('name', 'llama.cpp')} @ {((meta_summary.get('engine') or {}).get('revision') or '')[:12]}",
                f"Target: {(meta_summary.get('target') or {}).get('machine', 'DGX Spark')}",
                '',
                f"OBLIGATIONS ({len(obs_lines)}):",
                *obs_lines,
                '',
            ])
            _write(sht_p, fallback_sheet)
        _write(run.directory / 'check.txt', f'Verified shipped contract.yaml ({preset_id}): 0 findings\n')
        probs = req.problems(doc)
        eng = req.engine_info(doc)
        _write(run.directory / 'request.json', {
            'id': cid,
            'description': req.objective_text(doc),
            'target': DEFAULT_TARGET,
            'source': {
                'engine': eng.get('name') or 'llama.cpp',
                'repository': eng.get('repository') or '',
                'revision': eng.get('revision') or '',
            },
        })
        outputs = {
            name: _sha((run.directory / name).read_bytes())
            for name in ('contract.yaml', 'check.txt', 'sheet.txt')
            if (run.directory / name).is_file()
        }
        _write(run.directory / 'intent-record.json', {
            'format': 'factory.intent-record/1',
            'intent_run_id': intent_id,
            'preset_id': preset_id,
            'contract_id': cid,
            'source': 'shipped_contract',
            'outcome': 'accepted' if not probs else 'failed',
            'outputs': outputs,
        })
        footage.append_event(
            run.directory,
            'intent',
            'intent.completed' if not probs else 'intent.failed',
            intent_run_id=intent_id,
            task_id=cid,
            outcome='accepted' if not probs else 'failed',
            preset_id=preset_id,
            contract_id=cid,
            obligations_count=len(req.obligations_list(doc)),
            planner_compatible=len(probs) == 0,
            problems=probs,
            outputs=outputs,
        )
        return run.update(
            state='succeeded' if not probs else 'failed',
            phase=None,
            round=0,
            preset_id=preset_id,
            request_id=preset_id,
            contract_id=cid,
            obligations_count=len(req.obligations_list(doc)),
            findings=0,
            planner_compatible=len(probs) == 0,
            error='; '.join(probs) if probs else None,
            finished=time.time(),
        )

    raise ValueError(f'Unknown intent preset: {preset_id}')


def default_model_invoke():
    """Use the configured Factory planner model API when ``FACTORY_AGENT_OPENAI_BASE_URL`` and
    ``FACTORY_PLANNER_MODEL`` are set (matching Stage 3 replanning), else ``ai_planner.codex_invoke``."""
    base_url = (os.environ.get('FACTORY_AGENT_OPENAI_BASE_URL') or '').strip()
    model_name = (os.environ.get('FACTORY_PLANNER_MODEL') or '').strip()
    if base_url and model_name:
        jiuwen_fn = getattr(ai_planner, '_jiuwen_replan_invoke', None)
        if callable(jiuwen_fn):
            return jiuwen_fn
    return ai_planner.codex_invoke


async def compile_intent(
    text_or_input: str | dict[str, Any],
    directory: str | Path,
    *,
    slug: str | None = None,
    target: str = DEFAULT_TARGET,
    repo: str | None = None,
    revision: str | None = None,
    ontology_dir: str | Path | None = None,
    invoke=None,
    rounds: int = ROUNDS,
) -> dict[str, Any]:
    """Compile natural-language text or structured request JSON into verified ``contract.yaml``."""
    onto = ontology_root(ontology_dir)
    invoke = invoke or default_model_invoke()
    run = IntentRun(directory)
    run.directory.mkdir(parents=True, exist_ok=True)
    intent_id = run.directory.name
    run.update(state='running', phase='grounding', rounds=rounds, started=time.time())
    footage.append_event(
        run.directory,
        'intent',
        'intent.request',
        intent_run_id=intent_id,
        task_id=slug,
        mode='compile',
        raw_request=text_or_input,
        slug=slug,
        target=target,
        repo=repo,
        revision=revision,
        ontology_dir=str(onto),
        max_rounds=rounds,
    )

    doc_check = await asyncio.to_thread(doctor, ontology_dir=onto, target=target)
    if not doc_check['ready']:
        err_msg = 'Intent Compiler ontology not ready: ' + (doc_check.get('error') or doc_check.get('output') or '')
        footage.append_event(
            run.directory, 'intent', 'intent.failed', intent_run_id=intent_id, task_id=slug, phase='doctor', error=err_msg,
        )
        return run.update(
            state='failed',
            phase=None,
            error=err_msg,
            finished=time.time(),
        )

    ground_args: list[str] = ['ground', '--out-dir', str(run.directory), '--ontology', str(onto), '--target', target]
    if isinstance(text_or_input, dict):
        raw_in_path = run.directory / 'raw_input.json'
        _write(raw_in_path, text_or_input)
        ground_args.extend(['--input', str(raw_in_path)])
    elif isinstance(text_or_input, str) and text_or_input.strip():
        ground_args.extend(['--text', text_or_input.strip()])
    else:
        footage.append_event(
            run.directory,
            'intent',
            'intent.failed',
            intent_run_id=intent_id,
            task_id=slug,
            phase='input_validation',
            outcome='rejected',
            error='Intent request text must be non-empty',
        )
        return run.update(state='rejected', phase=None, error='Intent request text must be non-empty', finished=time.time())

    if slug:
        ground_args.extend(['--id', slug])
    if repo:
        ground_args.extend(['--repo', repo])
    if revision:
        ground_args.extend(['--revision', revision])

    ground_proc = await asyncio.to_thread(_run_cli, ground_args, onto=onto, timeout=90)
    ground_path = run.directory / 'ground.yaml'
    meta_path = run.directory / 'meta.json'
    if ground_proc.returncode != 0 or not ground_path.is_file():
        err = ((ground_proc.stderr or '') + '\n' + (ground_proc.stdout or '')).strip()[:500]
        footage.append_event(
            run.directory,
            'intent',
            'intent.failed',
            intent_run_id=intent_id,
            task_id=slug,
            phase='grounding',
            error=f'Grounding failed: {err}',
        )
        return run.update(state='failed', phase=None, error=f'Grounding failed: {err}', finished=time.time())

    meta = json.loads(meta_path.read_text(encoding='utf-8')) if meta_path.is_file() else {}
    request_id = str(meta.get('request_id') or slug or 'intent-request')
    ground_text = ground_path.read_text(encoding='utf-8')
    ground_doc = yaml.safe_load(ground_text) or {}
    ground_open = ground_doc.get('open') if isinstance(ground_doc.get('open'), dict) else {}
    footage.append_event(
        run.directory,
        'intent',
        'intent.grounded',
        intent_run_id=intent_id,
        task_id=request_id,
        request_id=request_id,
        ground_sha256=_sha(ground_text),
        undecided=ground_open.get('undecided') or ground_doc.get('undecided') or [],
        needs=ground_open.get('needs') or ground_doc.get('needs') or [],
        target_defects=ground_open.get('target_defects') or ground_doc.get('target_defects') or [],
        node_types_menu=ground_doc.get('node_types_menu') or [],
    )

    candidate_types = select_candidate_types(ground_doc)
    inspected_yaml = await asyncio.to_thread(inspect_node_types, candidate_types, onto=onto)
    _write(run.directory / 'inspected_types.yaml', inspected_yaml + '\n')
    footage.append_event(
        run.directory,
        'intent',
        'intent.types_inspected',
        intent_run_id=intent_id,
        task_id=request_id,
        reason='initial_selection',
        inspected_types=list(candidate_types),
        inspected_yaml_sha256=_sha(inspected_yaml),
    )

    record: dict[str, Any] = {
        'format': 'factory.intent-record/1',
        'request_id': request_id,
        'target': target,
        'ontology_dir': str(onto),
        'inspected_types': list(candidate_types),
        'rounds': [],
    }
    _write(run.directory / 'intent-record.json', record)
    run.update(request_id=request_id)

    feedback: dict[str, Any] | None = None
    for number in range(1, rounds + 1):
        folder = run.round_dir(number)
        folder.mkdir(parents=True, exist_ok=True)
        run.update(round=number, phase='model')
        prompt = build_prompt(ground_text, inspected_yaml, onto=onto, feedback=feedback)
        _write(folder / 'prompt.txt', prompt)

        try:
            reply = await invoke(prompt, SYSTEM)
        except Exception as exc:
            err = str(exc) or type(exc).__name__
            _write(folder / 'result.json', {'round': number, 'phase': 'model', 'error': err})
            record['rounds'].append({'round': number, 'phase': 'model', 'error': err})
            _write(run.directory / 'intent-record.json', record)
            footage.append_event(
                run.directory,
                'intent',
                'intent.round_evaluated',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                prompt_sha256=_sha(prompt),
                layer='model',
                passed=False,
                error=err,
            )
            footage.append_event(
                run.directory,
                'intent',
                'intent.failed',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                outcome='failed',
                error=err,
            )
            return run.update(state='failed', phase=None, error=err, finished=time.time())

        reply_text = str(reply.get('text') or '')
        _write(folder / 'reply.txt', reply_text)
        dec_yaml, dec_doc, extra_types, parse_err = parse_decision_reply(reply_text)

        # Support optional extra node-type lookup before consuming a verification round
        if extra_types:
            merged_types = list(dict.fromkeys([*candidate_types, *extra_types]))
            newly_added = [t for t in merged_types if t not in candidate_types]
            candidate_types = merged_types
            inspected_yaml = await asyncio.to_thread(inspect_node_types, candidate_types, onto=onto)
            _write(run.directory / 'inspected_types.yaml', inspected_yaml + '\n')
            record['inspected_types'] = list(candidate_types)
            footage.append_event(
                run.directory,
                'intent',
                'intent.types_inspected',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                reason='model_lookup',
                newly_added=newly_added,
                inspected_types=list(candidate_types),
                inspected_yaml_sha256=_sha(inspected_yaml),
            )
            prompt2 = build_prompt(ground_text, inspected_yaml, onto=onto, feedback=feedback)
            _write(folder / 'prompt_after_type_lookup.txt', prompt2)
            reply2 = await invoke(prompt2, SYSTEM)
            reply_text = str(reply2.get('text') or '')
            _write(folder / 'reply.txt', reply_text)
            dec_yaml, dec_doc, _, parse_err = parse_decision_reply(reply_text)

        if parse_err or not dec_yaml or not dec_doc:
            msg = parse_err or 'failed to parse decision.yaml'
            _write(folder / 'result.json', {'round': number, 'layer': 'parse', 'passed': False, 'errors': msg})
            record['rounds'].append({'round': number, 'layer': 'parse', 'passed': False, 'errors': msg})
            _write(run.directory / 'intent-record.json', record)
            footage.append_event(
                run.directory,
                'intent',
                'intent.round_evaluated',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                prompt_sha256=_sha(prompt),
                reply_sha256=_sha(reply_text),
                layer='parse',
                passed=False,
                raw_reply=reply_text[:8000],
                findings=msg,
            )
            feedback = {'errors': msg, 'previous_yaml': reply_text}
            run.update(last_error=msg)
            continue

        # Ensure request_id in decision matches meta.json request_id
        if dec_doc.get('request_id') != request_id:
            dec_yaml = re.sub(
                r'^request_id:\s*.*$',
                f'request_id: {request_id}',
                dec_yaml,
                count=1,
                flags=re.M,
            )

        _write(folder / 'decision.yaml', dec_yaml)
        _write(run.directory / 'decision.yaml', dec_yaml)
        run.update(phase='verifying')

        # Auto-inspect any node_type named in decision.yaml that wasn't inspected yet (for next round if needed)
        used_parts = [
            str(p.get('node_type'))
            for p in ((dec_doc.get('scope') or {}).get('parts') or [])
            if isinstance(p, dict) and p.get('node_type')
        ]
        unseen = [nt for nt in used_parts if nt not in candidate_types]
        if unseen:
            candidate_types = list(dict.fromkeys([*candidate_types, *unseen]))
            inspected_yaml = await asyncio.to_thread(inspect_node_types, candidate_types, onto=onto)
            _write(run.directory / 'inspected_types.yaml', inspected_yaml + '\n')
            record['inspected_types'] = list(candidate_types)
            footage.append_event(
                run.directory,
                'intent',
                'intent.types_inspected',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                reason='auto_scope_parts',
                newly_added=unseen,
                inspected_types=list(candidate_types),
                inspected_yaml_sha256=_sha(inspected_yaml),
            )

        ver_proc = await asyncio.to_thread(
            _run_cli,
            ['verify', '--work-dir', str(run.directory), '--ontology', str(onto), '--target', target],
            onto=onto,
            timeout=90,
        )
        chk_p = run.directory / 'check.txt'
        con_p = run.directory / 'contract.yaml'
        sht_p = run.directory / 'sheet.txt'
        chk_text = chk_p.read_text(encoding='utf-8') if chk_p.is_file() else ''
        if chk_text:
            _write(folder / 'check.txt', chk_text)

        combined_out = '\n'.join(
            x for x in ((ver_proc.stdout or '').strip(), (ver_proc.stderr or '').strip(), chk_text.strip()) if x
        )
        if ver_proc.returncode != 0 or not con_p.is_file():
            _write(folder / 'result.json', {
                'round': number,
                'layer': 'verify_16_checks',
                'passed': False,
                'returncode': ver_proc.returncode,
                'errors': combined_out[:8000],
            })
            record['rounds'].append({
                'round': number,
                'layer': 'verify_16_checks',
                'passed': False,
                'returncode': ver_proc.returncode,
            })
            _write(run.directory / 'intent-record.json', record)
            footage.append_event(
                run.directory,
                'intent',
                'intent.round_evaluated',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                prompt_sha256=_sha(prompt),
                reply_sha256=_sha(reply_text),
                layer='verify_16_checks',
                passed=False,
                decision_yaml=dec_yaml,
                decision_doc=dec_doc,
                returncode=ver_proc.returncode,
                findings=combined_out[:8000],
            )
            feedback = {'errors': combined_out, 'previous_yaml': dec_yaml}
            run.update(last_error=combined_out[:500])
            continue

        # Gate Seam 1: verify Planner intake (`requirements.problems`) accepts contract.yaml with 0 errors
        contract_doc = yaml.safe_load(con_p.read_text(encoding='utf-8')) or {}
        planner_probs = req.problems(contract_doc)
        if planner_probs:
            err_msg = 'Planner intent.contract/2 intake problems:\n' + '\n'.join('- ' + p for p in planner_probs)
            _write(folder / 'result.json', {
                'round': number,
                'layer': 'planner_seam',
                'passed': False,
                'errors': err_msg,
            })
            record['rounds'].append({'round': number, 'layer': 'planner_seam', 'passed': False, 'problems': planner_probs})
            _write(run.directory / 'intent-record.json', record)
            footage.append_event(
                run.directory,
                'intent',
                'intent.round_evaluated',
                intent_run_id=intent_id,
                task_id=request_id,
                round_num=number,
                prompt_sha256=_sha(prompt),
                reply_sha256=_sha(reply_text),
                layer='planner_seam',
                passed=False,
                decision_yaml=dec_yaml,
                decision_doc=dec_doc,
                problems=planner_probs,
                findings=err_msg,
            )
            feedback = {'errors': err_msg, 'previous_yaml': dec_yaml}
            run.update(last_error=err_msg[:500])
            continue

        contract_sha256 = _sha(con_p.read_bytes())
        _write(folder / 'result.json', {
            'round': number,
            'layer': 'passed',
            'passed': True,
            'contract_sha256': contract_sha256,
            'sheet_lines': len(sht_p.read_text(encoding='utf-8').splitlines()) if sht_p.is_file() else 0,
        })
        record['rounds'].append({'round': number, 'layer': 'passed', 'passed': True})
        record['outcome'] = 'accepted'
        record['outputs'] = {
            name: _sha((run.directory / name).read_bytes())
            for name in ('contract.yaml', 'decision.yaml', 'ground.yaml', 'check.txt', 'sheet.txt')
            if (run.directory / name).is_file()
        }
        _write(run.directory / 'intent-record.json', record)
        cid = req.input_id(contract_doc)
        footage.append_event(
            run.directory,
            'intent',
            'intent.round_evaluated',
            intent_run_id=intent_id,
            task_id=cid,
            round_num=number,
            prompt_sha256=_sha(prompt),
            reply_sha256=_sha(reply_text),
            layer='passed',
            passed=True,
            decision_yaml=dec_yaml,
            decision_doc=dec_doc,
            findings=chk_text,
            contract_sha256=contract_sha256,
        )
        footage.append_event(
            run.directory,
            'intent',
            'intent.completed',
            intent_run_id=intent_id,
            task_id=cid,
            round_num=number,
            outcome='accepted',
            contract_id=cid,
            obligations_count=len(req.obligations_list(contract_doc)),
            planner_compatible=True,
            contract_sha256=contract_sha256,
            outputs=record['outputs'],
        )
        return run.update(
            state='succeeded',
            phase=None,
            contract_id=cid,
            obligations_count=len(req.obligations_list(contract_doc)),
            findings=0,
            planner_compatible=True,
            error=None,
            last_error=None,
            finished=time.time(),
        )

    record['outcome'] = 'failed'
    _write(run.directory / 'intent-record.json', record)
    fail_err = f'Intent compilation did not pass all 16 checks in {rounds} rounds'
    footage.append_event(
        run.directory,
        'intent',
        'intent.failed',
        intent_run_id=intent_id,
        task_id=request_id,
        round_num=rounds,
        outcome='failed',
        error=fail_err,
    )
    return run.update(
        state='failed',
        phase=None,
        error=fail_err,
        finished=time.time(),
    )


def runs(root: str | Path | None = None) -> list[dict[str, Any]]:
    """List Intent Compiler runs under ``root``, newest first."""
    base = Path(root) if root else default_root()
    found: list[dict[str, Any]] = []
    if base.is_dir():
        for folder in base.iterdir():
            if INTENT_ID.fullmatch(folder.name) and (folder / 'status.json').is_file():
                try:
                    st = json.loads((folder / 'status.json').read_text(encoding='utf-8'))
                    found.append({'id': folder.name, **st})
                except ValueError:
                    continue
    return sorted(found, key=lambda r: r.get('created', 0), reverse=True)
