import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { digest } from '../../rsi/records/index.js';

const script = fileURLToPath(new URL('./reproduction_bridge.py', import.meta.url));
const terminalFailure = new Set(['rejected', 'failed', 'cancelled']);

export function nativeProducer(python = process.platform === 'win32' ? 'python' : 'python3') {
  return input => new Promise((resolve, reject) => {
    const child = execFile(python, ['-I', '-B', '-X', 'utf8', script],
      {timeout:180_000, maxBuffer:1024 * 1024, windowsHide:true}, (error, stdout, stderr) => {
        if (error) {
          reject(new Error(stderr.trim().split('\n').at(-1)?.slice(0, 500) || 'Factory Lab Manager bridge unavailable'));
          return;
        }
        try { resolve(JSON.parse(stdout)); } catch { reject(new Error('Invalid reply from Factory Lab Manager bridge')); }
      });
    child.stdin.on('error', reject);
    child.stdin.end(JSON.stringify(input));
  });
}

// This is the LabManager.send identity; keep the public Factory and private RSI records separate.
export const labRequestId = (task, pkg, key) => 'labreq-' + digest([task, pkg, key].join('\0')).slice(0,24);

export function producerBridge(call, producer) {
  async function invoke(operation, intent) {
    const result = await call({...producer, operation, idem_key:intent.key});
    const requestId = labRequestId(producer.task_id, producer.package_id, intent.key);
    if (result.request_id !== requestId || result.run_id !== producer.run_id ||
        result.task_id !== producer.task_id || result.package_id !== producer.package_id ||
        result.endpoint_sha256 !== producer.endpoint_sha256) throw new Error('Lab reply differs from the frozen request');
    if (result.state === 'not_found') return null;
    if (result.state === 'deferred_busy') throw new Error('Lab is busy with Factory work; reproduction deferred');
    const reported = result.state === 'reported';
    const failed = terminalFailure.has(result.state) || (reported && result.report?.valid !== true);
    const receipt = {...intent.request, adapter_version:intent.adapter_version, arguments_used:intent.request,
      status:failed ? 'failed' : reported ? 'completed' : 'running', job_id:requestId, lab_state:result.state};
    if (reported && !failed) {
      if (!/^[0-9a-f]{64}$/.test(result.report.artifact?.sha256)) throw new Error('Lab report lacks an immutable Factory artifact');
      receipt.report_sha256 = result.report.artifact.sha256;
    }
    if (failed) receipt.reason = result.report?.problems?.join(', ') || ('Lab request ' + result.state);
    return receipt;
  }
  return {
    jobId: key => labRequestId(producer.task_id, producer.package_id, key),
    async submit(intent) {
      const receipt = await invoke('submit', intent);
      if (!receipt) throw new Error('No submission acknowledgement from the Lab Manager');
      return receipt;
    },
    async lookup(intent) {
      const receipt = await invoke('lookup', intent);
      return receipt ? {idempotency_key:intent.key, state:'found', receipt}
        : {idempotency_key:intent.key, state:'not_found', authoritative:true, deduplication_supported:true};
    },
  };
}
