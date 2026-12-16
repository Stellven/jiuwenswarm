import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildCdrHeatmapModel,
  normalizeHeatIntensity,
} from '../node_modules/.cache/cdr-heatmap/cdrHeatmapModel.mjs';

test('buildCdrHeatmapModel pivots C x (D x R), merges heatmap + lab actuals, and promotes #1 verified winner', () => {
  const report = {
    source: 'cdr_report',
    wave_id: 'wave-round-2-sm89',
    target_profile: 'bluezone-sm89',
    deliveries_budget: 32,
    dimension_shape: '4 x 4 x 4',
    slots: [],
    funnel: {
      raw_total: 64,
      rejected_traits: 16,
      after_traits: 48,
      rejected_ledger: 8,
      rejected_memory: 4,
      after_ledger: 36,
      rejected_scorer: 28,
      selected_top_k: 8,
      unique_source_builds: 2,
      rejection_samples: [
        {
          combo_id: 'cdr-pruned-1',
          stage: 'trait_admissibility',
          reason: 'sm89_warp_conflict',
          choices: { C_compute: 'c-warp-v3', D_data: 'q4_k_m', R_runtime: 'r-eager' },
        },
      ],
    },
    heatmap: {
      schema: 'cdr_predicted_heatmap.v1',
      wave_id: 'wave-round-2-sm89',
      cells: [
        {
          combo_id: 'cdr-01',
          choices: { C_compute: 'c-gemv-v2', D_data: 'q2_k', R_runtime: 'r-graph' },
          predicted_tok_s: 520.0,
          actual_tok_s: null,
          parity: null,
          status: 'selected',
        },
        {
          combo_id: 'cdr-02',
          choices: { C_compute: 'c-gemv-v2', D_data: 'q4_k_m', R_runtime: 'r-graph' },
          predicted_tok_s: 485.0,
          actual_tok_s: null,
          parity: null,
          status: 'selected',
        },
        {
          combo_id: 'cdr-03',
          choices: { C_compute: 'stock', D_data: 'q4_k_m', R_runtime: 'r-eager' },
          predicted_tok_s: 310.0,
          actual_tok_s: null,
          parity: null,
          status: 'selected',
        },
      ],
    },
    matrix: [
      {
        // Higher tok/s but parity FAILED -> must NOT be #1 verified winner
        combo_id: 'cdr-01',
        choices: { C_compute: 'c-gemv-v2', D_data: 'q2_k', R_runtime: 'r-graph' },
        predicted_tok_s: 520.0,
        actual_tok_s: 540.2,
        parity: false,
        status: 'failed',
      },
      {
        combo_id: 'cdr-02',
        choices: { C_compute: 'c-gemv-v2', D_data: 'q4_k_m', R_runtime: 'r-graph' },
        predicted_tok_s: 485.0,
        actual_tok_s: 496.8,
        parity: true,
        status: 'measured',
      },
      {
        combo_id: 'cdr-03',
        choices: { C_compute: 'stock', D_data: 'q4_k_m', R_runtime: 'r-eager' },
        predicted_tok_s: 310.0,
        actual_tok_s: 305.4,
        parity: true,
        status: 'measured',
      },
    ],
    effectiveness: {
      measured_count: 3,
      spearman_rho: 0.94,
      mae_tok_s: 12.2,
      top_3_hit: true,
      unique_builds: 2,
      delivered_combos: 3,
      compile_dedup_ratio: 1.5,
      filtered_out_combos: 56,
      winner_combo_id: null,
      winner_actual_tok_s: null,
    },
  };

  const model = buildCdrHeatmapModel(report, {
    wave_id: 'wave-round-2-sm89',
    label: 'Round 2 · Granite SM89',
    stock_baseline_decode: 298.6,
    candidates: [],
  });

  // 3 Compute rows (c-gemv-v2, stock, plus pruned c-warp-v3)
  assert.deepEqual(new Set(model.computeRows), new Set(['c-gemv-v2', 'stock', 'c-warp-v3']));
  // 3 (D x R) columns
  assert.equal(model.drColumns.length, 3);
  // Winner must be cdr-02 (parity=true), NOT cdr-01 (parity=false despite higher tok/s)
  assert.equal(model.winnerCell?.combo_id, 'cdr-02');
  assert.equal(model.winnerCell?.isWinner, true);
  assert.equal(model.winnerCell?.delta_tok_s, 11.8);
  // Round 2 -> Promoted to Round 3 Baseline
  assert.equal(model.promotion.currentRound, 2);
  assert.equal(model.promotion.nextRound, 3);
  assert.equal(model.promotion.promoted, true);
  assert.equal(model.promotion.winnerComboId, 'cdr-02');
  assert.equal(model.promotion.speedupX, 1.664);
  // 3-stage funnel stages match Scene 5 counts
  assert.deepEqual(
    model.funnelStages.map((s) => s.count),
    [64, 48, 36, 8],
  );
  // Heat normalization bounds
  assert.equal(normalizeHeatIntensity(496.8, 305.4, 540.2) > 0.7, true);
  assert.equal(normalizeHeatIntensity(null, 305.4, 540.2), 0);
});

test('buildCdrHeatmapModel honestly reports pending Round N+1 promotion before Lab actuals arrive', () => {
  const report = {
    source: 'cdr_report',
    wave_id: 'wave-round-1-pending',
    deliveries_budget: 16,
    slots: [],
    funnel: {
      raw_total: 128,
      rejected_traits: 32,
      after_traits: 96,
      rejected_ledger: 48,
      rejected_memory: 0,
      after_ledger: 48,
      rejected_scorer: 32,
      selected_top_k: 16,
      unique_source_builds: 4,
      rejection_samples: [],
    },
    matrix: [
      {
        combo_id: 'cdr-pending-1',
        choices: { compute: 'c-mmq', data: 'q4_k_m', runtime: 'cuda_graph' },
        predicted_tok_s: 450.0,
        actual_tok_s: null,
        parity: null,
        status: 'selected',
      },
    ],
    effectiveness: {
      measured_count: 0,
      spearman_rho: null,
      mae_tok_s: null,
      top_3_hit: null,
      unique_builds: 4,
      delivered_combos: 16,
      compile_dedup_ratio: 4.0,
      filtered_out_combos: 112,
    },
  };

  const model = buildCdrHeatmapModel(report, null, 1);
  assert.equal(model.winnerCell, null);
  assert.equal(model.promotion.promoted, false);
  assert.equal(model.promotion.nextRound, 2);
});
