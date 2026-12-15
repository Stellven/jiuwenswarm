#!/usr/bin/env python3
"""Native CC runner for eval.profile_critical_path."""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jiuwenswarm.factory.lab_profile_feedback import GB10_PEAK_BW_GBS, summarize_bottlenecks_for_actor


def check_parity_gate(inputs: dict) -> dict:
    report = inputs.get('report') or {}
    reasons = []
    markers = report.get('engine_markers') or []
    if not markers:
        reasons.append('Missing opt-in activation marker (engine_markers is empty)')
    parity = report.get('parity_probe')
    if not isinstance(parity, dict) or parity.get('passed') is not True:
        reasons.append('3-prompt greedy/logit parity_probe missing or failed')
    base_ttft = inputs.get('baseline_ttft_s')
    max_pct = inputs.get('max_ttft_regression_pct', 10.0)
    if base_ttft is not None:
        metrics = report.get('metrics') or {}
        cand_ttft = metrics.get('ttft_s') or metrics.get('median_ttft_s')
        if cand_ttft is None:
            reasons.append('Report missing ttft_s / median_ttft_s for TTFT gate')
        elif float(cand_ttft) > float(base_ttft) * (1.0 + float(max_pct) / 100.0):
            reasons.append(f'TTFT {cand_ttft}s exceeded +{max_pct}% ceiling over baseline {base_ttft}s')
    return dict(passed=len(reasons) == 0, reasons=reasons)


def main() -> None:
    packet = json.loads(sys.stdin.read() or '{}')
    cap = packet.get('capability')
    inputs = packet.get('inputs') or {}
    try:
        if cap == 'analyze_profile':
            prof = dict(inputs.get('profile') or {})
            if prof.get('achieved_bw_gbs') is not None and prof.get('bw_utilization_pct') is None:
                prof['bw_utilization_pct'] = round(float(prof['achieved_bw_gbs']) / GB10_PEAK_BW_GBS * 100.0, 1)
            out = summarize_bottlenecks_for_actor(prof)
        elif cap == 'check_parity_gate':
            out = check_parity_gate(inputs)
        else:
            raise ValueError(f'Unknown capability: {cap}')
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps(dict(outcome='error', error=dict(code='INVALID_INPUT', message=str(exc)))))
    else:
        print(json.dumps(dict(outcome='ok', outputs=out)))


if __name__ == '__main__':
    main()
