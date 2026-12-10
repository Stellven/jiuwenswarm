import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { digest } from '../../rsi/records/index.js';

const script = fileURLToPath(new URL('./lookup.py', import.meta.url));
const units = new Set(['per', 'ms', 'ns', 'us', 's', 'sec', 'seconds', 'pct', 'percent']);
const publicTypes = new Set(['public_change_context', 'public_candidate']);

function journalEvidence(journal, currentRunId) {
  if (!journal) return [];
  const entries = [];
  for (const intake of journal.controller.readMemoryIntake('proposer')) {
    for (const ref of intake.evidenceRefs) {
      const record = journal.store.resolve(ref);
      if (record.id !== ref.id || digest(record) !== ref.sha256) throw new Error('Journal evidence identity mismatch');
      if (record.kind !== 'artifact' || record.visibility !== 'development' ||
          !publicTypes.has(record.payload.artifact_type)) continue;
      const content = record.payload.content;
      if (!content || typeof content !== 'object') continue;
      const prefix = intake.id.split('/')[0];
      const prior = content.factory_run_id ?? content.run_id ?? prefix;
      if (!/^[a-f0-9]{24}$/.test(prior) || prior === currentRunId ||
          [prefix, content.run_id].some(id => /^[a-f0-9]{24}$/.test(id) && id !== prior)) continue;
      let finding = [content.observation, content.selected?.treatment, intake.reason]
        .find(value => typeof value === 'string' && value.trim());
      if (Number.isFinite(content.kernel_submissions) && Number.isFinite(content.rows)) {
        finding = `${content.kernel_submissions} kernel submissions for ${content.rows} rows.`;
      } else if (Array.isArray(content.processes) && content.processes.length &&
                 content.processes.every(p => Number.isFinite(p?.tokens_s))) {
        finding = 'Measured throughput (tokens/s): ' + content.processes.map(p => p.tokens_s.toFixed(3)).join(', ');
      }
      entries.push({
        id: intake.id, source_run_id: prior, evidence_ref: ref, status: intake.status,
        title: intake.id.split('/').at(-1).replaceAll('-', ' '),
        finding, retained_at: intake.retainedAt, open_question: content.open_question,
        prior_decision: content.prior_decision,
        limitations: content.limitation || content.scope || content.selected?.rationale || '',
        detail: [intake.reason, content.kind, content.scope, content.open_question, content.prior_decision]
          .filter(Boolean).join(' '),
      });
    }
  }
  return entries;
}

function search(request, python, corpusPath, timeout) {
  const args = ['-I', '-B', '-X', 'utf8', script];
  if (corpusPath) args.push('--corpus', corpusPath);
  return new Promise((resolve, reject) => {
    const child = execFile(python, args, { timeout, windowsHide: true, maxBuffer: 16 * 1024 * 1024 }, (err, stdout) => {
      if (err) return reject(err);
      try { resolve(JSON.parse(stdout)); } catch (error) { reject(error); }
    });
    child.stdin.on('error', reject);
    child.stdin.end(JSON.stringify(request));
  });
}

// The automatic diagnosis already carries the controller's target-scoped memory.
// Only search the public reference index here. Keep the report and local history separate.
export async function lookupSymptom({symptom, metrics, context}, {
  corpusPath=process.env.RSI_CORPUS_PATH, python=process.platform==='win32'?'python':'python3'
}={}) {
  const terms = text => (text.toLowerCase().match(/[\p{L}][\p{L}\p{N}]*/gu)??[])
    .filter(term=>term.length>1 && term.length<=40 && !units.has(term));
  const focus=[...new Set(terms(symptom))].slice(0,18).join(' ');
  const query=[...new Set([...terms(focus),...terms(metrics),...terms(context)])].slice(0,36).join(' ');
  const packet={query,focus,index:corpusPath?'configured SQLite index':'bundled manifests',status:'no_matches',findings:[]};
  if (!query) return packet;
  try {
    const {corpus}=await search({query,target_terms:focus||query,memory:[]},python,corpusPath,5000);
    for (const row of corpus) {
      const {url,revision,sha256}=row.source;
      packet.findings.push({id:row.id,title:row.title,finding:row.finding,
        model:row.model,hardware:row.hardware,nodes:row.nodes,engine:row.engine,engine_revision:row.engine_revision,
        quantization:row.quantization,workload:row.workload,
        measurements:row.measurements.slice(0,4),measurement_count:row.measurements.length,
        limitations:row.limitations,source:{url,revision,sha256,locator:row.locator}});
    }
    if (packet.findings.length) packet.status='matched';
  } catch {
    packet.status='unavailable';
    packet.findings=[];
  }
  return packet;
}

/** Select a result from an adapter-verified report and cite it alongside the ranked prior evidence. */
export async function lookupTracedMeasurement(trace, { requestId, reportPointer, focus = '' }, options) {
  const request = trace.requests.find(r => r.request_id === requestId);
  if (!request) throw new Error('Lab request is absent from this Factory run');
  if (request.report_status !== 'valid') throw new Error('Measurement lookup requires a valid ingested report');
  const report = request.report;
  const cell = report.results.find(result => result.report_pointer === reportPointer);
  if (!cell) throw new Error('Result pointer is absent from this Lab report');
  if (typeof focus !== 'string') throw new TypeError('Title focus must be text');
  const tokens = cell.metric.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? [];
  const query = [...new Set(tokens.filter(token => !units.has(token)))].join(' ');
  const findings = await search({
    query, target_terms: focus.trim() || query, memory: journalEvidence(options.journal, trace.run_id),
  }, options.python, options.corpusPath);
  return {
    schema: 'software-factory-rsi/measurement-lookup/1',
    measurement: {
      factory_run_id: trace.run_id, task_id: trace.task_id, request_id: requestId, lab_task_id: request.lab_task_id,
      contract_id: request.contract_id, contract_sha256: request.contract_sha256,
      release_digest: request.release_digest, admitted_release_digest: request.admitted_release_digest,
      subject: request.arms[cell.arm] ?? null, outcome: report.outcome, lab: report.lab, report_limits: report.limits,
      report_artifact: report.artifact, result: cell,
    },
    ...findings,
  };
}
