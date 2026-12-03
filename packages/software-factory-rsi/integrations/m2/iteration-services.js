import {execFile} from 'node:child_process';
import {createHash} from 'node:crypto';
import {mkdir, readFile, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {revisionReader} from './inspection.js';

const scripts = Object.fromEntries(['private_build', 'candidate_delivery'].map(name =>
  [name, fileURLToPath(new URL('./' + name + '.py', import.meta.url))]));
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const nonempty = value => typeof value === 'string' && value.trim().length > 0;

// The approval pins model destinations. Credentials stay in the producer environment.
export function checkModelSettings(host) {
  for (const role of ['proposer', 'critic']) {
    const settings = host[role];
    const url = new URL(settings.url);
    const local = ['127.0.0.1', '[::1]', 'localhost'].includes(url.hostname);
    if (!(url.protocol === 'https:' || (local && url.protocol === 'http:')) ||
        url.username || url.password || url.search || url.hash || !nonempty(settings.model) ||
        !Number.isSafeInteger(settings.max_output_tokens) || settings.max_output_tokens < 1 ||
        settings.max_output_tokens > 8192) throw new Error('Invalid approved ' + role + ' configuration');
  }
  if (host.proposer.model === host.critic.model) throw new Error('Pin distinct proposer and critic models');
}

export async function readCandidateSources(config, plan, files) {
  const sources = {};
  const reader = await revisionReader({factoryPath:config.factoryPath,revision:plan.base_revision,
    profile:config.profile,now:Date.now});
  for (const name of plan.mutable_paths) {
    const {data,reason} = await reader.read(name,{maxBytes:128 * 1024,remainingMs:reader.timeout()});
    if (!data) throw new Error(name + ': ' + reason);
    if (files.find(f => f.path === name)?.sha256 !== hash(data)) throw new Error('Source differs from author scope: ' + name);
    sources[name] = data.toString('utf8');
  }
  return sources;
}

const contracts = {
  proposer:'Return a JSON object with hypothesis, prediction, disproved_if and patch (one Git unified diff relative to the pinned Factory revision). To stop, return {"stop":true,"reason":"..."}.',
  critic:'Review the actual patch against the supplied skill. Return a JSON object with verdict ("pass" or "reject") and reason. You cannot authorize qualification or admission.',
};

export async function invokeIterationModel({role, host, skill, context, attemptCost, deadline}) {
  const settings = host[role];
  const messages = [{role:'system',content:skill.text + '\n' + contracts[role]},
    {role:'user',content:JSON.stringify(context)}];
  // Reserve two independent calls at approval. Byte length conservatively bounds
  // input tokens for the supported byte-level tokenizers, including a framing allowance.
  const limit = Math.floor(attemptCost.tokens / 2);
  if (Buffer.byteLength(JSON.stringify(messages)) + 256 + settings.max_output_tokens > limit) {
    throw new Error('Model context and output exceed the per-call share of the attempt token reservation');
  }
  const token = process.env['RSI_' + role.toUpperCase() + '_API_KEY'];
  const timeout = Math.min(120000, Date.parse(deadline) - Date.now());
  if (timeout < 1) throw new Error('Iteration deadline expired');
  const res = await fetch(settings.url, {method:'POST',redirect:'error',signal:AbortSignal.timeout(timeout),
    headers:{'Content-Type':'application/json',...(token ? {Authorization:'Bearer ' + token} : {})},
    body:JSON.stringify({model:settings.model,messages,stream:false,max_tokens:settings.max_output_tokens,
      response_format:{type:'json_object'}})});
  if (!res.ok) throw new Error(role + ' endpoint returned HTTP ' + res.status);
  const chunks = [];
  let bytes = 0;
  for await (const chunk of res.body) {
    bytes += chunk.length;
    if (bytes > 256 * 1024) throw new Error('Model reply exceeds byte limit');
    chunks.push(chunk);
  }
  const response = JSON.parse(Buffer.concat(chunks).toString());
  if (response.choices?.[0]?.finish_reason !== 'stop' ||
      !Number.isSafeInteger(response.usage?.total_tokens) || response.usage.total_tokens < 1 ||
      response.usage.total_tokens > limit) throw new Error('Incomplete or unaccounted model reply');
  return JSON.parse(response.choices[0].message.content);
}

export function checkProposal(proposal, paths) {
  if (![proposal.hypothesis, proposal.prediction, proposal.disproved_if, proposal.patch].every(nonempty) ||
      Buffer.byteLength(proposal.patch) > 128 * 1024 || proposal.patch.includes('\0')) {
    throw new Error('A candidate requires a bounded patch, a hypothesis and a falsifiable prediction');
  }
  const lines = proposal.patch.split('\n');
  const headers = lines.filter(line => line.startsWith('diff --git '));
  if (!headers.length || headers.some(h => !paths.some(p => h === 'diff --git a/' + p + ' b/' + p)) ||
      lines.some(line => /^(?:rename |copy |new file mode|deleted file mode|old mode|new mode|GIT binary patch)/.test(line))) {
    throw new Error('Only edits to the approved existing files are allowed');
  }
  const additions = lines.filter(line => line.startsWith('+') && !line.startsWith('+++')).join('\n');
  if (/\b(?:curl|wget|pip\d*\s+install|npm\s+install|apt(?:-get)?\s+install)\b|BEGIN [A-Z ]*PRIVATE KEY|(?:api_key|password|access_token)\s*=|(?:benchmark|fixture|grader)[/_-]/i.test(additions)) {
    throw new Error('Patch contains a network install, credential or evaluation-specific reference');
  }
}

export function callIterationBridge(script, input, python, timeout) {
  return new Promise((resolve, reject) => {
    const child = execFile(python, ['-I','-B',scripts[script]], {timeout,maxBuffer:2*1024*1024}, (err, stdout, stderr) => {
      if (err) {
        const line = stderr.trim().split('\n').at(-1);
        let detail;
        try {detail = JSON.parse(line);} catch { /* plain-text Factory bridge diagnostic */ }
        const error = new Error(script + ': ' + (detail?.error || line || 'call failed').slice(0,500));
        error.uncertain = Boolean(err.killed || err.signal || detail?.status === 'uncertain');
        reject(error);return;
      }
      try {resolve(JSON.parse(stdout));} catch {reject(new Error('Invalid JSON from ' + script));}
    });
    child.stdin.on('error', reject);
    child.stdin.end(JSON.stringify(input));
  });
}

export function candidatePatch(directory, proposal) {
  const sha = hash(proposal.patch);
  return {patch:path.join(directory,sha + '.patch'),patch_sha256:sha};
}

export async function writeCandidatePatch(directory, proposal) {
  await mkdir(directory, {recursive:true, mode:0o700});
  const {patch:file,patch_sha256:sha} = candidatePatch(directory,proposal);
  try {await writeFile(file, proposal.patch, {flag:'wx',mode:0o600});}
  catch (e) {if (e.code !== 'EEXIST') throw e;}
  if (hash(await readFile(file)) !== sha) throw new Error('Private candidate patch changed on disk');
}
