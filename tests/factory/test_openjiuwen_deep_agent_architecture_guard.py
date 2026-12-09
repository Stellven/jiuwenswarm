"""CI Architecture Guard enforcing the non-negotiable Software Factory agent rules:
1. All Factory agents MUST use `openjiuwen.harness.deep_agent.DeepAgent` via `deep_agent_runtime` — NEVER bare `ReActAgent`.
2. Codex MUST NEVER be used as an agent runtime (`JIUWENSWARM_CODEX_AGENT`, `configure_legacy_codex_agent`, `codex exec`);
   Codex is strictly an OpenAI-compatible completions API stand-in (`FACTORY_*_OPENAI_BASE_URL`).
3. Every CC (`jiuwenswarm/factory/ccs/*/roles.json`) MUST declare `agent_contract.runtime == "openjiuwen.deep_agent"`
   with bounded inline outputs (`max_output_bytes <= 8192`).
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FACTORY_DIR = REPO / 'jiuwenswarm/factory'
CCS_DIR = FACTORY_DIR / 'ccs'


def test_no_bare_react_agent_in_factory_runtime():
    import ast
    offenders = []
    for py in sorted(FACTORY_DIR.glob('*.py')):
        tree = ast.parse(py.read_text(encoding='utf-8'), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in {'ReActAgent', 'ReActAgentConfig'}:
                        offenders.append(f'{py.name}:{node.lineno}: import {alias.name}')
            elif isinstance(node, ast.Name) and node.id in {'ReActAgent', 'ReActAgentConfig'}:
                offenders.append(f'{py.name}:{node.lineno}: name {node.id}')
    assert offenders == [], f'Bare ReActAgent usage is forbidden in Factory; use deep_agent_runtime (DeepAgent): {offenders}'


def test_no_codex_as_agent_runtime_in_factory():
    forbidden = ('configure_legacy_codex_agent', 'JIUWENSWARM_CODEX_AGENT', 'codex exec')
    offenders = []
    for py in sorted(FACTORY_DIR.glob('*.py')):
        txt = py.read_text(encoding='utf-8')
        for i, line in enumerate(txt.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith('#'):
                continue
            for tok in forbidden:
                if tok in stripped:
                    offenders.append(f'{py.name}:{i}: {tok} -> {stripped}')
    assert offenders == [], f'Codex-as-an-agent is forbidden (completions stand-in only): {offenders}'


def test_architecture_rules_codified_in_agents_md():
    root_agents = (REPO / 'AGENTS.md').read_text(encoding='utf-8')
    factory_agents = (FACTORY_DIR / 'AGENT.md').read_text(encoding='utf-8')
    for doc_name, txt in [('AGENTS.md', root_agents), ('jiuwenswarm/factory/AGENT.md', factory_agents)]:
        assert 'DeepAgent' in txt, f'{doc_name} must codify the openjiuwen DeepAgent rule'
        assert 'Codex' in txt and 'stand-in' in txt.lower(), f'{doc_name} must codify Codex as completions stand-in only'


def test_all_factory_ccs_declare_openjiuwen_deep_agent_contract():
    roles_files = sorted(CCS_DIR.glob('*/roles.json'))
    assert len(roles_files) >= 50, f'Expected Factory CCs under {CCS_DIR}'
    bad = []
    for rf in roles_files:
        data = json.loads(rf.read_text(encoding='utf-8'))
        ac = data.get('agent_contract')
        if not isinstance(ac, dict):
            bad.append(f'{rf.parent.name}: missing agent_contract')
            continue
        if ac.get('runtime') != 'openjiuwen.deep_agent':
            bad.append(f'{rf.parent.name}: runtime={ac.get("runtime")!r} != "openjiuwen.deep_agent"')
        if not isinstance(ac.get('max_output_bytes'), int) or ac['max_output_bytes'] > 8192:
            bad.append(f'{rf.parent.name}: max_output_bytes={ac.get("max_output_bytes")!r} must be <= 8192')
        if ac.get('progressive_tools') is not True:
            bad.append(f'{rf.parent.name}: progressive_tools must be true')
    assert bad == [], f'CCs not compliant with openjiuwen.deep_agent contract: {bad[:10]}'
