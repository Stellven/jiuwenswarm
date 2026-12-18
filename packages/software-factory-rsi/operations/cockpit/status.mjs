import {plannerFailure} from '../planner-failure.mjs';

const roleNames = new Map([
  ['iterate', 'Iteration'],
  ['reproduce', 'Reproduction'],
  ['assess', 'Assessment'],
  ['run', 'Research run'],
  ['init', 'Initialization'],
  ['refresh', 'Refresh'],
  ['diagnose', 'Diagnosis'],
  ['observer', 'Observer'],
  ['observe', 'Factory observer'],
  ['orchestrator', 'Orchestrator'],
  ['diagnosis intake', 'Diagnosis intake'],
  ['local observer', 'Local LLM observer'],
  ['Codex', 'Codex'],
]);
const states = new Set([
  'Ready to start', 'Waiting for token allowance', 'Running warmup',
  'Watching for diagnosis requests', 'Reviewing diagnosis requests', 'Review the proposed fix in Logs',
  'Waiting for operator approval.', 'Waiting for an active allowance or request.',
  'Request superseded by newer evidence or policy.',
  'Waiting for verified finished-run access and A1 diagnosis authority.',
  'Diagnosis recorded.', 'Engine evidence requested.', 'Diagnosis needs receipt reconciliation.',
  'Model outcome requires reconciliation.', 'Diagnosis response needs review. Usage recorded.',
  'Diagnosis context exceeds the authorized size.', 'Waiting for verified warmup and token allowance',
]);
const logMessages = new Map([
  ['lab_request', 'Lab Manager requested a read-only diagnosis.'],
  ['engine_improvement', 'RSI proposed a Factory engine improvement.'],
  ['start', 'Operator authorized RSI start.'],
  ['mode', 'Operator changed the orchestration mode.'],
  ['warm', 'Warmup verified the observed run stores.'],
  ['proposal', 'A diagnosis proposal was recorded.'],
  ['reply', 'Operator replied to a diagnosis proposal.'],
  ['dispatch', 'Read-only diagnosis started.'],
  ['result', 'Diagnosis result recorded.'],
  ['fix', 'A fix recommendation was recorded.'],
  ['fix_decision', 'Fix recommendation decision recorded.'],
  ['cc_lookup', 'RSI recorded a capsule lookup update.'],
]);
const knownMetrics = new Map([
  ['ttft', 'Time to first token'],
  ['time_to_first_token', 'Time to first token'],
  ['scheduler_ttft', 'Scheduler time to first token'],
  ['throughput', 'Throughput'],
  ['decode_rate', 'Decode rate'],
  ['decode', 'Client streamed decode rate'],
  ['decode_tokens_per_second', 'Decode rate'],
  ['latency', 'Latency'],
  ['duration', 'Duration'],
]);
const knownUnits = new Set(['ms', 's', 'seconds', 'tokens/s', 'tokens_per_second', '%']);
const acceptedRoles = new Set(['A0', 'A1', 'A2', 'A3', 'A4']);
const handoffStates = ['waiting_report', 'rejected', 'needs_evidence', 'assessed', 'resumed', 'observed'];
const iso = value => typeof value === 'string' && Number.isFinite(Date.parse(value)) ? new Date(value).toISOString() : null;
const number = value => Number.isFinite(value) ? value : null;
const count = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
const list = value => Array.isArray(value) ? value : [];
const id = value => typeof value === 'string' && /^[\w.:/-]{1,512}$/.test(value) ? value : null;
const sha = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value) ? value : null;
const bounded = (value, max = 400) => typeof value === 'string' ? value.slice(0, max) : null;
const references = value => list(value).flatMap(ref => {
  const refId = id(ref?.id) ?? id(ref);
  const refSha = sha(ref?.sha256);
  return refId || refSha ? [{ id: refId, sha256: refSha }] : [];
});
const redact = [
  /(?:https?|ssh|file):\/\/[^\s<>"']+/gi,
  /\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b/g,
  /(?:^|(?<=\s|[("'=]))(?:[A-Z]:[\\/]|[\\/]{2}|\/(?:home|users|root|tmp|var|mnt|srv|etc)\/)[^\s<>"']*/gi,
  /\b(?:bearer\s+|sk-(?:proj-)?|gh[pousr]_)[A-Z0-9_.-]+/gi,
  /\b(?:api[_ -]?key|password|secret|token)\s*[:=]\s*[^\s,;]+/gi,
];

export function safeMessage(message, values) {
  if (typeof message !== 'string') return null;
  let excerpt = message.slice(0, 1200);
  for (const value of values) {
    if (typeof value === 'string' && value.length > 2) excerpt = excerpt.replaceAll(value, '[redacted]');
  }
  for (const pattern of redact) excerpt = excerpt.replace(pattern, '[redacted]');
  return excerpt;
}

function plannerEvents(worker, operator, privateValues) {
  const label = v => typeof v === 'string' && /^[\w.-]{1,160}$/.test(v) ? v : null;
  return list(worker?.plannerActivity).flatMap(row=>{
    const rollback = row.type === 'planner_factory_activation' && row.action === 'rollback';
    const version = rollback && row.version === 'builtin' ? 'builtin' : sha(row.version);
    const candidate = version?.slice(0,12);
    const name = label(row.workload) || label(row.run);
    const subject = [name,candidate].filter(Boolean).join(' / ');
    let stage, level, summary, detail;
    if (row.type === 'planner_change_proposed') {
      stage='Change'; level='PROPOSAL'; summary='Planner edit proposed'; detail=row.hypothesis;
    } else if (row.type === 'planner_trial_finished') {
      stage='Critic'; level=row.status === 'error' ? 'ERROR' : 'REJECTED';
      summary=row.status === 'error' ? 'Planner trial failed' : 'Planner edit rejected'; detail=row.reason;
    } else if (row.type === 'planner_factory_activation') {
      stage='Promote'; level=row.action === 'rollback' ? 'ROLLBACK' : 'ADMITTED';
      summary=row.action === 'rollback' ? 'Previous planner restored' : 'New planner admitted'; detail=row.benefit;
    } else return [];
    const message = summary + (subject ? ' · '+subject : '') +
      (row.type === 'planner_change_proposed' && label(row.node) ? ' · '+row.node : '') +
      (row.type === 'planner_trial_finished' ? ' · '+plannerFailure(row) : '') +
      (row.trialStart ? ' (trial start time)' : '');
    const agent = 'RSI planner';
    const comment = operator && safeMessage(detail,privateValues);
    const receipt = rollback
      ? typeof row.receipt === 'string' && /^rollback-(?:[1-9]\d{0,18}|[a-f0-9]{64})$/.test(row.receipt)
      : sha(row.receipt);
    return [{id:'planner/'+row.seq, at:iso(row.at), stage, level, agent, message,
      ...(operator && {comments:comment ? [{agent,text:comment}] : [],
        details:[{label:'Factory run',value:label(row.run)}, {label:rollback ? 'Restored compiler' : 'Compiler SHA-256',value:version}].filter(pair=>pair.value),
        refs:receipt ? [{label:rollback ? 'Rollback receipt' : 'Admission receipt',value:row.receipt}] : []})}];
  });
}

function operatorEvents(view, worker, privateValues) {
  const events = [];
  const fields = entries => entries.filter(([,value]) => value !== undefined && value !== null && value !== '')
    .map(([label,value]) => ({label,value:String(value)}));
  for (const observer of list(view?.observers)) {
    for (const run of list(observer?.runs)) {
      if (!id(run?.id)) continue;
      const failure = list(view?.failed_runs).find(row => row.run === run.id);
      const reports = list(worker?.reportHandoff?.items).filter(row => row.run_id === run.id);
      const advice = view?.local_observer?.advice;
      const comments = [];
      if (advice?.run_id === run.id && advice.summary) comments.push({agent:'Local LLM observer',
        text:safeMessage(advice.summary,privateValues),at:iso(view.local_observer.at)});
      const refs = [];
      for (const report of reports) {
        if (report.reason) comments.push({agent:'RSI orchestrator',text:safeMessage(report.reason,privateValues)});
        refs.push(...fields([['Lab request',id(report.request_id)],['Observer receipt SHA-256',sha(report.receipt_sha256)],
          ['Report SHA-256',sha(report.report_sha256)],...references(report.comparison_refs).map(ref => ['Comparison SHA-256',ref.sha256])]));
      }
      events.push({id:'seen/'+observer.service+'/'+run.id,level:'SEEN',agent:'observer',stage:'Observe',runId:run.id,
        at:iso(run.discovered),message:run.id+' · '+(safeMessage(run.task,privateValues) ?? 'Factory run'),
        comments,details:fields([['Factory run',run.id],['Task',safeMessage(run.task,privateValues)],
          ['Observer',bounded(observer.service)],['Factory disposition',failure?.state],['Recorded summary',safeMessage(failure?.summary,privateValues)]]),refs});
    }
  }
  const local = view?.local_observer;
  if (local?.at && local.advice?.summary) {
    const advice = local.advice;
    events.push({id:'advice/'+local.at,at:iso(local.at),level:'ADVICE',agent:'Local LLM observer',stage:'Observe',
      message:safeMessage(advice.summary,privateValues),comments:[{agent:'Local LLM observer',text:safeMessage(advice.summary,privateValues)}],
      details:fields([['Signal',id(advice.signal)],['Next check',safeMessage(advice.next_check,privateValues)],['Factory run',id(advice.run_id)]]),
      refs:fields([['Source SHA-256',sha(advice.source_sha)],['Policy SHA-256',sha(local.policy?.pin)]])});
  }
  for (const row of list(worker?.logs)) {
    const summary = logMessages.get(row.type);
    if (!summary) continue;
    const agent = ['start','reply','mode'].includes(row.type) ? 'Operator' : 'RSI orchestrator';
    const message = safeMessage(row.message,privateValues);
    events.push({id:['log',row.type,row.at,row.key ?? ''].join('/'),at:iso(row.at),level:row.type.toUpperCase(),agent,
      stage:({dispatch:'Diagnose',result:'Diagnose',proposal:'Diagnose',fix:'Change',fix_decision:'Change',
        cc_lookup:'Capsule lookup'})[row.type] ?? 'Orchestrator',
      message:message || summary,comments:message ? [{agent,text:message}] : [],
      details:fields([['Event',row.type],['Mode',row.mode],['Decision',row.decision],['Estimated tokens',count(row.estimated_tokens)],
        ['Factory run',id(row.run_id)],['Lab request',id(row.request_id)],['Lab report SHA-256',sha(row.report_sha256)]]),
      refs:fields([['Request key',id(row.key)],['Record SHA-256',sha(row.ref?.sha256)],['Factory map SHA-256',sha(row.map?.sha256)]])});
  }
  return events.concat(plannerEvents(worker,true,privateValues)).sort((a,b) => (b.at ?? '').localeCompare(a.at ?? ''));
}

function orchestrationState(state) {
  if (states.has(state)) return state;
  if (typeof state === 'string' && state.startsWith('Waiting for evidence:')) return 'Waiting for qualifying evidence';
  if (typeof state === 'string' && state.startsWith('Waiting:')) return 'Waiting after an orchestration error';
  return 'Waiting for orchestration status';
}

const observerChoices = new Map([
  ['watch', 'Continue monitoring'], ['inspect_observer', 'Inspect observer health'],
  ['inspect_run', 'Inspect a Factory run'], ['request_diagnosis', 'Recommend diagnosis'],
]);

function diagnosisDisposition(intake, worker, advice) {
  if (worker?.pending?.trigger==='lab_requested') return 'The Lab Manager requested diagnosis. The orchestrator is waiting for Manual approval.';
  if (worker?.labDiagnosis?.completed>0 && !intake?.requested && worker.labDiagnosis.completed===worker.labDiagnosis.requested)
    return 'The orchestrator recorded a finding for each Lab Manager request. The observer has no separate request.';
  if (count(intake?.requested) === null || !Array.isArray(intake.candidates)) return 'Diagnosis intake unavailable.';
  if (!intake.requested) {
    if (advice?.signal === 'request_diagnosis') return 'The observer recommended diagnosis. Intake has recorded no request yet.';
    return intake.candidates.length ? 'Eligible candidates are available. Intake has recorded no request.'
      : 'No eligible candidates. Intake has recorded no diagnosis request.';
  }
  const key = intake.last?.key;
  if (!key) return 'Intake has recorded a request. Its execution status is unavailable.';
  const events = list(worker?.logs).filter(event => event.key === key);
  const action = events.filter(event => ['dispatch','result','invalid','reconcile','reply'].includes(event.type)).at(-1);
  if (action?.type === 'result') return 'Diagnosis completed. The orchestrator recorded a result.';
  if (action?.type === 'invalid') return 'Diagnosis ran. The response or token usage needs review.';
  if (action?.type === 'reconcile') return 'Diagnosis was attempted. Its usage receipt needs reconciliation.';
  if (action?.type === 'dispatch') {
    if (action.mode === 'Manual') return 'The operator approved the request and the orchestrator dispatched read-only diagnosis.';
    if (action.mode === 'Autonomous') return 'The request passed the controller gates and the orchestrator dispatched read-only diagnosis autonomously.';
    return 'The orchestrator dispatched the read-only diagnosis.';
  }
  if (action?.decision === 'reject') return 'The operator declined this diagnosis.';
  if (action?.decision === 'approve') return 'The operator approved this diagnosis. No dispatch is visible in recent activity.';
  if (worker?.pending?.key === key && worker.pending.kind === 'diagnosis') return 'Diagnosis is waiting for operator approval.';
  if (intake.last.state === 'handled') return 'Intake marked the request handled. Its execution details are unavailable.';
  return 'Intake recorded the request. No matching dispatch is visible in recent activity.';
}

function observeStatus(local, intake, worker, operator, privateValues) {
  const completed = ['unchanged','reviewed'].includes(local?.status);
  const advice = completed ? local.advice : null;
  const decision = observerChoices.get(advice?.signal) ?? new Map([
    ['reviewing','Review in progress'], ['deferred','Review deferred'], ['disabled','Observer disabled'],
  ]).get(local?.status) ?? 'Decision unavailable';
  return {
    decision, checked:iso(local?.checked), decided:advice ? iso(local?.at) : null,
    intakeAt:iso(intake?.published), eligible:Array.isArray(intake?.candidates) ? intake.candidates.length : null,
    requested:count(intake?.requested), diagnosis:diagnosisDisposition(intake, worker, advice),
    ...(operator && { detail:safeMessage(advice?.summary ?? local?.error, privateValues) }),
  };
}

function projectProposal(proposal, operator, privateValues) {
  if (!proposal || !sha(proposal.approval) || !id(proposal.key)) return null;
  const kind = proposal.kind === 'fix' ? 'fix' : 'diagnosis';
  const result = { kind };
  if (operator) {
    result.key = proposal.key;
    result.approval = proposal.approval;
    result.runId = id(proposal.runId);
    result.quantity = knownMetrics.get(proposal.quantity) ?? null;
    result.measured = number(proposal.measured);
    result.baseline = number(proposal.baseline);
    result.unit = knownUnits.has(proposal.unit) ? proposal.unit : '';
    result.message = safeMessage(proposal.message, privateValues);
    result.evidence = list(proposal.evidence).slice(0, 12).map(ref => sha(ref?.sha256)).filter(Boolean);
  }
  return result;
}

function projectReportHandoff(handoff, operator, privateValues) {
  if (!Array.isArray(handoff?.items)) return {};
  const items = handoff.items.filter(item => handoffStates.includes(item?.status));
  const itemCounts = Object.fromEntries(handoffStates.map(state => [state, 0]));
  for (const item of items) itemCounts[item.status] += 1;
  const counts = Object.fromEntries(handoffStates.map(state => [state, count(handoff.counts?.[state]) ?? itemCounts[state]]));
  return {
    reportHandoff: { total: count(handoff.total) ?? Object.values(counts).reduce((sum, value) => sum + value, 0), counts },
    ...(operator && { operatorReportHandoff: {
      error: safeMessage(handoff.error, privateValues),
      items: items.map(item => ({
        status: item.status,
        runId: id(item.run_id),
        requestId: id(item.request_id),
        taskId: id(item.task_id),
        packageId: id(item.package_id),
        receiptId: id(item.receipt_id),
        receiptSha256: sha(item.receipt_sha256),
        releaseDigest: sha(item.release_digest),
        reportSha256: sha(item.report_sha256),
        reason: safeMessage(item.reason, privateValues),
        sourceId: id(item.source_id),
        ...(sha(item.case_id) && {caseId:item.case_id,engineId:sha(item.engine_id),
          improvementStatus:id(item.improvement_status),improvementRef:sha(item.improvement_ref?.sha256),
          ...(item.evidence_request && {evidenceRequest:{testId:id(item.evidence_request.test_id),
            metric:id(item.evidence_request.metric),check:id(item.evidence_request.check),
            arm:id(item.evidence_request.arm),workload:id(item.evidence_request.workload),request:safeMessage(item.evidence_request.request,privateValues),nextActor:bounded(item.evidence_request.next_actor)}}),
          ...(item.improvement_proposal && {improvementProposal:{
            observation:{
              pointer:id(item.improvement_proposal.observation?.pointer),
              metric:id(item.improvement_proposal.observation?.metric),
              check:id(item.improvement_proposal.observation?.check),
              verdict:id(item.improvement_proposal.observation?.verdict),
              value:number(item.improvement_proposal.observation?.value),
              ...(Array.isArray(item.improvement_proposal.observation?.samples) && {
                samples:item.improvement_proposal.observation.samples.filter(Number.isFinite).slice(0,16)}),
              unit:bounded(item.improvement_proposal.observation?.unit),
              arm:id(item.improvement_proposal.observation?.arm),
              testId:id(item.improvement_proposal.observation?.test_id),
              workload:id(item.improvement_proposal.observation?.workload),
            },
            change:safeMessage(item.improvement_proposal.change,privateValues),
            evaluation:safeMessage(item.improvement_proposal.evaluation,privateValues),
            nextActor:bounded(item.improvement_proposal.next_actor),
            reportSha256:sha(item.improvement_proposal.report_sha256),
            receiptSha256:sha(item.improvement_proposal.receipt_sha256),
          }}),
        }),
        ...(iso(item.updated_at_iso) && {updatedAt:iso(item.updated_at_iso),updatedAtMs:count(item.updated_at)}),
        reproductionKey: id(item.reproduction_key),
        comparisonRefs: references(item.comparison_refs),
        assessmentRefs: references(item.assessment_refs),
        opportunityRefs: references(item.opportunity_refs),
      })),
    } }),
  };
}

function studioIdentity(studio, devices) {
  const identity = devices.find(row => row?.listener === studio?.listener && row?.root === studio?.root);
  return {
    hostDevice: bounded(identity?.hostDevice),
    labState: bounded(identity?.labState) ?? 'No verified Lab device',
    labDevices: list(identity?.labDevices).map(device => ({
      id: bounded(device?.id), hostname: bounded(device?.hostname), model: bounded(device?.model),
    })),
  };
}

function operatorSources(studios, observers, failedRuns, map, privateValues, devices) {
  return {
    studios: studios.map(studio => ({
      listener: bounded(studio?.listener), root: bounded(studio?.root),
      ...studioIdentity(studio, devices),
      active: studio?.active === true || (studio?.active === undefined && Array.isArray(studio?.runs)),
      runs: list(studio?.runs).map(id).filter(Boolean),
      matched: number(studio?.matched),
    })),
    observers: observers.map(observer => ({
      service: bounded(observer?.service), root: bounded(observer?.root),
      running: observer?.running === true, readOnly: observer?.read_only === true,
      runs: list(observer?.runs).flatMap(run => id(run?.id) ? [{
        id: run.id, task: bounded(run.task), discovered: iso(run.discovered),
      }] : []),
      receipt: observer?.last_report && sha(observer.last_report.sha256) && sha(observer.last_report.record_sha256) ? {
        id: id(observer.last_report.id), run: id(observer.last_report.run), request: id(observer.last_report.request),
        sha256: observer.last_report.sha256, recordSha256: observer.last_report.record_sha256,
      } : null,
    })),
    failedRuns: failedRuns.flatMap(row => {
      if (!id(row?.run) || !['failed', 'rejected', 'paused'].includes(row.state)) return [];
      return [{
        run: row.run, task: bounded(row.task), studio: bounded(row.studio), state: row.state,
        summary: safeMessage(row.summary, privateValues), record: id(row.record) ?? sha(row.record?.sha256),
        at: iso(row.at), observed: row.observed === true,
      }];
    }),
    map: Array.isArray(map?.files) ? {
      ref: sha(map.ref?.sha256), partial: map.partial === true,
      scope: map.scope ? {
        included:list(map.scope.included_paths).map(value => bounded(value)).filter(Boolean),
        excluded:list(map.scope.excluded_directories).map(value => bounded(value)).filter(Boolean),
        extensions:list(map.scope.text_extensions).map(value => bounded(value)).filter(Boolean),
        bytes:count(map.scope.bytes),
      } : null,
      gaps:Array.isArray(map.gaps) ? map.gaps.map(gap => ({
        scope:bounded(gap?.scope), reason:safeMessage(gap?.reason,privateValues),
      })) : null,
      readiness:Array.isArray(map.readiness) ? map.readiness.map(row => ({
        operation:bounded(row?.operation), level:bounded(row?.level), status:bounded(row?.status),
        reason:safeMessage(row?.reason,privateValues),
      })) : null,
      files: map.files.flatMap(file => {
        const path = bounded(file?.path, 1024);
        const hash = sha(file?.sha256);
        return path && hash ? [{ path, findings: number(file.findings), sha256: hash }] : [];
      }),
      questions: list(map.questions).flatMap(row => {
        const question = bounded(row?.question);
        return question ? [{ question, findings: number(row.findings) }] : [];
      }),
    } : null,
  };
}

export function projectStatus(view, worker, map, operator, deviceSnapshot, intake) {
  const controller = view?.controller;
  const allowance = controller?.allowance;
  const capacity = view?.resources;
  const observers = list(view?.observers);
  const studios = list(view?.studios);
  const failedRuns = list(view?.failed_runs);
  const privateValues = [view?.host, ...observers.map(observer => observer?.root),
    ...studios.flatMap(studio => [studio?.root, studio?.listener])];
  const workers = list(controller?.workers).reduce((counts, worker) => {
    const role = roleNames.get(worker?.role) ?? 'Other';
    counts.set(role, (counts.get(role) ?? 0) + 1);
    return counts;
  }, new Map());
  const mode = ['Manual', 'Autonomous'].includes(worker?.mode) ? worker.mode : null;
  const logs = list(worker?.logs).flatMap(entry => {
    const summary = logMessages.get(entry?.type);
    if (!summary) return [];
    const message = operator ? safeMessage(entry.message, privateValues) || summary : summary;
    return [{ at: iso(entry.at), message }];
  }).concat(plannerEvents(worker,false,privateValues));
  return {
    operator,
    plannerAdmissions:list(worker?.plannerAdmissions).map(admission=>{
      const runs = new Map();
      const admissionRuns = new Set(admission.tests.map(test=>test.run));
      for (const studio of studios) for (const check of list(studio.planner_checks)) {
        if (check.version === admission.version && !admissionRuns.has(check.run) && /^[a-f0-9]{24}$/.test(check.run))
          runs.set(check.run,check);
      }
      return {...admission,future:[...runs.values()].sort((a,b)=>b.finished-a.finished)};
    }),
    labDiagnosis:worker?.labDiagnosis ? {requested:count(worker.labDiagnosis.requested),completed:count(worker.labDiagnosis.completed)} : null,
    observe: observeStatus(view?.local_observer, intake, worker, operator, privateValues),
    at: iso(view?.at),
    orchestration: mode ? {
      at: iso(worker.at),
      state: operator ? safeMessage(worker.state, privateValues) || orchestrationState(worker.state)
                      : orchestrationState(worker.state),
      mode,
      started: Boolean(worker.start),
      ...(operator && { modeVersion: id(worker.modeVersion) }),
      pending: projectProposal(worker.pending, operator, privateValues),
      logs,
    } : null,
    usage: controller ? {
      level: acceptedRoles.has(controller.level) ? controller.level : null,
      ready: controller.budgetReady === true || Boolean(allowance),
      allowance: allowance ? {
        ...(operator && { id: id(allowance.id) }),
        active: allowance.active_mode === true,
        tokens: number(allowance.tokens),
        used: number(allowance.used),
        expires: iso(allowance.expires),
      } : null,
      tokens: number(controller.spent?.tokens),
      modelCalls: number(controller.spent?.model_calls),
      workers: Array.isArray(controller.workers) ? [...workers].map(([role, count]) => ({ role, count })) : null,
    } : null,
    resources: capacity ? {
      cpu: number(capacity.cpu),
      cpuLimit: number(capacity.cpu_limit),
      memory: number(capacity.memory),
      memoryLimit: number(capacity.memory_limit),
      hostCpu: number(capacity.host_cpu),
      hostMemory: number(capacity.host_memory),
      hostMemoryTotal: number(capacity.host_total),
      gpus: list(view?.gpu?.devices).map(device => ({
        utilization: number(device?.utilization),
        memory: number(device?.used_mib),
        memoryTotal: number(device?.total_mib),
      })),
    } : null,
    sources: view ? {
      observers: observers.length,
      polling: observers.filter(observer => observer?.running === true).length,
      studios: studios.length,
      monitoredRuns: observers.reduce((count, observer) => count + list(observer?.runs).length, 0),
      activeStudios: studios.filter(studio => studio?.active !== false && Array.isArray(studio?.runs)).length,
      matchedRuns: studios.reduce((count, studio) => count + (number(studio?.matched) ?? 0), 0),
      failedRuns: failedRuns.length,
    } : null,
    map: Array.isArray(map?.files) ? {
      files: map.files.length,
      findings: number(map.findings),
      gaps: Array.isArray(map.gaps) ? map.gaps.length : number(map.gaps),
      inspectedBytes: count(map.scope?.bytes),
      operations: Array.isArray(map.readiness) ? map.readiness.length : null,
      verified: Array.isArray(map.readiness) ? map.readiness.filter(row => row?.status === 'verified').length : null,
      created: iso(map.created),
    } : null,
    ...projectReportHandoff(worker?.reportHandoff, operator, privateValues),
    ...(operator && { operatorSources: operatorSources(studios, observers, failedRuns, map, privateValues,
      view?.at && deviceSnapshot?.at === view.at ? list(deviceSnapshot.studios) : []),
      operatorEvents:operatorEvents(view,worker,privateValues) }),
  };
}
