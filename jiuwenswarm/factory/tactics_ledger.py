"""Persistent campaign memory: locked GOAL.md and TACTICS.md ledger (winners + negative lessons).

Adapted from uSmith (arXiv:2612.02898, Sec. 3.1):
- GOAL.md locks model, hardware, and multi-dimensional SLA gates before a campaign starts so
  agents cannot redefine success or game a single metric across context compactions.
- TACTICS.md / tactics_ledger records EVERY tried optimization direction—both winners and
  failure/negative lessons—so parallel actors and future campaigns never repeat dead ends.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import time

TACTIC_KIND = 'tactic_record'
MATRIX_NEGATIVE_OUTCOMES = {'regressed', 'gate_failed', 'build_failed'}

DEFAULT_GB10_LESSONS = (
    dict(
        tactic_id='seed-ram-cliff-mxfp4',
        hypothesis='Run 167 GB MXFP4 with --cpu-moe on 121.69 GiB GB10',
        category='deployment',
        pack_id='mxfp4-full',
        cc='backend.build_quantized_matmul_kernel',
        env_gate='LLAMA_QMM_SWITCH=1',
        outcome='neutral',
        lesson='167 GB MXFP4 exceeds 121.69 GiB RAM and forces --cpu-moe, bypassing CUDA MoE MUL_MAT_ID and thrashing NVMe mmap (14.06 tok/s). Prefer <=110 GB packs (Uniform IQ2_XS 94.04 GB or selective mixed packs) with full -ngl 99 GPU offload.',
    ),
    dict(
        tactic_id='seed-anti-megakernel',
        hypothesis='Fuse full Attention + MoE into a single megakernel',
        category='between_kernel',
        pack_id='uniform-iq2-xs',
        cc='backend.build_quantized_matmul_kernel',
        env_gate='LLAMA_QMM_SWITCH=1',
        outcome='regressed',
        lesson='uSmith Blackwell negative result: fusing Attention + MoE into one megakernel added +244 us via icache/register pressure; fusing MoE GEMM1+GEMM2 into one persistent kernel added +68 us vs. two overlapping kernels.',
    ),
    dict(
        tactic_id='seed-marker-gate-required',
        hypothesis='Ship opt-in optimization without verifying activation markers',
        category='serving_runtime',
        pack_id='uniform-iq2-xs',
        cc='mimo.moe_specialist',
        env_gate='LLAMA_MIMO_MOE_OPT=1',
        outcome='gate_failed',
        lesson='Runs 1A/1B/1C/2A had empty engine_markers or unset env gates; always emit an explicit LLAMA_LOG_INFO/GGML_LOG_INFO active marker at -lv 3 and assert it in Lab reports.',
    ),
    dict(
        tactic_id='seed-header-cpp-and-logv',
        hypothesis='Declare header overload without .cpp definition or omit LOG_INFV verbosity',
        category='inside_kernel',
        pack_id='uniform-iq2-xs',
        cc='engine.build_expert_residency_preloader',
        env_gate='LLAMA_EXPERT_PRELOAD=1',
        outcome='build_failed',
        lesson='Run 2B failed link (9.8s) on unimplemented llama_moe_cache::copy(..., bool); Run 2C failed compile (5.9s) on LOG_INFV missing leading int verbosity arg. Always run local_patch_check.',
    ),
)


def lock_campaign_goal(
    home: Path,
    intent: str,
    *,
    sla_gates: dict | None = None,
    target: str = 'dgx-spark-gb10',
    overwrite: bool = False,
) -> Path:
    """Write an immutable GOAL.md locking intent, hardware target, and all SLA gates."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    goal_path = home / 'GOAL.md'
    if goal_path.exists() and not overwrite:
        raise FileExistsError(f'Campaign GOAL.md is already locked at {goal_path}; do not redefine SLA gates mid-run')
    gates = dict(
        max_ttft_regression_pct=10.0,
        require_activation_markers=True,
        require_parity_probe=True,
        parity_prompts=3,
    )
    if sla_gates:
        gates.update(sla_gates)
    lines = [
        '# Locked Campaign GOAL',
        '',
        f'- **Target Hardware:** {target} (ARM64, SM121, 128 GB unified LPDDR5x @ 273 GB/s, 121.69 GiB OS RAM)',
        f'- **User Intent:** {intent.strip()}',
        '',
        '## Immutable SLA & Anti-Gaming Gates',
        f"- **Max TTFT Regression vs. Stock:** {gates['max_ttft_regression_pct']}% (prevents ITL-only KV offload gaming)",
        f"- **Activation Marker Required (-lv 3):** {gates['require_activation_markers']}",
        f"- **3-Prompt Greedy Parity & Finite-Logit Probe Required:** {gates['require_parity_probe']}",
        '',
        '`json',
        json.dumps(dict(target=target, intent=intent.strip(), sla_gates=gates), indent=2),
        '`',
        '',
    ]
    goal_path.write_text('\n'.join(lines), encoding='utf-8')
    return goal_path


def record_tactic(store, task_id: str, tactic: dict) -> dict:
    """Persist a tactic outcome (winner or negative lesson) to store and refresh TACTICS.md."""
    host = getattr(store, '_store', store)
    entry = dict(
        tactic_id=str(tactic.get('tactic_id') or f'tactic-{int(time.time() * 1000)}'),
        hypothesis=str(tactic.get('hypothesis') or ''),
        category=str(tactic.get('category') or 'between_kernel'),
        pack_id=str(tactic.get('pack_id') or ''),
        cc=str(tactic.get('cc') or ''),
        env_gate=str(tactic.get('env_gate') or ''),
        outcome=str(tactic.get('outcome') or 'neutral'),
        predicted_decode_tok_s=tactic.get('predicted_decode_tok_s'),
        measured_decode_tok_s=tactic.get('measured_decode_tok_s'),
        measured_ttft_s=tactic.get('measured_ttft_s'),
        lesson=str(tactic.get('lesson') or ''),
        evidence_ids=list(tactic.get('evidence_ids') or ()),
    )
    for key in ('target_profile', 'model_id', 'base_commit', 'kernel_bottleneck', 'gate_policy',
                'candidate_request_id', 'quality_evidence_id'):
        if (value := tactic.get(key)) is not None:
            if not isinstance(value, str) or not value:
                raise ValueError(f'{key} must be a nonempty identifier')
            entry[key] = value
    if (gain := tactic.get('decode_gain_pct')) is not None:
        if type(gain) not in (float, int) or not math.isfinite(gain):
            raise ValueError('decode_gain_pct must be a finite matched decode gain')
        entry['decode_gain_pct'] = gain
    if (traits := tactic.get('cdr_traits')) is not None:
        if not isinstance(traits, (list, tuple)) or any(not isinstance(trait, str) or not trait for trait in traits):
            raise ValueError('cdr_traits must list active trait identifiers')
        entry['cdr_traits'] = list(traits)
    if 'matrix_options' in tactic:
        choices = tactic['matrix_options']
        if not isinstance(choices, dict) or not choices or not all(
                isinstance(key, str) and key and isinstance(value, str) and value
                for key, value in choices.items()):
            raise ValueError('matrix_options must map slot names to option names')
        entry['matrix_options'] = dict(sorted(choices.items()))
    obs = host.append_observation(task_id, dict(
        kind=TACTIC_KIND,
        values=entry,
        source_artifacts=[],
        error={},
        host_run={'by': 'tactics_ledger'},
        confidence=1.0,
        limitations='Recorded campaign tactic outcome for cross-iteration memory.',
    ))
    entry['obs_id'] = obs['obs_id']
    render_tactics_markdown(host)
    return entry


def list_tactics(
    store=None,
    *,
    pack_id: str | None = None,
    cc: str | None = None,
    category: str | None = None,
    task_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    include_defaults: bool = True,
    limit: int | None = 20,
) -> list[dict]:
    """Return recorded tactics (newest first) followed by seeded GB10/uSmith negative lessons."""
    rows: list[dict] = []
    scoped_ids = None if task_ids is None else sorted(set(task_ids))
    if store is not None and (scoped_ids is None or len(scoped_ids) > 0):
        host = getattr(store, '_store', store)
        try:
            query = 'SELECT task_id, obs_id, "values", created FROM observations WHERE kind = ?'
            params: tuple = (TACTIC_KIND,)
            if scoped_ids is not None:
                query += ' AND task_id IN (' + ','.join('?' for _ in scoped_ids) + ')'
                params += tuple(scoped_ids)
            query += ' ORDER BY created DESC, rowid DESC'
            if limit is not None:
                query += ' LIMIT ?'
                params += (max(limit * 3, 40),)
            for row in host._db.execute(query, params).fetchall():
                vals = json.loads(row['values']) if row['values'] else {}
                vals.update(task_id=row['task_id'], obs_id=row['obs_id'])
                rows.append(vals)
        except Exception:
            pass
    if include_defaults:
        seen = {r.get('tactic_id') for r in rows}
        for d in DEFAULT_GB10_LESSONS:
            if d['tactic_id'] not in seen:
                rows.append(dict(d))

    filtered = []
    for r in rows:
        if pack_id and r.get('pack_id') and r['pack_id'] != pack_id:
            continue
        if cc and r.get('cc') and r['cc'] != cc:
            continue
        if category and r.get('category') and r['category'] != category:
            continue
        filtered.append(r)
        if limit is not None and len(filtered) >= limit:
            break
    return filtered


def matrix_negative_rules(store=None, *, history=None) -> list[dict]:
    """Use the latest outcome per tactic; older failures can be superseded."""
    latest = {}
    for row in list_tactics(store, limit=None) if history is None else history:
        latest.setdefault(row.get('tactic_id'), row)
    return [row for row in latest.values() if row.get('outcome') in MATRIX_NEGATIVE_OUTCOMES]


def matrix_blocked(rules, choices, pack_id, tactic_ids) -> bool:
    """Apply explicit option conjunctions or explicit links to earlier lessons."""
    for rule in rules:
        if rule.get('pack_id') and rule['pack_id'] != pack_id:
            continue
        if match := rule.get('matrix_options'):
            if all(choices.get(slot) == option for slot, option in match.items()):
                return True
        elif rule.get('tactic_id') in tactic_ids:
            return True
    return False


def render_tactics_markdown(store) -> Path:
    """Render <home>/TACTICS.md summarizing promoted wins and negative lessons."""
    host = getattr(store, '_store', store)
    tactics = list_tactics(host, include_defaults=True, limit=40)
    lines = ['# Factory TACTICS Ledger (Winners & Negative Lessons)', '']
    for t in tactics:
        perf = ''
        if t.get('measured_decode_tok_s') is not None:
            perf = f" | decode={t['measured_decode_tok_s']} tok/s"
        if t.get('measured_ttft_s') is not None:
            perf += f", ttft={t['measured_ttft_s']}s"
        lines.append(
            f"- **[{t.get('outcome')}]** {t.get('tactic_id')} ({t.get('category')}, pack={t.get('pack_id')}, cc={t.get('cc')}{perf}): "
            f"{t.get('lesson') or t.get('hypothesis')}"
        )
    out = Path(host.home) / 'TACTICS.md'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return out
