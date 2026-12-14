/** Record an authorized RSI decision on a retained Bluezone release handoff. */
import { execFileSync } from 'node:child_process';
import { openWorkspace, operationsDirectory } from './workspace.mjs';

const [wave, sha, disposition, ...extra] = process.argv.slice(2);
try {
  if (!wave || !/^[0-9a-f]{40}$/.test(sha ?? '') || !['accept_flat', 'reject'].includes(disposition) || extra.length) {
    throw Error('Usage: bluezone-release.mjs WAVE_DIRECTORY M2_SHA accept_flat|reject');
  }
  const python = process.env.RSI_BLUEZONE_RELEASE_PYTHON;
  if (!python) throw Error('Set RSI_BLUEZONE_RELEASE_PYTHON to the approved Factory Python runtime');
  const checked = execFileSync(python, ['-B', '-m', 'jiuwenswarm.factory.release_gate.rsi', wave, sha],
    { encoding: 'utf8', timeout: 30_000, maxBuffer: 16_384, stdio: ['ignore', 'pipe', 'pipe'] });
  const handoff = JSON.parse(checked);
  const receiptId = 'bluezone-release-handoff/' + handoff.rsi_handoff_sha256;
  const decisionId = 'bluezone-release-decision/' + handoff.rsi_handoff_sha256;
  const {controller} = openWorkspace(operationsDirectory());
  const {store} = controller;
  try {
    store.transaction(() => {
      const prior = store.db.prepare('SELECT payload FROM events WHERE id=?').get(decisionId);
      if (prior) {
        if (JSON.parse(prior.payload).disposition !== disposition) throw Error('The RSI decision already settled');
        return;
      }
      store.appendEvent('bluezone_release_handoff_verified', handoff, {id: receiptId});
      const receipt = store.db.prepare('SELECT event_hash FROM events WHERE id=?').get(receiptId);
      store.appendEvent('bluezone_release_decided', {
        ...handoff, disposition, verified_handoff: receipt.event_hash,
      }, {id: decisionId});
    });
    console.log(JSON.stringify({m2_sha: sha, disposition, receipt_id: receiptId, decision_id: decisionId}));
  } finally {
    store.close();
  }
} catch (error) {
  console.error(error.status ? 'Bluezone release handoff verification failed' : error.message);
  process.exitCode = 1;
}
