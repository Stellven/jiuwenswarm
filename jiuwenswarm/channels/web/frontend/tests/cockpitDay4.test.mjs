import assert from 'node:assert/strict';
import test from 'node:test';

import {
  RSI_CONTROL_NODES,
  autonomyLevelToIndex,
  buildOrchestrationModePayload,
  buildOrchestrationReplyPayload,
  extractRsiDeckModel,
  rsiConnectionLabel,
  rsiPublishedEvidence,
} from '../node_modules/.cache/cockpit-day4/cockpit/cockpitModel.mjs';

test('the RSI badge reflects the last poll and the status from the Loop 3 bridge', () => {
  const poll = { loading: false, error: null, paused: false };
  assert.equal(rsiConnectionLabel(undefined, { ...poll, loading: true }), 'Checking');
  assert.equal(rsiConnectionLabel(undefined, poll), 'Unavailable');
  assert.equal(rsiConnectionLabel('degraded_offline', poll), 'Offline');
  assert.equal(rsiConnectionLabel('degraded_file_fallback', poll), 'Saved snapshot');
  assert.equal(rsiConnectionLabel('live', poll), 'Synced');
  assert.equal(rsiConnectionLabel('live', { ...poll, paused: true }), 'Paused');
  assert.equal(rsiConnectionLabel('live', { ...poll, error: 'Network unavailable' }), 'Last snapshot');
});

test('the RSI evidence summary requires records for diagnoses and distinct run IDs for cross-run learning', () => {
  const rsi = {
    diagnoses: [{ diagnosis_key: 'case-1', run_id: 'run-a', status: 'completed', summary: 'The input was missing.' }],
    raw_status: { plannerAdmissions: [
      { version: 'duplicate', summary: { tests: 'Same run twice.' }, tests: [{ run: 'run-a' }, { run: 'run-a' }] },
      { receipt: 'compared', summary: { change: 'Verified inputs before dispatch.', tests: 'The control graph was unchanged.' },
        tests: [{ run: 'run-a' }, { run: 'run-b' }] },
    ] },
  };
  const evidence = rsiPublishedEvidence(rsi);
  assert.equal(evidence.diagnoses[0].run, 'run-a');
  assert.deepEqual(evidence.findings, [{
    key: 'compared', change: 'Verified inputs before dispatch.', result: 'The control graph was unchanged.', runs: ['run-a', 'run-b'],
  }]);
  const legacy = rsiPublishedEvidence({ raw_status: { plannerAdmissions: [{
    tests: [{ run: 'run-a', candidatePassed: true }, { run: 'run-b', candidatePassed: false }],
  }] } });
  assert.equal(legacy.findings[0].result, 'The candidate planner passed 1 of 2 recorded workload checks.');
  assert.equal(rsiPublishedEvidence({ diagnoses: [], raw_status: { map: { findings: 12 } } }).admissionsEmpty, false);
  assert.equal(rsiPublishedEvidence({ diagnoses: [], summary: { diagnosis_count: 3 } }).diagnosesEmpty, false);
  const fresh = rsiPublishedEvidence({ diagnoses: [], raw_status: { plannerAdmissions: [] } });
  assert.equal(fresh.diagnosesEmpty && fresh.admissionsEmpty, true);
});

test('RSI_CONTROL_NODES covers 8 ring agents around central Orchestrator across A1 and A2-A4', () => {
  assert.equal(RSI_CONTROL_NODES.length, 8);
  assert.deepEqual(
    RSI_CONTROL_NODES.filter((n) => n.tier === 'a1_live').map((n) => n.id),
    ['01', '02', '03', '04'],
  );
  assert.deepEqual(
    RSI_CONTROL_NODES.filter((n) => n.tier === 'a2_a4_evolution').map((n) => n.id),
    ['05', '06', '07', '08'],
  );
  assert.equal(autonomyLevelToIndex('A0'), 0);
  assert.equal(autonomyLevelToIndex('A1'), 1);
  assert.equal(autonomyLevelToIndex('A4'), 4);
  assert.equal(autonomyLevelToIndex('unknown'), 0);
});

test('extractRsiDeckModel normalizes real :19207 status.json fields and builds strict control payloads', () => {
  const approvalHash = 'a'.repeat(64);
  const snap = {
    kpi: {
      rsi: {
        status: 'live',
        autonomy_level: 'A1',
        mode: 'Manual',
        pending_approvals: 1,
        codex_tokens_remaining: 41800,
        diagnosis_count: 2,
      },
    },
    loops: {
      rsi: {
        status: 'live',
        source: 'rsi_cockpit_http',
        degraded_reason: null,
        operator_configured: true,
        summary: {
          autonomy_level: 'A1',
          mode: 'Manual',
          mode_version: 'mv-99',
          started: true,
          codex_tokens_total: 50000,
          codex_tokens_used: 8200,
          codex_tokens_remaining: 41800,
          model_calls: 11,
          active_workers: 2,
          polling_observers: 2,
          total_observers: 2,
          monitored_runs: 5,
          map_files: 48,
        },
        report_handoffs: [
          { requestId: 'labreq-1111', runId: 'run-1', receiptSha256: '9'.repeat(64), status: 'assessed' },
        ],
        diagnoses: [],
        raw_status: {
          orchestration: {
            state: 'Waiting for operator approval.',
            mode: 'Manual',
            started: true,
            modeVersion: 'mv-99',
            pending: {
              kind: 'diagnosis',
              key: 'diag-001',
              approval: approvalHash,
              runId: 'run-1',
              message: 'Cold-start P99 spike linked to warm-up eviction.',
              evidence: ['7'.repeat(64)],
            },
          },
          operatorEvents: [
            { id: 'ev-1', at: '2026-12-09T10:15:00Z', level: 'PROPOSAL', agent: 'RSI', message: 'Diagnosis recorded' },
          ],
          observe: { decision: 'Recommend diagnosis', diagnosis: 'Waiting for Manual approval.' },
          map: { files: 48, findings: 12, gaps: 0 },
        },
      },
    },
    slots: [
      { id: 'factory.multi_delivery_feed', loop: 'factory', direction: 'factory->lab', status: 'ready_for_pr', title: 'Multi', contract_schema: 's1', description: 'd1', prerequisites: [], implemented: false },
      { id: 'rsi.approved_fix_to_iteration', loop: 'rsi', direction: 'rsi->lab', status: 'cli_only', title: 'Iterate', contract_schema: 's2', description: 'd2', prerequisites: ['p1'], implemented: false },
      { id: 'rsi.a2_a4_factory_writeback', loop: 'rsi', direction: 'rsi->factory', status: 'planned_slot', title: 'Writeback', contract_schema: 's3', description: 'd3', prerequisites: ['p2'], implemented: false },
    ],
  };

  const model = extractRsiDeckModel(snap);
  assert.equal(model.autonomyLevel, 'A1');
  assert.equal(model.autonomyIndex, 1);
  assert.equal(model.modeVersion, 'mv-99');
  assert.equal(model.tokensTotal, 50000);
  assert.equal(model.tokensUsed, 8200);
  assert.equal(model.tokensRemaining, 41800);
  assert.equal(model.handoffs.length, 1);
  assert.equal(model.pendingProposals.length, 1);
  assert.equal(model.pendingProposals[0].canAct, true);
  const cached = extractRsiDeckModel(snap, false);
  assert.equal(cached.operatorConfigured, false);
  assert.equal(cached.pendingProposals[0].canAct, false);
  assert.equal(model.activityLogs.length, 1);
  assert.equal(model.iteratorSlots.length, 2);

  const reply = buildOrchestrationReplyPayload(model.pendingProposals[0], 'approve', model.modeVersion);
  assert.deepEqual(reply, {
    action: 'reply',
    expected: 'mv-99',
    key: 'diag-001',
    kind: 'diagnosis',
    approval: approvalHash,
    text: 'approve',
  });

  const modePayload = buildOrchestrationModePayload({
    action: 'mode',
    mode: 'Autonomous',
    modeVersion: 'mv-99',
    tokens: 60000,
    days: 7,
  });
  assert.deepEqual(modePayload, {
    action: 'mode',
    expected: 'mv-99',
    mode: 'Autonomous',
    modeVersion: 'mv-99',
    tokens: 60000,
    days: 7,
  });
});
