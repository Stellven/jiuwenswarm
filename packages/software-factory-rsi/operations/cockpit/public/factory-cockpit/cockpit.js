const el = id => document.getElementById(id);
const text = (id, value) => { el(id).textContent = value; };
const format = value => Number.isFinite(value) ? value.toLocaleString() : '—';
const recent = (at, limit) => at && Math.abs(Date.now() - Date.parse(at)) < limit;
const stamp = at => at ? new Date(at).toLocaleString() : 'Unavailable';
const stages = ['Observe', 'Diagnose', 'Experiment', 'Change', 'Critic', 'Qualify', 'Promote', 'Record'];
const handoffStates = new Map([
  ['waiting_report', 'Waiting for report'],
  ['rejected', 'Receipt rejected'],
  ['needs_evidence', 'More evidence needed'],
  ['assessed', 'Assessed'],
  ['resumed', 'Reproduction resumed'],
  ['observed', 'Observed'],
]);
const control = el('controls');
const controlForm = el('control-form');
const replyForm = el('reply');
let status;
let panel;
let stage = 'Observe';
let proposalId;
let replied;
let loading;
let writing;
let initialPanel;
let selectedRun;
let sourceSignature;
let mapLimit = 20;

function readOperatorLink() {
  const entry = /^#operator=([a-f0-9]{64})(?:&panel=(start|settings|logs))?$/.exec(location.hash);
  if (!entry) return false;
  sessionStorage.setItem('rsiOperator', entry[1]);
  initialPanel = entry[2] ?? 'settings';
  history.replaceState(null, '', location.pathname + location.search + (initialPanel === 'logs' ? '#logs' : ''));
  return true;
}
readOperatorLink();

function operatorHeader() {
  const token = sessionStorage.getItem('rsiOperator');
  return token ? { 'X-RSI-Operator': token } : {};
}

function connected(snapshot) {
  return recent(snapshot?.at, 45_000) && recent(snapshot?.orchestration?.at, 45_000);
}

function periodActive(allowance) {
  return allowance?.active && Date.parse(allowance.expires) > Date.now();
}

function ready(snapshot) {
  return snapshot?.operator && connected(snapshot) && snapshot.usage?.ready && snapshot.orchestration?.modeVersion;
}

function showNote(message) {
  text('operator-note', message);
  el('operator-note').hidden = !message;
}

function makeStages() {
  for (const name of stages) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = name;
    button.setAttribute('aria-pressed', String(name === stage));
    button.addEventListener('click', () => {
      stage = name;
      for (const choice of el('stages').querySelectorAll('button')) {
        choice.setAttribute('aria-pressed', String(choice === button));
      }
      renderOutput();
    });
    const item = document.createElement('li');
    item.append(button);
    el('stages').append(item);
  }
}

function renderOutput() {
  text('output-title', 'Output / ' + stage);
  let value;
  const { sources, map, orchestration, usage } = status ?? {};
  if (stage === 'Observe' && sources) value = { observers: sources, factoryMap: map };
  if (stage === 'Diagnose' && orchestration) {
    value = { state: orchestration.state, mode: orchestration.mode, pending: orchestration.pending?.kind ?? null };
  }
  if (stage === 'Change' && orchestration?.pending?.kind === 'fix') value = { state: 'A fix recommendation awaits review in Logs.' };
  if (stage === 'Record' && usage) value = { tokensUsed: usage.tokens, modelCalls: usage.modelCalls, agents: usage.workers };
  el('output-content').hidden = !value;
  el('output-empty').hidden = Boolean(value);
  text('output-empty', status ? 'No published evidence for this stage.' : 'Waiting for published status.');
  text('output-content', value ? JSON.stringify(value, null, 2) : '');
}

function renderLogs(orchestration) {
  const list = el('log-list');
  const messages = orchestration?.logs ?? [];
  const signature = JSON.stringify(messages);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren();
  for (const entry of [...messages].reverse()) {
    const row = document.createElement('p');
    const when = document.createElement('time');
    when.textContent = entry.at ? new Date(entry.at).toLocaleTimeString([], { hour12: false }) : '—';
    if (entry.at) when.dateTime = entry.at;
    const message = document.createElement('span');
    message.textContent = entry.message;
    row.append(when, message);
    list.append(row);
  }
  if (!messages.length) list.textContent = 'No published orchestration events.';
}

function renderReply(pending, editable) {
  if (pending?.approval !== proposalId) {
    proposalId = pending?.approval;
    replyForm.reset();
  }
  replyForm.hidden = !pending || !editable || pending.approval === replied;
  if (replyForm.hidden) {
    if (!status?.operator) {
      text('proposal-message', '');
      text('proposal-context', '');
      el('proposal-references').replaceChildren();
    }
    return;
  }
  text('proposal-title', pending.kind === 'fix' ? 'Review fix recommendation' : 'Review diagnosis proposal');
  let context = pending.kind === 'fix'
    ? 'Approval records the recommendation for private iteration planning.'
    : 'Approval permits a read-only diagnosis of the pinned evidence.';
  if (pending.quantity && pending.measured !== null && pending.baseline !== null) {
    context = pending.quantity + ' measured ' + format(pending.measured) + ' versus baseline ' +
      format(pending.baseline) + (pending.unit ? ' ' + pending.unit : '') + '. ' + context;
  }
  text('proposal-context', context);
  text('proposal-message', pending.message ?? '');
  el('proposal-message').hidden = !pending.message;
  el('proposal-evidence').hidden = !pending.evidence.length;
  el('proposal-references').replaceChildren(...pending.evidence.map(ref => {
    const item = document.createElement('li');
    const code = document.createElement('code');
    code.textContent = 'sha256 ' + ref;
    item.append(code);
    return item;
  }));
  el('reply-send').disabled = Boolean(writing);
}

function renderResources(resources) {
  el('capacity').hidden = !resources;
  if (!resources) return;
  const scale = (value, by) => Number.isFinite(value) ? Math.round(value / by * 10) / 10 : null;
  const pair = (used, total, unit, by = 1) => format(scale(used, by)) + ' / ' + format(scale(total, by)) + ' ' + unit;
  const values = [
    ['RSI CPU', pair(resources.cpu, resources.cpuLimit, 'cores')],
    ['RSI memory', pair(resources.memory, resources.memoryLimit, 'GiB', 2 ** 30)],
    ['Host CPU', resources.hostCpu === null ? '—' : format(resources.hostCpu) + '%'],
    ['Host memory', pair(resources.hostMemory, resources.hostMemoryTotal, 'GiB', 2 ** 30)],
    ...resources.gpus.map((device, index) => [
      'GPU ' + (index + 1),
      (device.utilization === null ? '—' : format(device.utilization) + '%') + ' · ' +
        pair(device.memory, device.memoryTotal, 'MiB'),
    ]),
  ];
  el('resource-usage').replaceChildren(...values.map(([name, value]) => {
    const row = document.createElement('div');
    const term = document.createElement('dt');
    term.textContent = name;
    const definition = document.createElement('dd');
    definition.textContent = value;
    row.append(term, definition);
    return row;
  }));
}

function renderRun() {
  const sources = status?.operatorSources;
  const proposedRun = status?.orchestration?.pending?.runId;
  const allRuns = (sources?.observers ?? []).flatMap(observer => observer.runs);
  const runId = selectedRun ?? (allRuns.some(run => run.id === proposedRun) ? proposedRun : undefined) ?? allRuns[0]?.id;
  el('choose-run').value = runId ?? '';
  const matching = (sources?.observers ?? []).filter(observer => observer.runs.some(run => run.id === runId));
  const details = matching.map(observer => {
    const run = observer.runs.find(receipt => receipt.id === runId);
    return { ...run, observer: observer.service, store: observer.root,
      ...(observer.receipt?.run === runId && { reportReceipt: observer.receipt }) };
  });
  text('run-linkage', proposedRun
    ? 'Run in current proposal: ' + proposedRun + (allRuns.some(run => run.id === proposedRun) ? '' : ' · waiting for an observed receipt')
    : allRuns.length ? '' : 'No observed runs published.');
  text('run-details', details.length ? JSON.stringify(details, null, 2) : '');
  el('run-details').hidden = !details.length;
}

function renderMapFiles() {
  const map = status?.operatorSources?.map;
  const filter = el('map-search').value.toLowerCase();
  const matches = (map?.files ?? []).filter(file => file.path.toLowerCase().includes(filter));
  el('map-more').hidden = matches.length <= mapLimit;
  el('map-files').replaceChildren(...matches.slice(0, mapLimit).map(file => {
    const row = document.createElement('details');
    const label = document.createElement('summary');
    label.textContent = file.path;
    const citation = document.createElement('p');
    citation.textContent = 'sha256 ' + file.sha256 + ' · ' + format(file.findings) + ' findings';
    row.append(label, citation);
    return row;
  }));
  if (map && !matches.length) text('map-files', 'No matching source files.');
}

function renderOperatorSources(sources, summary) {
  el('runs-panel').hidden = el('map-panel').hidden = !sources;
  if (!sources) {
    // Clear the previous session's private content if its authority expires.
    if (sourceSignature) {
      text('studio-details', '');
      text('run-details', '');
      text('run-linkage', '');
      text('failed-list', '');
      text('map-ref', '');
      text('map-description', '');
      text('map-questions', '');
      text('map-files', '');
      el('choose-run').replaceChildren();
      el('map-search').value = '';
    }
    sourceSignature = undefined;
    return;
  }
  const signature = JSON.stringify(sources);
  if (sourceSignature !== signature) {
    sourceSignature = signature;
    el('studio-details').replaceChildren(...sources.studios.map(studio => {
      const row = document.createElement('p');
      const listener = document.createElement('strong');
      listener.textContent = studio.listener ?? 'Studio listener';
      const coverage = ' · ' + (studio.active ? 'Active' : 'Unavailable') + ' · ' +
        format(studio.matched) + ' / ' + studio.runs.length + ' observed';
      row.append(listener, document.createTextNode(coverage + (studio.root ? ' · ' + studio.root : '')));
      return row;
    }));
    const runs = new Map(sources.observers.flatMap(observer => observer.runs).map(run => [run.id, run]));
    if (!runs.has(selectedRun)) selectedRun = undefined;
    el('choose-run').replaceChildren(...[...runs.values()].map(run => {
      const choice = document.createElement('option');
      choice.value = run.id;
      choice.textContent = run.id + (run.task ? ' · ' + run.task : '');
      return choice;
    }));
    el('choose-run').disabled = !runs.size;
    el('failed-details').hidden = !sources.failedRuns.length;
    el('failed-list').replaceChildren(...sources.failedRuns.map(run => {
      const item = document.createElement('li');
      const line = document.createElement('strong');
      line.textContent = run.run + ' · ' + run.state + ' · ' +
        (run.observed ? 'Observed by RSI' : 'Awaiting observer receipt');
      const summary = document.createElement('p');
      summary.textContent = [run.summary, run.task, run.studio, run.at ? stamp(run.at) : null,
        run.record ? 'Record ' + run.record : null].filter(Boolean).join(' · ');
      item.append(line, summary);
      if (runs.has(run.run)) {
        const link = document.createElement('button');
        link.type = 'button';
        link.textContent = 'View observed receipt';
        link.addEventListener('click', () => {
          selectedRun = run.run;
          renderRun();
          el('choose-run').focus();
        });
        item.append(link);
      }
      return item;
    }));
    const map = sources.map;
    text('map-ref', map?.ref ? 'sha256 ' + map.ref : '');
    text('map-description', map ? format(summary.files) + ' files · ' + format(summary.findings) +
      ' retained findings · ' + stamp(summary.created) + (map.partial ? ' · partial inspection' : '')
      : 'Waiting for a verified Factory map.');
    el('map-search').disabled = !map;
    el('map-citations').hidden = !map?.questions.length;
    el('map-questions').replaceChildren(...(map?.questions ?? []).map(row => {
      const item = document.createElement('li');
      item.textContent = row.question + ' · ' + format(row.findings) + ' findings';
      return item;
    }));
    renderMapFiles();
  }
  renderRun();
}

function renderHandoff(summary, operatorHandoff, operatorSources) {
  el('handoff-empty').hidden = Boolean(summary);
  el('handoff-counts').hidden = !summary;
  text('handoff-total', summary ? format(summary.total) + (summary.total === 1 ? ' handoff' : ' handoffs') : '');
  el('handoff-counts').replaceChildren(...(summary ? [...handoffStates].map(([state, label]) => {
    const row = document.createElement('div');
    const term = document.createElement('dt');
    term.textContent = label;
    const definition = document.createElement('dd');
    definition.textContent = format(summary.counts[state]);
    row.append(term, definition);
    return row;
  }) : []));

  const limited = operatorHandoff && operatorHandoff.items.length < summary.total;
  el('handoff-operator').hidden = !operatorHandoff || (!operatorHandoff.error && !operatorHandoff.items.length && !limited);
  text('handoff-error', operatorHandoff?.error ?? '');
  el('handoff-error').hidden = !operatorHandoff?.error;
  text('handoff-coverage', limited ? 'Showing ' + format(operatorHandoff.items.length) + ' of ' + format(summary.total) + ' handoffs.' : '');
  el('handoff-coverage').hidden = !limited;

  const list = el('handoff-items');
  const items = operatorHandoff?.items ?? [];
  const runIds = new Set((operatorSources?.observers ?? []).flatMap(observer => observer.runs.map(run => run.id)));
  const signature = JSON.stringify(items.map(item => [item, runIds.has(item.runId)]));
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren(...items.map(item => {
    const entry = document.createElement('details');
    entry.dataset.handoffStatus = item.status;
    const heading = document.createElement('summary');
    heading.textContent = [handoffStates.get(item.status), item.runId, item.requestId].filter(Boolean).join(' · ');
    entry.append(heading);
    if (item.reason) {
      const reason = document.createElement('p');
      reason.textContent = item.reason;
      entry.append(reason);
    }
    const fields = [
      ['Factory run', item.runId], ['Lab request', item.requestId], ['Task', item.taskId],
      ['Lab package', item.packageId], ['Release digest', item.releaseDigest], ['Report SHA-256', item.reportSha256],
      ['Observer receipt', item.receiptId], ['Receipt SHA-256', item.receiptSha256],
      ['Source ID', item.sourceId], ['Reproduction key', item.reproductionKey],
        ...(item.comparisonRefs ?? []).map(ref => ['Automatic comparison', [ref.id, ref.sha256].filter(Boolean).join(' · ')]),
      ...item.assessmentRefs.map(ref => ['Assessment reference', [ref.id, ref.sha256].filter(Boolean).join(' · ')]),
      ...item.opportunityRefs.map(ref => ['Opportunity reference', [ref.id, ref.sha256].filter(Boolean).join(' · ')]),
    ];
    const lineage = document.createElement('dl');
    for (const [label, value] of fields) {
      if (!value) continue;
      const row = document.createElement('div');
      const term = document.createElement('dt');
      term.textContent = label;
      const definition = document.createElement('dd');
      const code = document.createElement('code');
      code.textContent = value;
      definition.append(code);
      row.append(term, definition);
      lineage.append(row);
    }
    entry.append(lineage);
    if (runIds.has(item.runId)) {
      const link = document.createElement('a');
      link.href = '#runs-panel';
      link.textContent = 'View observed run';
      link.addEventListener('click', () => {
        selectedRun = item.runId;
        renderRun();
        el('choose-run').focus({ preventScroll: true });
      });
      entry.append(link);
    }
    return entry;
  }));
}

function render() {
  const { at, operator, orchestration, sources, usage, map, resources, reportHandoff, operatorReportHandoff, operatorSources } = status ?? {};
  const allowance = usage?.allowance;
  const running = Boolean(orchestration?.started && periodActive(allowance) && allowance.used < allowance.tokens);
  el('start').disabled = Boolean(!ready(status) || running || writing);
  text('start', running ? 'RSI started' : 'Start RSI');
  el('start').title = operator ? 'Set the token allowance and orchestration mode' : 'Operator access is required to start RSI';
  text('snapshot', at ? (recent(at, 45_000) ? 'Live' : 'Stale') + ' · ' + stamp(at) : 'Waiting for observer status');
  text('orchestrator-state', connected(status) ? orchestration.state : 'Orchestrator status unavailable');
  text('usage-tokens', format(usage?.tokens));
  text('model-calls', format(usage?.modelCalls));
  text('workers', usage?.workers ? format(usage.workers.reduce((sum, agent) => sum + agent.count, 0)) : '—');
  el('worker-roles').replaceChildren(...(usage?.workers ?? []).map(agent => {
    const item = document.createElement('li');
    item.textContent = agent.role + ' · ' + format(agent.count);
    return item;
  }));
  text('observers', sources ? sources.polling + ' / ' + sources.observers : '—');
  text('studios', sources ? sources.activeStudios + ' / ' + sources.studios : '—');
  text('runs', format(sources?.monitoredRuns));
  text('failed-runs', format(sources?.failedRuns));
  text('map', format(map?.files));
  renderResources(resources);
  renderLogs(orchestration);
  const pending = connected(status) ? orchestration?.pending : null;
  renderReply(pending, ready(status) && orchestration.mode === 'Manual'
    && periodActive(allowance) && allowance.used < allowance.tokens);
  renderOutput();
  renderOperatorSources(operatorSources, map);
  renderHandoff(reportHandoff, operator && operatorReportHandoff, operatorSources);
}

async function poll() {
  if (loading) return loading;
  loading = (async () => {
    try {
      let response = await fetch('/status.json', { headers: operatorHeader() });
      if (response.status === 403 && sessionStorage.getItem('rsiOperator')) {
        sessionStorage.removeItem('rsiOperator');
        showNote('Operator access expired. Open the private operator link again.');
        response = await fetch('/status.json');
      }
      if (!response.ok) throw new Error('Status unavailable');
      status = await response.json();
    } catch {
      status = undefined;
    }
    render();
    if (initialPanel && (ready(status) || status?.operator === false)) {
      const name = initialPanel;
      initialPanel = undefined;
      if (name === 'logs') el('logs').scrollIntoView();
      else if (name === 'settings' || !el('start').disabled) openPanel(name);
    }
  })();
  try {
    await loading;
  } finally {
    loading = undefined;
  }
}

function describeMode() {
  const mode = controlForm.elements.mode.value;
  text('mode-help', mode === 'Manual'
    ? 'Review proposals and send a decision in Logs.'
    : mode === 'Autonomous' ? 'Eligible diagnosis requests proceed under the active allowance and controller policy.' : '');
}

function openPanel(name) {
  const start = name === 'start';
  const allowance = status?.usage?.allowance;
  const active = periodActive(allowance);
  const editable = Boolean(ready(status) && !writing);
  controlForm.reset();
  panel = {
    start,
    expected: allowance?.id ?? null,
    modeVersion: status?.orchestration?.modeVersion,
    originalTokens: active ? String(allowance.tokens) : '',
  };
  text('control-title', start ? 'Start RSI' : 'Settings');
  text('control-usage', active ? format(allowance.used) + ' of ' + format(allowance.tokens) + ' Codex tokens used through ' +
    stamp(allowance.expires) + '.' : status?.usage ? 'No active Codex token allowance.' : 'Waiting for published usage.');
  el('tokens').value = panel.originalTokens;
  el('tokens').min = start ? '1' : '0';
  el('tokens').required = start;
  el('period-label').hidden = el('days').hidden = active;
  controlForm.elements.mode.value = status?.orchestration?.mode ?? '';
  describeMode();
  el('allowance-fields').disabled = el('mode-fields').disabled = !editable;
  el('start-help').hidden = !start;
  el('submit').hidden = !editable;
  el('submit').disabled = !editable;
  text('submit', start ? 'Start' : 'Save settings');
  text('control-note', editable ? '' : status?.operator ? 'Waiting for fresh controller and orchestrator status.' : 'Operator access is required to edit settings.');
  if (!control.open) control.showModal();
}

async function post(action) {
  writing = true;
  render();
  try {
    const response = await fetch('/operator/orchestration', {
      method: 'POST',
      headers: { ...operatorHeader(), 'Content-Type': 'application/json' },
      body: JSON.stringify(action),
    });
    const outcome = await response.json();
    if (!response.ok) throw new Error(outcome.error || 'Request failed.');
  } finally {
    writing = false;
    await poll();
  }
}

el('output-toggle').addEventListener('click', () => {
  const output = el('output-body');
  output.hidden = !output.hidden;
  el('output-toggle').setAttribute('aria-expanded', String(!output.hidden));
  text('output-toggle', output.hidden ? 'Open' : 'Close');
});
window.addEventListener('hashchange', async () => {
  if (!readOperatorLink()) return;
  await poll();
  if (initialPanel) await poll();
});
el('start').addEventListener('click', () => openPanel('start'));
el('settings').addEventListener('click', () => openPanel('settings'));
el('close').addEventListener('click', () => control.close());
el('choose-run').addEventListener('change', event => {
  selectedRun = event.target.value;
  renderRun();
});
el('map-search').addEventListener('input', () => {
  mapLimit = 20;
  renderMapFiles();
});
el('map-more').addEventListener('click', () => {
  mapLimit += 40;
  renderMapFiles();
});
controlForm.addEventListener('change', describeMode);
controlForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (writing) return;
  if (!ready(status)) {
    text('control-note', 'Waiting for fresh controller and orchestrator status.');
    return;
  }
  const input = {
    action: panel.start ? 'start' : 'mode',
    expected: panel.expected,
    modeVersion: panel.modeVersion,
    mode: controlForm.elements.mode.value,
  };
  if (panel.start || el('tokens').value !== panel.originalTokens) {
    if (!el('tokens').value || !Number.isSafeInteger(el('tokens').valueAsNumber)) {
      text('control-note', 'Enter a whole number of tokens.');
      return;
    }
    input.tokens = el('tokens').valueAsNumber;
    input.days = Number(el('days').value);
  }
  el('submit').disabled = true;
  try {
    await post(input);
    control.close();
    showNote(panel.start ? 'Start authorized.' : 'Settings saved.');
    el('logs').scrollIntoView();
  } catch (error) {
    text('control-note', error.message + ' Reopen the panel after refreshing.');
  }
});
replyForm.addEventListener('submit', async event => {
  event.preventDefault();
  const pending = status?.orchestration?.pending;
  if (!pending?.approval || proposalId !== pending.approval || writing || !ready(status)) return;
  const decision = el('reply-choice').value.trim().toLowerCase();
  if (!['approve', 'reject'].includes(decision)) {
    showNote('Type approve or reject for the displayed proposal.');
    return;
  }
  try {
    await post({
      action: 'reply', expected: status.usage.allowance?.id ?? null, key: pending.key,
      kind: pending.kind, approval: pending.approval, text: decision,
    });
    replied = pending.approval;
    render();
    showNote('Reply recorded.');
  } catch (error) {
    showNote(error.message);
  }
});

makeStages();
void poll();
setInterval(() => void poll(), 5_000);
