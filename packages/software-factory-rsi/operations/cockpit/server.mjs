import { timingSafeEqual } from 'node:crypto';
import { spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { isAbsolute, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { projectStatus } from './status.mjs';
import { readPlannerDiff } from './planner-diff.mjs';
import { readRunEvidence } from './run-evidence.mjs';
import { InvestigationFeed } from './investigations.mjs';

const base = '/factory-cockpit/';
const home = base + 'rsi.html';
const assets = new Map([
  [home, 'text/html; charset=utf-8'],
  [base + 'investigations.html', 'text/html; charset=utf-8'],
  [base + 'investigations.js', 'text/javascript; charset=utf-8'],
  [base + 'investigations.css', 'text/css; charset=utf-8'],
  [base + 'cockpit.js', 'text/javascript; charset=utf-8'],
  [base + 'cockpit.css', 'text/css; charset=utf-8'],
  [base + 'fonts/geist.css', 'text/css; charset=utf-8'],
  [base + 'fonts/geist-latin.woff2', 'font/woff2'],
  [base + 'fonts/geist-mono-latin.woff2', 'font/woff2'],
  [base + 'fonts/OFL.txt', 'text/plain; charset=utf-8'],
]);
const tokenPattern = /^[a-f0-9]{64}$/;
const controlRoute = '/operator/orchestration';
const modes = ['Manual', 'Autonomous'];
const jsonType = 'application/json; charset=utf-8';
const orchestrator = fileURLToPath(new URL('../orchestrator.mjs', import.meta.url));
const conflicts = new Set([
  'Allowance changed. Refresh and retry.',
  'Budget changed. Refresh and try again.',
  'Mode changed. Refresh and retry.',
  'RSI is already started.',
  'Enter a positive token allowance.',
  'Manual mode and an active allowance are required.',
  'Manual mode, verified warmup and an active allowance are required.',
  'This fix proposal has changed.',
  'This proposal has changed. Review the current log entry.',
  'This proposal already has approval.',
]);

function executeControl(input, stateDir, script) {
  const env = { ...process.env, RSI_OPERATIONS_DIR: stateDir };
  delete env.RSI_OPERATOR_TOKEN;
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [script, 'control'], {
      env, stdio: ['pipe', 'pipe', 'ignore'], timeout: 15000, windowsHide: true,
    });
    let output = '';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      output += chunk;
      if (output.length > 8192) child.kill();
    });
    child.stdin.on('error', reject);
    child.once('error', reject);
    child.once('close', code => {
      if (code === null || output.length > 8192) {
        reject(new Error('Controller response was interrupted'));
        return;
      }
      try {
        const result = JSON.parse(output);
        if (code === 0 && result?.ok === true) resolve({ ok: true });
        else if (conflicts.has(result?.error)) resolve({ ok: false, error: result.error });
        else reject(new Error('Controller did not confirm the request'));
      } catch (error) {
        reject(error);
      }
    });
    child.stdin.end(JSON.stringify(input));
  });
}

function send(response, code, data, type = jsonType) {
  const verb = response.req.method;
  const body = Buffer.isBuffer(data) ? data : Buffer.from(JSON.stringify(data));
  response.writeHead(code, { 'Content-Type': type, 'Content-Length': body.length });
  response.end(verb === 'HEAD' ? undefined : body);
}

async function readState(stateDir, relative) {
  try {
    return JSON.parse(await readFile(join(stateDir, relative), 'utf8'));
  } catch {
    return null;
  }
}

const identifier = value => typeof value === 'string' && /^[A-Za-z0-9_.:/-]{1,512}$/.test(value);

function validControl(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)
    || !(body.expected === null || identifier(body.expected))) return false;
  if (body.action === 'reply') {
    return Object.keys(body).every(key => ['action', 'expected', 'key', 'kind', 'approval', 'text'].includes(key))
      && identifier(body.key) && tokenPattern.test(body.approval)
      && ['diagnosis', 'fix'].includes(body.kind) && ['approve', 'reject'].includes(body.text);
  }
  if (!['start', 'mode'].includes(body.action) || !modes.includes(body.mode) || !identifier(body.modeVersion)) return false;
  if (!Object.keys(body).every(key => ['action', 'expected', 'mode', 'modeVersion', 'tokens', 'days'].includes(key))) return false;
  if (body.action === 'mode' && body.tokens === undefined) return body.days === undefined;
  return Number.isSafeInteger(body.tokens) && body.tokens >= (body.action === 'start' ? 1 : 0) && [1, 7, 30].includes(body.days);
}

async function readControl(request) {
  const length = Number(request.headers['content-length']);
  if (request.headers['content-type']?.split(';')[0] !== 'application/json'
    || !Number.isSafeInteger(length) || length < 1 || length > 2048) throw new Error('Invalid control body');
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  if (!validControl(body)) throw new Error('Invalid control input');
  return body;
}

export function createCockpitServer({ stateDir, operatorToken, controlScript = orchestrator }) {
  if (typeof stateDir !== 'string' || !isAbsolute(stateDir)) throw new Error('Set RSI_OPERATIONS_DIR to an absolute path.');
  if (operatorToken && !tokenPattern.test(operatorToken)) throw new Error('RSI_OPERATOR_TOKEN must contain 64 lowercase hexadecimal characters.');
  const operatorSecret = operatorToken ? Buffer.from(operatorToken, 'hex') : null;
  const investigations = new InvestigationFeed(stateDir);
  const server = createServer(async (request, response) => {
    response.setHeader('Cache-Control', 'no-store');
    response.setHeader('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'");
    response.setHeader('Referrer-Policy', 'no-referrer');
    response.setHeader('X-Content-Type-Options', 'nosniff');
    const { host, origin } = request.headers;
    const port = server.address().port;
    const hosts = [`127.0.0.1:${port}`, `localhost:${port}`];
    if (!hosts.includes(host) || (origin !== undefined && origin !== `http://${host}`)) {
      send(response, 403, { error: 'Loopback requests only.' });
      return;
    }

    const pathname = request.url.split('?')[0];
    const presented = request.headers['x-rsi-operator'];
    const authorized = operatorSecret && typeof presented === 'string' && tokenPattern.test(presented)
      && timingSafeEqual(operatorSecret, Buffer.from(presented, 'hex'));
    if (pathname === controlRoute && request.method === 'POST') {
      if (!authorized || origin !== `http://${host}`) {
        send(response, 403, { error: 'Operator access is required.' });
        return;
      }
      let input;
      try {
        input = await readControl(request);
      } catch {
        send(response, 400, { error: 'Invalid operator request.' });
        return;
      }
      try {
        const result = await executeControl(input, stateDir, controlScript);
        send(response, result.ok ? 200 : 409, result);
      } catch {
        send(response, 503, { error: 'The controller did not confirm the request. Refresh before retrying.' });
      }
      return;
    }
    if (!['GET', 'HEAD'].includes(request.method)) {
      response.setHeader('Allow', pathname === controlRoute ? 'POST' : 'GET, HEAD');
      send(response, 405, { error: 'Method not allowed.' });
      return;
    }
    if (['/', '/live/'].includes(pathname)) {
      response.writeHead(302, { Location: home });
      response.end();
      return;
    }
    const thread = /^\/operator\/investigations(?:\/([a-f0-9]{64}))?$/.exec(pathname);
    if (thread) {
      if (!authorized) return send(response,403,{error:'Operator access is required.'});
      try {
        const data=investigations.read(thread[1]);
        return data ? send(response,200,data) : send(response,404,{error:'Investigation not found.'});
      } catch { return send(response,503,{error:'Investigation journal unavailable.'}); }
    }
    const admission = /^\/operator\/planner-diff\/([a-f0-9]{64})$/.exec(pathname);
    if (admission) {
      if (!authorized) return send(response,403,{error:'Operator access is required.'});
      try {
        const diff=readPlannerDiff(stateDir,admission[1]);
        return diff ? send(response,200,diff) : send(response,404,{error:'No recorded compiler diff.'});
      } catch { return send(response,503,{error:'Compiler diff unavailable.'}); }
    }
    const runEvidence = /^\/operator\/run-evidence\/([a-f0-9]{24})$/.exec(pathname);
    if (runEvidence) {
      if (!authorized) return send(response,403,{error:'Operator access is required.'});
      try {
        const [view,manifest] = await Promise.all([readState(stateDir,'view/status.json'),readState(stateDir,'view/report-sources.json')]);
        const result = await readRunEvidence(runEvidence[1],view,manifest);
        return result ? send(response,200,result) : send(response,404,{error:'No current verified run source.'});
      } catch { return send(response,503,{error:'Run evidence is temporarily unavailable.'}); }
    }
    if (pathname === '/status.json') {
      if (presented !== undefined && !authorized) {
        send(response, 403, { error: 'Operator session is invalid.' });
        return;
      }
      const [view, worker, map, devices, intake] = await Promise.all([
        readState(stateDir, 'view/status.json'),
        readState(stateDir, 'orchestrator/status.json'),
        readState(stateDir, 'view/map.json'),
        authorized ? readState(stateDir, 'view/studio-devices.json') : null,
        readState(stateDir, 'triage/context.json'),
      ]);
      send(response, 200, projectStatus(view, worker, map, Boolean(authorized), devices, intake));
      return;
    }
    const type = assets.get(pathname);
    if (!type) {
      send(response, 404, { error: 'Page not found.' });
      return;
    }
    try {
      const body = await readFile(new URL('./public' + pathname, import.meta.url));
      send(response, 200, body, type);
    } catch {
      send(response, 503, { error: 'Cockpit asset unavailable.' });
    }
  });
  server.requestTimeout = 15000;
  server.on('close',()=>investigations.close());
  server.headersTimeout = 10000;
  return server;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const port = Number(process.env.RSI_COCKPIT_PORT ?? '19207');
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('RSI_COCKPIT_PORT must be a valid port.');
  createCockpitServer({
    stateDir: process.env.RSI_OPERATIONS_DIR,
    operatorToken: process.env.RSI_OPERATOR_TOKEN,
  }).listen(port, '127.0.0.1', () => {
    console.log(`RSI cockpit at http://127.0.0.1:${port}/live/`);
  });
}
