const el = id => document.getElementById(id);
const text = (id, value) => { el(id).textContent = value; };
const format = value => Number.isFinite(value) ? value.toLocaleString() : '—';
const recent = (at, limit) => at && Math.abs(Date.now() - Date.parse(at)) < limit;
const stamp = at => at ? new Date(at).toLocaleString() : 'Unavailable';
const stages = [
  ['Observe', 'Observers'], ['Diagnose', 'Local LLM'], ['Experiment', 'Lab'],
  ['Change', 'Session on CC'], ['Critic', 'Can veto'], ['Qualify', 'Referee'],
  ['Promote', 'Live sign-off'], ['Record', 'Ledger'], ['Orchestrator', 'Routes every step'],
];
const eventTime = new Intl.DateTimeFormat('en-GB', {
  day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit',
  second: '2-digit', hourCycle: 'h23', timeZone: 'UTC',
});
function utc(at) {
  return Number.isFinite(Date.parse(at)) ? eventTime.format(new Date(at)) + ' UTC' : 'Time unavailable';
}
function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content != null) node.textContent = content;
  if (className) node.className = className;
  return node;
}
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
let stageFilter = 'Observe';
let selectedEvent;
let eventRows = [];
let logSignature;
let detailSignature;
const runEvidence = new Map();
let evidenceAuthority;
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

function stageState(name) {
  if (!status) return 'Unknown';
  const roles = {Observe:'Factory observer', Diagnose:'Diagnosis', Change:'Iteration',
    Experiment:'Reproduction', Qualify:'Assessment', Orchestrator:'Orchestrator'};
  if ((name === 'Observe' && status.sources?.polling > 0) ||
      status.usage?.workers?.some(worker => worker.role === roles[name] && worker.count > 0)) return 'Live';
  if (name === 'Diagnose' && status.orchestration?.state === 'Watching for diagnosis requests') return 'Waiting';
  return Array.isArray(status.usage?.workers) ? 'Idle' : 'Unknown';
}

function renderAgent() {
  for (const button of el('stages').querySelectorAll('button')) {
    const name = button.dataset.stage;
    const state = stageState(name);
    button.setAttribute('aria-pressed', String(name === stage));
    button.dataset.live = String(state === 'Live');
    button.querySelector('.node-state').textContent = state;
    if (name === 'Observe') button.querySelector('.node-role').textContent =
      status?.sources ? format(status.sources.observers) + ' observers' : 'Observers';
  }
  const index = stages.findIndex(([name]) => name === stage);
  const state = stageState(stage);
  const title = el('agent-title');
  title.textContent = 'Agent / ' + (stage === 'Orchestrator' ? 'RSI' : String(index + 1).padStart(2, '0')) + ' / ' + stage + ' / ' + state;
  title.dataset.live = String(state === 'Live');
  const workers = (status?.operatorSources?.observers ?? []).map(worker => worker.service).filter(Boolean);
  const facts = [['State', state]];
  el('observe-decision').hidden = stage !== 'Observe';
  const observation = status?.observe;
  text('decision-summary', [observation?.decision || 'Decision unavailable', observation?.detail].filter(Boolean).join(' · '));
  const controllerWait = observation?.requested > 0 && status?.orchestration?.state?.startsWith('Waiting')
    ? ' Controller: ' + status.orchestration.state : '';
  text('diagnosis-disposition', (observation?.diagnosis || 'Diagnosis intake unavailable.') + controllerWait);
  text('intake-counts', 'Eligible candidates in snapshot: ' + format(observation?.eligible) +
    ' · Observer requests: ' + format(observation?.requested) + (status?.labDiagnosis
      ? ' · Lab Manager requests: ' + format(status.labDiagnosis.requested) + ' · Lab diagnoses completed: ' + format(status.labDiagnosis.completed) : ''));
  text('decision-times', [
    ['Decision',observation?.decided], ['Last check',observation?.checked], ['Intake',observation?.intakeAt],
  ].filter(([,at]) => at).map(([label,at]) => label + ' ' + utc(at)).join(' · ') +
    (observation?.intakeAt && !recent(observation.intakeAt,180_000) ? ' · Intake snapshot is stale' : ''));
  if (stage === 'Observe') {
    if (workers.length) facts.push(['Workers', workers.join(', ')]);
    if (status?.sources) facts.push(['Polling', format(status.sources.polling) + ' of ' + format(status.sources.observers)],
      ['Receipts', format(status.sources.monitoredRuns) + ' observed runs']);
  } else {
    facts.push(['Role', stages[index][1]]);
    if (stage === 'Orchestrator' && status?.orchestration?.mode) facts.push(['Mode', status.orchestration.mode]);
  }
  if (status?.at) facts.push(['Snapshot', utc(status.at)]);
  el('stage-facts').replaceChildren(...facts.map(([label,value]) => {
    const row = element('div'); row.append(element('dt',label),element('dd',value)); return row;
  }));
}

function studiosForObserver(worker, studios = []) {
  return studios.filter(studio => {
    if (studio.root && worker.root && studio.root !== worker.root) return false;
    if (studio.listener && worker.listener && studio.listener !== worker.listener) return false;
    return Boolean((studio.root && studio.root === worker.root) ||
      (studio.listener && studio.listener === worker.listener));
  });
}

function deviceFacts(studio, observer) {
  const fields = [
    ['Studio listener',studio.listener || 'Unknown'],
    ['Studio host',studio.hostDevice || 'Unknown'],
    ['Lab mailbox',studio.labState || 'Unknown'],
  ];
  const devices = Array.isArray(studio.labDevices) ? studio.labDevices : [];
  for (const [index,device] of devices.entries()) {
    const name = devices.length > 1 ? 'Mailbox device ' + (index + 1) : 'Mailbox device';
    const identity = [device.hostname, device.model && 'Model: ' + device.model, device.id && 'ID: ' + device.id]
      .filter(Boolean).join(' · ');
    fields.push([name,identity || 'Identity unknown']);
  }
  if (!devices.length) fields.push(['Mailbox device','No verified device identity']);
  if (observer) fields.push(['Observer',observer]);
  if (studio.root) fields.push(['Run store',studio.root]);
  const list = element('dl',null,'device-facts');
  for (const [label,value] of fields) {
    const row = element('div');
    row.append(element('dt',label),element('dd',value));
    list.append(row);
  }
  return list;
}

let inspectedWorker;
const connectionDialog = el('studio-connection');
function updateConnectionDialog() {
  const records = el('connection-records');
  const sources = status?.operator ? status.operatorSources : null;
  const worker = inspectedWorker && sources?.observers?.find(row => row.service === inspectedWorker.service &&
    row.root === inspectedWorker.root && row.listener === inspectedWorker.listener);
  if (!worker) {
    inspectedWorker = undefined;
    if (connectionDialog.open) connectionDialog.close();
    records.replaceChildren();
    delete records.dataset.signature;
    return;
  }
  const matches = studiosForObserver(worker,sources.studios);
  const signature = JSON.stringify([worker.service,worker.root,matches.map(s =>
    [s.listener,s.hostDevice,s.labState,s.labDevices,s.root])]);
  if (signature === records.dataset.signature) return;
  records.dataset.signature = signature;
  records.replaceChildren();
  if (!matches.length) {
    records.append(element('p','No verified Studio binding for ' + worker.service + '.'));
    return;
  }
  for (const studio of matches) records.append(deviceFacts(studio,worker.service));
}

function openWorker(worker) {
  inspectedWorker = {service:worker.service,root:worker.root,listener:worker.listener};
  updateConnectionDialog();
  if (inspectedWorker && !connectionDialog.open) connectionDialog.showModal();
}
el('close-connection').addEventListener('click',() => connectionDialog.close());
connectionDialog.addEventListener('close',() => {
  if (!connectionDialog.open) { inspectedWorker = undefined; updateConnectionDialog(); }
});

function renderWorkerBranch() {
  const branch = el('diagram-workers');
  const sources = status?.operator ? status.operatorSources : undefined;
  const workers = (sources?.observers ?? []).filter(worker => typeof worker?.service === 'string' && worker.service.trim());
  const mapped = workers.map(worker => ({worker,studios:studiosForObserver(worker,sources.studios)}));
  // Choose up to three Studio workers for the diagram. The source list covers
  // every listener, including sources that currently have no observer mapping.
  const sorted = mapped.filter(item => item.studios.length).sort((a,b) =>
    Number(b.worker.service.includes('studio-observer')) - Number(a.worker.service.includes('studio-observer')) ||
    a.worker.service.localeCompare(b.worker.service));
  const shown = (sorted.length ? sorted : mapped).slice(0,3);
  const signature = JSON.stringify([status?.operator,shown.map(({worker,studios}) =>
    [worker.service,worker.root,worker.listener,worker.running,studios.map(s => s.listener)]),
    status?.sources?.polling]);
  if (signature === branch.dataset.signature) return;
  branch.dataset.signature = signature;
  const circles = shown.map(({worker,studios},index) => {
    // A port label always comes from a mapped listener. Service names are display
    // labels, and never establish the host or Lab identity.
    const port = studios.length === 1 ? studios[0].listener?.match(/:(\d+)(?:\/)?$/)?.[1] : null;
    const label = worker.service.includes('studio-observer') ? 'studio' : port ?? 'obs ' + (index + 1);
    const circle = element('button', label, 'worker-circle');
    circle.type = 'button';
    circle.setAttribute('aria-haspopup','dialog');
    circle.setAttribute('aria-label','Inspect Studio connection for ' + worker.service);
    circle.title = [worker.service,...studios.map(s => s.listener).filter(Boolean)].join(' · ');
    circle.dataset.live = String(worker.running);
    circle.addEventListener('click',() => openWorker(worker));
    return circle;
  });
  if (!circles.length) {
    const circle = element('a', status?.sources ? String(status.sources.polling) : '—', 'worker-circle');
    circle.href = '#sources'; circle.title = 'View observer coverage'; circle.dataset.live = String(status?.sources?.polling > 0); circles.push(circle);
  }
  branch.replaceChildren(...circles, element('span', 'Observer workers, polling', 'worker-caption'));
}

function makeStages() {
  for (const [index,[name,role]] of stages.entries()) {
    const button = element('button');
    button.type = 'button'; button.dataset.stage = name;
    const top = element('span', null, 'node-top'), bottom = element('span', null, 'node-bottom');
    top.append(element('span', name === 'Orchestrator' ? 'RSI' : String(index+1).padStart(2,'0')), element('span', '', 'node-state'));
    bottom.append(element('strong', name), element('span', role, 'node-role'));
    button.append(top,bottom);
    button.addEventListener('click', () => {
      stage = stageFilter = name;
      renderAgent(); renderLogs(status?.orchestration); renderOutput();
    });
    const item = element('li', null, 'node node-' + name.toLowerCase());
    item.append(button); el('stages').append(item);
  }
  renderAgent();
}

function renderOutput() {
  text('output-title', 'Output / ' + stage);
  el('output-title').dataset.live = String(stageState(stage) === 'Live');
  let value;
  const { sources, map, orchestration, usage } = status ?? {};
  if (stage === 'Observe' && sources) value = { observers: sources, factoryMap: map };
  if ((stage === 'Diagnose' || stage === 'Orchestrator') && orchestration) {
    value = { state: orchestration.state, mode: orchestration.mode, pending: orchestration.pending?.kind ?? null };
  }
  if (stage === 'Change' && orchestration?.pending?.kind === 'fix') value = { state: 'A fix recommendation awaits review in Logs.' };
  if (stage === 'Record' && usage) value = { tokensUsed: usage.tokens, modelCalls: usage.modelCalls, agents: usage.workers };
  el('output-content').hidden = !value;
  el('output-empty').hidden = Boolean(value);
  text('output-empty', status ? 'No published evidence for this stage.' : 'Waiting for published status.');
  text('output-content', value ? JSON.stringify(value, null, 2) : '');
  const selected = eventRows.find(row => row.id === selectedEvent);
  const lead = selected?.stage?.toLowerCase() === stage.toLowerCase() ? selected :
    eventRows.find(row => row.stage?.toLowerCase() === stage.toLowerCase() && row.comments?.length);
  const heading = lead ? (lead.level === 'SEEN' ? 'Observed Factory run' : 'Recorded ' + stage.toLowerCase() + ' output') :
    value ? 'Published ' + stage.toLowerCase() + ' status' : 'No output yet';
  text('output-headline', heading);
  text('output-summary', lead?.message ?? (value ? 'Open output to inspect the published record.' : 'No output was published for this stage.'));
  el('output-toggle').disabled = !value;
}

// Drop operator-only content as soon as either the account link or the published
// access level changes. In-flight callbacks may only update their original cache entry.
function syncEvidenceAccess() {
  const authority = status?.operator ? sessionStorage.getItem('rsiOperator') : null;
  if (evidenceAuthority !== authority || !status?.operator) {
    runEvidence.clear();
    evidenceAuthority = authority;
  }
}

function readRunEvidence(entry) {
  if (!status?.operator || entry?.level !== 'SEEN' || !/^[a-f0-9]{24}$/.test(entry.runId ?? '')) return;
  if (runEvidence.has(entry.runId)) return runEvidence.get(entry.runId);
  const pending = {loading:true};
  runEvidence.set(entry.runId, pending);
  (async () => {
    try {
      const response = await fetch('/operator/run-evidence/' + encodeURIComponent(entry.runId), {headers:operatorHeader()});
      if (runEvidence.get(entry.runId) !== pending) return;
      if (response.status === 403) {
        sessionStorage.removeItem('rsiOperator');
        status = undefined;
        render();
        void poll();
        return;
      }
      if (!response.ok) throw Error('unavailable');
      const detail = await response.json();
      if (runEvidence.get(entry.runId) !== pending) return;
      Object.assign(pending, {loading:false, detail});
    } catch {
      if (runEvidence.get(entry.runId) !== pending) return;
      Object.assign(pending, {loading:false, unavailable:true});
    }
    const active = eventRows.find(event => event.id === selectedEvent);
    if (active?.runId === entry.runId) showEvent(active);
  })();
  return pending;
}

let admissionSignature;
function renderAdmissions() {
  const choices=el('admission-choice'), panel=el('admission-results');
  const items=status?.plannerAdmissions ?? [];
  const current=items.find(item=>item.receipt===choices.value) ?? items[0];
  const signature=JSON.stringify([items,current?.receipt,status?.operator,sessionStorage.getItem('rsiOperator')]);
  if (signature===admissionSignature) return;
  admissionSignature=signature;
  choices.replaceChildren();
  for (const item of items) {
    const option=element('option',[item.workload,item.version.slice(0,12)].filter(Boolean).join(' / '));
    option.value=item.receipt;
    choices.append(option);
  }
  panel.replaceChildren();
  if (!current) {
    panel.append(element('p',status ? 'No planner admissions recorded.' : 'Waiting for admission evidence.'));
    return;
  }
  choices.value=current.receipt;
  if (current.summary) {
    const summary=current.summary;
    panel.append(element('h3','Admission summary'));
    const live=current.future.length ? current.future.length+' later scheduler '+(current.future.length===1 ? 'run has' : 'runs have')+
      ' verified results below.' : 'Live evidence is pending. No later scheduler run has verified results yet.';
    for (const [label,body] of [
      ['What the scheduler had to fix',summary.scheduler],
      ['What RSI tried',summary.tried],
      ['How RSI revised it',summary.retry],
      ['What the tests showed',summary.tests+' '+live],
      ['What changed',summary.change],
    ]) {
      if (!body) continue;
      const paragraph=element('p');
      paragraph.append(element('strong',label+'. '),document.createTextNode(body));
      panel.append(paragraph);
    }
  }
  panel.append(element('h3','Planner code change'));
  if (current.patch) {
    panel.append(element('p','jiuwenswarm/factory/plan_compile.py · '+current.patch.added+' lines added, '+current.patch.removed+' removed.'));
    if (current.patch.hunks?.length) panel.append(element('p','Changed sections start at line '+current.patch.hunks.join(', ')+'.'));
    const transfer=current.tests.find(test=>test.role==='transfer');
    if (transfer?.deltas.length) panel.append(element('p','Effect on the independent workload: '+transfer.deltas.join(' ')));
    if (status.operator) {
      const button=element('button','View compiler diff');
      button.type='button';
      const pre=element('pre');
      pre.hidden=true;
      button.onclick=async()=>{
        if (!pre.hidden) {pre.hidden=true; button.textContent='View compiler diff'; return;}
        pre.hidden=false; button.textContent='Hide compiler diff';
        try {
          const res=await fetch('/operator/planner-diff/'+current.receipt,{headers:operatorHeader()});
          if (!res.ok) throw Error();
          const result=await res.json();
          if (result.version!==current.version || typeof result.diff!=='string') throw Error();
          pre.textContent=result.diff;
        } catch {pre.textContent='Compiler diff unavailable.';}
      };
      panel.append(button,pre);
    } else panel.append(element('p','The operator view includes the source diff.'));
  } else panel.append(element('p','This receipt has no recorded source diff.'));
  panel.append(element('h3','Admission tests'));
  if (!current.tests.length) panel.append(element('p','No case results in this receipt.'));
  const titles={trigger:'Motivating workload',transfer:'Independent workload',control:'Control workload'};
  const check=passed=>passed===true ? 'passed' : passed===false ? 'failed' : 'unrecorded';
  for (const test of current.tests) {
    panel.append(element('h4',titles[test.role]+(test.workload ? ' · '+test.workload : '')),element('p',test.graph+' · Parent checks '+check(test.parentPassed)+
      ' · Candidate checks '+check(test.candidatePassed)));
    if (test.deltas.length) {
      const list=element('ul');
      for (const change of test.deltas) list.append(element('li',change));
      panel.append(list);
    }
  }
  panel.append(element('h3','Future run tests'));
  if (!current.future.length) panel.append(element('p','No completed live scheduler run with verified results for this planner yet.'));
  for (const run of current.future) {
    panel.append(element('p',run.run+' · '+utc(new Date(run.finished*1000).toISOString())+' · Factory outcome: '+run.outcome+' · Applied replan requests: '+run.revisions));
  }
}
el('admission-choice').addEventListener('change',renderAdmissions);

function showEvent(entry) {
  selectedEvent = entry?.id;
  const inspected = stages.find(([name]) => name.toLowerCase() === entry?.stage?.toLowerCase())?.[0];
  if (inspected && stage !== inspected) {
    stage = inspected;
    renderAgent();
  }
  renderOutput();
  for (const row of el('log-list').querySelectorAll('button')) {
    row.setAttribute('aria-pressed', String(row.dataset.eventId === selectedEvent));
  }
  const lookup = readRunEvidence(entry);
  const signature = JSON.stringify([status?.operator, entry, lookup]);
  if (detailSignature === signature) return;
  detailSignature = signature;
  const evidence = el('event-evidence');
  evidence.replaceChildren();
  el('evidence').hidden = !entry;
  text('event-level', entry?.level ?? '');
  if (!entry) {
    evidence.textContent = 'Select a log entry to inspect its evidence.';
    return;
  }
  evidence.append(element('p', entry.agent + ' / ' + utc(entry.at), 'event-source'),
    element('h3', entry.message, 'event-title'));
  const admission=(status?.plannerAdmissions ?? []).find(item=>entry.message.startsWith('New planner admitted') && entry.message.includes(item.version.slice(0,12)));
  if (admission) {
    const link=element('a','View planner changes and tests');
    link.href='#planner-improvements';
    link.onclick=()=>{el('admission-choice').value=admission.receipt; renderAdmissions();};
    evidence.append(link);
  }
  if (!status?.operator) {
    evidence.append(element('p', 'The private operator view includes recorded comments and references.', 'event-empty'));
    return;
  }
  evidence.append(element('h4', 'Agent comments'));
  const comments = [...(entry.comments ?? []), ...(lookup?.detail?.comments ?? [])];
  if (comments.length) {
    for (const comment of comments) {
      const note = element('div', null, 'agent-comment');
      note.append(element('strong', comment.agent));
      if (comment.at) {
        const when = element('time', utc(comment.at));
        when.dateTime = comment.at;
        note.append(when);
      }
      note.append(element('p', comment.text));
      evidence.append(note);
    }
  } else if (!lookup?.loading && !lookup?.unavailable) {
    evidence.append(element('p', 'No agent comment recorded for this event.', 'event-empty'));
  }
  if (lookup?.loading) evidence.append(element('p', 'Reading recorded run evidence…', 'event-empty'));
  if (lookup?.unavailable) {
    evidence.append(element('p', 'Run evidence is unavailable.', 'event-empty'));
    const retry = element('button', 'Retry evidence');
    retry.type = 'button';
    retry.addEventListener('click', () => { runEvidence.delete(entry.runId); showEvent(entry); });
    evidence.append(retry);
  }
  for (const [label, key] of [['Event details', 'details'], ['Evidence references', 'refs']]) {
    const pairs = [...(entry[key] ?? []), ...(lookup?.detail?.[key] ?? [])];
    if (!pairs?.length) continue;
    const list = element('dl', null, 'event-pairs');
    for (const pair of pairs) {
      const row = element('div');
      row.append(element('dt', pair.label), element('dd', pair.value));
      list.append(row);
    }
    evidence.append(element('h4', label), list);
  }
}

function renderLogs(orchestration) {
  const list = el('log-list');
  const events = status?.operator && Array.isArray(status.operatorEvents) ? status.operatorEvents
    : (orchestration?.logs ?? []).map(entry => ({
      id: JSON.stringify([entry.at, entry.message]), level: 'LOG', agent: 'Orchestrator', stage: 'Orchestrator', ...entry,
    }));
  const presentRuns = new Set(events.map(entry => entry.runId));
  for (const id of runEvidence.keys()) {
    if (!presentRuns.has(id)) runEvidence.delete(id);
  }
  const visible = events.filter(entry => !stageFilter || entry.stage?.toLowerCase() === stageFilter.toLowerCase())
    .sort((a, b) => (Date.parse(b.at) || 0) - (Date.parse(a.at) || 0));
  const signature = JSON.stringify([status?.operator, stageFilter, visible]);
  if (logSignature === signature) return;
  logSignature = signature;
  eventRows = visible;

  el('filter-reset').hidden = !stageFilter;
  const focusedId = document.activeElement?.dataset.eventId;
  const scroll = list.scrollTop;
  list.replaceChildren();
  for (const entry of visible) {
    const row = element('button', null, 'event-row');
    row.type = 'button';
    row.dataset.eventId = entry.id;
    row.setAttribute('aria-controls', 'event-evidence');
    const when = element('time', utc(entry.at));
    if (entry.at) when.dateTime = entry.at;
    row.title = entry.agent;
    row.append(when, element('span', entry.level, 'event-badge'), element('span', entry.agent, 'event-agent'),
      element('span', entry.message, 'event-message'));
    list.append(row);
    if (focusedId === entry.id) row.focus({preventScroll:true});
  }
  list.scrollTop = scroll;
  if (!visible.length) list.append(element('p', status ? 'No published events for this view.' : 'Waiting for published events.'));
  showEvent(visible.find(entry => entry.id === selectedEvent));
}

el('log-list').addEventListener('click', event => {
  const row = event.target.closest('button[data-event-id]');
  if (!row) return;
  showEvent(eventRows.find(entry => entry.id === row.dataset.eventId));
  // Opening the evidence column wraps older rows and changes their position.
  // Keep the selected row visible within the activity panel without moving the page.
  const panel = el('logs');
  const bounds = panel.getBoundingClientRect();
  const selected = row.getBoundingClientRect();
  if (selected.bottom > bounds.bottom) panel.scrollTop += selected.bottom - bounds.bottom + 8;
  else if (selected.top < bounds.top) panel.scrollTop -= bounds.top - selected.top + 8;
});
el('filter-reset').addEventListener('click', () => {
  stageFilter = undefined;
  renderAgent();
  renderLogs(status?.orchestration);
});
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
  el('runs-panel').hidden = el('map-private').hidden = !sources;
  el('map-access').hidden = Boolean(sources);
  text('map-description', summary ? [
    format(summary.files) + ' files', format(summary.findings) + ' retained findings',
    format(summary.gaps) + ' recorded gaps', Number.isFinite(summary.inspectedBytes) && format(summary.inspectedBytes) + ' bytes inspected',
    Number.isFinite(summary.operations) && format(summary.verified) + ' of ' + format(summary.operations) + ' operations verified in this map',
    stamp(summary.created), sources?.map?.partial && 'partial inspection',
  ].filter(Boolean).join(' · ') : 'Waiting for a verified Factory map.');
  if (!sources) {
    // Clear the previous session's private content if its authority expires.
    if (sourceSignature) {
      text('studio-details', '');
      text('run-details', '');
      text('run-linkage', '');
      text('failed-list', '');
      text('map-ref', '');
      for (const field of ['map-scope','map-gaps','map-readiness']) text(field, '');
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
      const row = element('section',null,'studio-device');
      row.append(element('h3',studio.listener || 'Studio listener'));
      const coverage = (studio.active ? 'Active' : 'Unavailable') + ' · ' +
        format(studio.matched) + ' / ' + studio.runs.length + ' observed';
      const observers = sources.observers.filter(worker => studiosForObserver(worker,[studio]).length)
        .map(worker => worker.service).filter(Boolean);
      row.append(element('p',coverage),deviceFacts(studio,observers.join(', ')));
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
    const scope = map?.scope;
    el('map-scope').replaceChildren(...(scope ? [
      ['Included paths',scope.included.join(', ')], ['Excluded directories',scope.excluded.join(', ')],
      ['File extensions',scope.extensions.join(', ')], ['Bytes inspected',format(scope.bytes)],
    ].map(([label,value]) => element('p', label + ': ' + (value || 'None listed'))) :
      [element('p','Inspection scope unavailable.')]));
    for (const [target,rows,fields] of [
      ['map-gaps',map?.gaps,['scope','reason']], ['map-readiness',map?.readiness,['operation','level','status','reason']],
    ]) {
      el(target).replaceChildren(...(rows?.length ? rows.map(row =>
        element('li',fields.map(field => row[field]).filter(Boolean).join(' · '))) :
        [element('li',Array.isArray(rows) ? 'None recorded.' : 'Unavailable in this map.')]));
    }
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
      ['Improvement case', item.caseId], ['Engine', item.engineId],
      ['Investigation', item.improvementStatus], ['Evidence requested', item.evidenceRequest?.request || item.evidenceRequest?.metric || item.evidenceRequest?.check],
      ['Proposed Factory change', item.improvementProposal?.change],
      ['Evaluation', item.improvementProposal?.evaluation], ['Next actor', item.improvementProposal?.nextActor],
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
  el('start').dataset.started = String(running);
  el('start').title = operator ? 'Set the token allowance and orchestration mode' : 'Operator access is required to start RSI';
  document.body.dataset.fresh = String(Boolean(recent(at,45_000)));
  text('snapshot', at ? (recent(at, 45_000) ? 'Live' : 'Stale') + ' / ' + utc(at) : 'Waiting for observer status');
  text('orchestrator-state', connected(status) ? orchestration.state : 'Orchestrator status unavailable');
  text('usage-tokens', format(usage?.tokens));
  text('model-calls', format(usage?.modelCalls));
  text('workers', usage?.workers ? format(usage.workers.reduce((sum, agent) => sum + agent.count, 0)) : '—');
  el('worker-roles').replaceChildren(...(usage?.workers ?? []).map(agent => {
    const item = document.createElement('li');
    item.textContent = agent.role + ' · ' + format(agent.count);
    return item;
  }));
  renderWorkerBranch();
  updateConnectionDialog();
  renderAgent();
  text('observers', sources ? sources.polling + ' / ' + sources.observers : '—');
  text('studios', sources ? sources.activeStudios + ' / ' + sources.studios : '—');
  text('runs', format(sources?.monitoredRuns));
  text('failed-runs', format(sources?.failedRuns));
  text('map', format(map?.files));
  renderResources(resources);
  syncEvidenceAccess();
  renderLogs(orchestration);
  renderAdmissions();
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
  text('output-toggle', output.hidden ? 'Open output' : 'Close output');
});
window.addEventListener('hashchange', async () => {
  if (!readOperatorLink()) return;
  await poll();
  if (initialPanel) await poll();
});
el('recorded-review').addEventListener('click', event => {
  event.preventDefault();
  if (!selectedEvent && eventRows.length) showEvent(eventRows[0]);
  (selectedEvent ? el('evidence') : el('agent')).scrollIntoView();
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
