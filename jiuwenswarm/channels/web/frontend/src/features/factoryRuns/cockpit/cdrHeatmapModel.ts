import type { CdrWaveSummary, WaveCdrReportPayload } from './cockpitApi';

export type CdrHeatmapViewMode = 'split' | 'predicted' | 'actual';

export interface CdrDrColumn {
  key: string;
  data: string;
  runtime: string;
}

export interface CdrHeatmapCell {
  combo_id: string;
  compute: string;
  data: string;
  runtime: string;
  drKey: string;
  predicted_tok_s: number | null;
  actual_tok_s: number | null;
  delta_tok_s: number | null;
  delta_pct: number | null;
  speedup_x: number | null;
  parity: boolean | null;
  status: string;
  rejectionReason: string | null;
  isWinner: boolean;
  predictedRank: number | null;
  actualRank: number | null;
}

export interface CdrFunnelStageStep {
  id: 'raw' | 'traits' | 'ledger' | 'top_k';
  label: string;
  count: number | null;
  deltaLabel: string;
  retentionPct: number;
  accent: 'slate' | 'amber' | 'violet';
}

export interface CdrRoundPromotionSummary {
  currentRound: number;
  nextRound: number;
  promoted: boolean;
  winnerComboId: string | null;
  winnerLabel: string | null;
  winnerActualTokS: number | null;
  winnerPredictedTokS: number | null;
  baselineTokS: number | null;
  speedupX: number | null;
  top3Hit: boolean | null;
}

export interface CdrHeatmapGridModel {
  computeRows: string[];
  drColumns: CdrDrColumn[];
  cellsByKey: Record<string, CdrHeatmapCell>;
  allCells: CdrHeatmapCell[];
  minPredicted: number | null;
  maxPredicted: number | null;
  minActual: number | null;
  maxActual: number | null;
  winnerCell: CdrHeatmapCell | null;
  funnelStages: CdrFunnelStageStep[];
  promotion: CdrRoundPromotionSummary;
}

function finiteOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function extractAxisValue(
  choices: Record<string, string> | undefined,
  axis: 'C' | 'D' | 'R',
): string {
  if (!choices) return 'default';
  const entries = Object.entries(choices);
  const exactMap: Record<'C' | 'D' | 'R', string[]> = {
    C: ['C_compute', 'compute', 'C', 'compute_cc', 'kernel'],
    D: ['D_data', 'data', 'D', 'data_cc', 'quant', 'kv_cache'],
    R: ['R_runtime', 'runtime', 'R', 'runtime_cc', 'schedule'],
  };
  for (const key of exactMap[axis]) {
    const val = choices[key];
    if (typeof val === 'string' && val.trim()) return val.trim();
  }
  const prefix = `${axis.toLowerCase()}_`;
  for (const [k, v] of entries) {
    const low = k.toLowerCase();
    if (
      (low === axis.toLowerCase() || low.startsWith(prefix) || low.startsWith(axis.toLowerCase())) &&
      typeof v === 'string' &&
      v.trim()
    ) {
      if (axis === 'C' && (low.includes('comp') || low === 'c' || low.startsWith('c_'))) return v.trim();
      if (axis === 'D' && (low.includes('data') || low.includes('quant') || low === 'd' || low.startsWith('d_'))) return v.trim();
      if (axis === 'R' && (low.includes('run') || low === 'r' || low.startsWith('r_'))) return v.trim();
    }
  }
  return 'default';
}

function inferRoundNumber(waveId: string, wave?: CdrWaveSummary | null, fallbackIndex = 1): number {
  for (const source of [wave?.label ?? '', waveId || '']) {
    const match = /(?:round|wave|iter)\s*#?[-_]?(\d+)/i.exec(source);
    if (match) {
      const parsed = Number.parseInt(match[1], 10);
      if (Number.isFinite(parsed) && parsed > 0) return parsed;
    }
  }
  return Math.max(1, Math.floor(fallbackIndex));
}

export function normalizeHeatIntensity(
  value: number | null,
  minVal: number | null,
  maxVal: number | null,
): number {
  if (value == null || minVal == null || maxVal == null) return 0;
  if (maxVal <= minVal) return 0.75;
  return Math.max(0.08, Math.min(1, (value - minVal) / (maxVal - minVal)));
}

export function buildCdrHeatmapModel(
  report: WaveCdrReportPayload,
  activeWave?: CdrWaveSummary | null,
  fallbackRoundIndex = 1,
): CdrHeatmapGridModel {
  const merged = new Map<
    string,
    {
      combo_id: string;
      choices: Record<string, string>;
      predicted_tok_s: number | null;
      actual_tok_s: number | null;
      speedup_x: number | null;
      parity: boolean | null;
      status: string;
      rejectionReason: string | null;
    }
  >();

  // 1. Seed from predicted-heatmap.json cells first (CDR-2 predicted surface)
  for (const cell of report.heatmap?.cells ?? []) {
    if (!cell?.combo_id) continue;
    merged.set(cell.combo_id, {
      combo_id: cell.combo_id,
      choices: cell.choices ?? {},
      predicted_tok_s: finiteOrNull(cell.predicted_tok_s),
      actual_tok_s: finiteOrNull(cell.actual_tok_s),
      speedup_x: null,
      parity: typeof cell.parity === 'boolean' ? cell.parity : null,
      status: cell.status || 'selected',
      rejectionReason: null,
    });
  }

  // 2. Overlay authoritative matrix rows (includes Lab-measured actual_tok_s & parity)
  for (const row of report.matrix ?? []) {
    if (!row?.combo_id) continue;
    const prev = merged.get(row.combo_id);
    const predicted = finiteOrNull(row.predicted_tok_s) ?? prev?.predicted_tok_s ?? null;
    const actual = finiteOrNull(row.actual_tok_s) ?? prev?.actual_tok_s ?? null;
    const parity =
      typeof row.parity === 'boolean'
        ? row.parity
        : prev?.parity ?? null;
    merged.set(row.combo_id, {
      combo_id: row.combo_id,
      choices: Object.keys(row.choices ?? {}).length > 0 ? row.choices : (prev?.choices ?? {}),
      predicted_tok_s: predicted,
      actual_tok_s: actual,
      speedup_x: finiteOrNull(row.speedup_x) ?? prev?.speedup_x ?? null,
      parity,
      status: row.status || (actual != null ? 'measured' : prev?.status || 'selected'),
      rejectionReason: prev?.rejectionReason ?? null,
    });
  }

  // 3. Optionally surface pruned samples that carry explicit choices without colliding with selected combos
  const occupiedCoords = new Set<string>();
  for (const item of merged.values()) {
    const c = extractAxisValue(item.choices, 'C');
    const d = extractAxisValue(item.choices, 'D');
    const r = extractAxisValue(item.choices, 'R');
    occupiedCoords.add(`${c}::${d}×${r}`);
  }
  for (let idx = 0; idx < (report.funnel?.rejection_samples ?? []).length; idx += 1) {
    const rej = report.funnel.rejection_samples[idx];
    if (!rej?.choices || Object.keys(rej.choices).length === 0) continue;
    const c = extractAxisValue(rej.choices, 'C');
    const d = extractAxisValue(rej.choices, 'D');
    const r = extractAxisValue(rej.choices, 'R');
    const coord = `${c}::${d}×${r}`;
    if (occupiedCoords.has(coord)) continue;
    occupiedCoords.add(coord);
    const cid = rej.combo_id || `pruned-${idx + 1}`;
    if (!merged.has(cid)) {
      merged.set(cid, {
        combo_id: cid,
        choices: rej.choices,
        predicted_tok_s: null,
        actual_tok_s: null,
        speedup_x: null,
        parity: null,
        status: 'pruned',
        rejectionReason: rej.reason || `Pruned (${rej.stage || 'filter'})`,
      });
    }
  }

  // Determine #1 Verified Winner: prefer report.effectiveness.winner_combo_id when present,
  // otherwise highest parity===true actual_tok_s.
  let winnerComboId: string | null = report.effectiveness?.winner_combo_id ?? null;
  if (!winnerComboId) {
    let bestTok = -1;
    for (const item of merged.values()) {
      if (item.parity === true && item.actual_tok_s != null && item.actual_tok_s > bestTok) {
        bestTok = item.actual_tok_s;
        winnerComboId = item.combo_id;
      }
    }
  }

  // Compute predicted & actual ranks
  const predictedSorted = [...merged.values()]
    .filter((m) => m.predicted_tok_s != null)
    .sort((a, b) => (b.predicted_tok_s ?? 0) - (a.predicted_tok_s ?? 0));
  const predRankMap = new Map<string, number>();
  predictedSorted.forEach((m, i) => predRankMap.set(m.combo_id, i + 1));

  const actualSorted = [...merged.values()]
    .filter((m) => m.actual_tok_s != null && m.parity !== false)
    .sort((a, b) => (b.actual_tok_s ?? 0) - (a.actual_tok_s ?? 0));
  const actualRankMap = new Map<string, number>();
  actualSorted.forEach((m, i) => actualRankMap.set(m.combo_id, i + 1));

  const computeRowSet = new Set<string>();
  const drColMap = new Map<string, CdrDrColumn>();
  const cellsByKey: Record<string, CdrHeatmapCell> = {};
  const allCells: CdrHeatmapCell[] = [];

  let minPredicted: number | null = null;
  let maxPredicted: number | null = null;
  let minActual: number | null = null;
  let maxActual: number | null = null;
  let winnerCell: CdrHeatmapCell | null = null;

  for (const item of merged.values()) {
    const compute = extractAxisValue(item.choices, 'C');
    const data = extractAxisValue(item.choices, 'D');
    const runtime = extractAxisValue(item.choices, 'R');
    const drKey = `${data} × ${runtime}`;

    computeRowSet.add(compute);
    if (!drColMap.has(drKey)) {
      drColMap.set(drKey, { key: drKey, data, runtime });
    }

    const delta =
      item.predicted_tok_s != null && item.actual_tok_s != null
        ? Number((item.actual_tok_s - item.predicted_tok_s).toFixed(2))
        : null;
    const deltaPct =
      delta != null && item.predicted_tok_s != null && item.predicted_tok_s > 0
        ? Number(((delta / item.predicted_tok_s) * 100).toFixed(1))
        : null;

    if (item.predicted_tok_s != null) {
      minPredicted = minPredicted == null ? item.predicted_tok_s : Math.min(minPredicted, item.predicted_tok_s);
      maxPredicted = maxPredicted == null ? item.predicted_tok_s : Math.max(maxPredicted, item.predicted_tok_s);
    }
    if (item.actual_tok_s != null) {
      minActual = minActual == null ? item.actual_tok_s : Math.min(minActual, item.actual_tok_s);
      maxActual = maxActual == null ? item.actual_tok_s : Math.max(maxActual, item.actual_tok_s);
    }

    const isWinner = winnerComboId != null && item.combo_id === winnerComboId;
    const cell: CdrHeatmapCell = {
      combo_id: item.combo_id,
      compute,
      data,
      runtime,
      drKey,
      predicted_tok_s: item.predicted_tok_s,
      actual_tok_s: item.actual_tok_s,
      delta_tok_s: delta,
      delta_pct: deltaPct,
      speedup_x: item.speedup_x,
      parity: item.parity,
      status: item.status,
      rejectionReason: item.rejectionReason,
      isWinner,
      predictedRank: predRankMap.get(item.combo_id) ?? null,
      actualRank: actualRankMap.get(item.combo_id) ?? null,
    };

    const gridKey = `${compute}::${drKey}`;
    const existing = cellsByKey[gridKey];
    // Prefer winner or measured cell if two combos share identical (C, D, R) labels
    if (
      !existing ||
      cell.isWinner ||
      (cell.actual_tok_s != null && (existing.actual_tok_s == null || cell.actual_tok_s > existing.actual_tok_s))
    ) {
      cellsByKey[gridKey] = cell;
    }
    allCells.push(cell);
    if (isWinner) {
      winnerCell = cell;
    }
  }

  // Order rows with winner/best actual/best predicted near top (stock/base kept stable)
  const computeRows = [...computeRowSet].sort((a, b) => {
    const bestA = Math.max(
      ...allCells
        .filter((c) => c.compute === a)
        .map((c) => c.actual_tok_s ?? c.predicted_tok_s ?? -1),
    );
    const bestB = Math.max(
      ...allCells
        .filter((c) => c.compute === b)
        .map((c) => c.actual_tok_s ?? c.predicted_tok_s ?? -1),
    );
    if (bestB !== bestA) return bestB - bestA;
    return a.localeCompare(b);
  });

  const drColumns = [...drColMap.values()].sort((a, b) => {
    const dCmp = a.data.localeCompare(b.data);
    return dCmp !== 0 ? dCmp : a.runtime.localeCompare(b.runtime);
  });

  const funnel = report.funnel;
  const rawTotal = Math.max(0, funnel?.raw_total ?? allCells.length);
  const pct = (count: number | null) =>
    count == null || rawTotal <= 0 ? 0 : Math.max(8, Math.min(100, Math.round((count / rawTotal) * 100)));
  const ledgerPruned =
    funnel && (funnel.rejected_ledger != null || funnel.rejected_memory != null)
      ? (funnel.rejected_ledger ?? 0) + (funnel.rejected_memory ?? 0)
      : null;

  const funnelStages: CdrFunnelStageStep[] = [
    {
      id: 'raw',
      label: 'Raw Cartesian Pool',
      count: rawTotal,
      deltaLabel: report.dimension_shape ? `Shape ${report.dimension_shape}` : 'C × D × R',
      retentionPct: 100,
      accent: 'slate',
    },
    {
      id: 'traits',
      label: 'Stage 1 · Trait Admissibility',
      count: funnel?.after_traits ?? null,
      deltaLabel:
        funnel?.rejected_traits != null
          ? `-${funnel.rejected_traits} incompatible`
          : 'Pre-CDR wave',
      retentionPct: pct(funnel?.after_traits ?? null),
      accent: funnel?.rejected_traits ? 'amber' : 'slate',
    },
    {
      id: 'ledger',
      label: 'Stage 2 · Tactics Ledger',
      count: funnel?.after_ledger ?? null,
      deltaLabel: ledgerPruned != null ? `-${ledgerPruned} pruned` : 'Pre-CDR wave',
      retentionPct: pct(funnel?.after_ledger ?? null),
      accent: ledgerPruned ? 'amber' : 'slate',
    },
    {
      id: 'top_k',
      label: 'Stage 3 · Roofline + RSI Top-K',
      count: funnel?.selected_top_k ?? 0,
      deltaLabel:
        funnel?.rejected_scorer != null
          ? `-${funnel.rejected_scorer} cut · budget ${report.deliveries_budget}`
          : `Budget ${report.deliveries_budget}`,
      retentionPct: pct(funnel?.selected_top_k ?? 0),
      accent: 'violet',
    },
  ];

  const currentRound = inferRoundNumber(report.wave_id, activeWave, fallbackRoundIndex);
  const winnerActualTokS =
    winnerCell?.actual_tok_s ?? finiteOrNull(report.effectiveness?.winner_actual_tok_s);
  const baselineTokS = finiteOrNull(activeWave?.stock_baseline_decode);
  const speedupX =
    winnerCell?.speedup_x ??
    (winnerActualTokS != null && baselineTokS != null && baselineTokS > 0
      ? Number((winnerActualTokS / baselineTokS).toFixed(3))
      : null);

  const promotion: CdrRoundPromotionSummary = {
    currentRound,
    nextRound: currentRound + 1,
    promoted: Boolean(winnerComboId && winnerActualTokS != null),
    winnerComboId,
    winnerLabel: winnerCell
      ? `${winnerCell.compute} × ${winnerCell.data} × ${winnerCell.runtime}`
      : null,
    winnerActualTokS,
    winnerPredictedTokS: winnerCell?.predicted_tok_s ?? null,
    baselineTokS,
    speedupX,
    top3Hit: report.effectiveness?.top_3_hit ?? null,
  };

  return {
    computeRows,
    drColumns,
    cellsByKey,
    allCells,
    minPredicted,
    maxPredicted,
    minActual,
    maxActual,
    winnerCell,
    funnelStages,
    promotion,
  };
}
