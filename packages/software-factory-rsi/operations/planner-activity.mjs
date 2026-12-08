import {execFileSync} from 'node:child_process';

// Old finished events carry a receipt but no clock. The service emits that same
// receipt after the activation commits. Read only its bounded completion records.
let journalTimes = new Map();
let lastRead = 0;
function serviceTimes() {
  if (process.platform !== 'linux' || Date.now() - lastRead < 60000) return journalTimes;
  lastRead = Date.now();
  try {
    const text = execFileSync('journalctl',['--user','-u','rsi-planner-admission.service',
      '--grep','^\\{"status":"(admitted|rolled_back)"','-n','64','-o','json','--output-fields=MESSAGE','--no-pager'],
    {encoding:'utf8',timeout:2500,maxBuffer:2*1024*1024,stdio:['ignore','pipe','ignore']});
    const times = new Map();
    for (const line of text.trim().split('\n').filter(Boolean)) {
      const row = JSON.parse(line);
      const {receipt} = JSON.parse(row.MESSAGE);
      // The journal receipt is only a lookup key for an existing activation.
      if (typeof receipt === 'string' && receipt.length <= 73) times.set(receipt, Number(row.__REALTIME_TIMESTAMP)/1000);
    }
    journalTimes = times;
  } catch { /* Journal access is optional. The recorded trial start is still available. */ }
  return journalTimes;
}

const sql = `
  WITH recent AS (
    SELECT seq,type,payload FROM events
    WHERE type IN ('planner_change_proposed','planner_trial_finished','planner_factory_activation')
      AND json_extract(payload,'$.factory') = ?
      AND (type != 'planner_trial_finished' OR json_extract(payload,'$.status') IN ('rejected','error'))
    ORDER BY seq DESC LIMIT 64
  )
  SELECT e.seq, e.type, e.payload ->> '$.status' AS status, e.payload ->> '$.action' AS action,
    coalesce(e.payload ->> '$.candidate_sha256',e.payload ->> '$.version',p.payload ->> '$.candidate_sha256') AS version,
    coalesce(e.payload ->> '$.attempt',e.payload ->> '$.evidence.attempt_id') AS attempt,
    coalesce(e.payload ->> '$.identity.cases.trigger.run', e.payload ->> '$.identity.cases[0].run',
      e.payload ->> '$.evidence.identity.cases.trigger.run',p.payload ->> '$.identity.cases.trigger.run',
      p.payload ->> '$.identity.cases[0].run') AS run,
    e.payload ->> '$.evidence.cases.trigger.task_input.contract.id' AS workload,
    e.payload ->> '$.identity.correction.node' AS node,
    e.payload ->> '$.receipt' AS receipt, e.payload ->> '$.at' AS eventAt,
    r.payload ->> '$.at' AS started, substr(e.payload ->> '$.hypothesis',1,1200) AS hypothesis,
    substr(coalesce(nullif(e.payload ->> '$.reason',''),nullif(e.payload ->> '$.review.cause',''),
      (SELECT value FROM json_each(e.payload,'$.child.problems')
       WHERE json_type(e.payload,'$.child.problems')='array' AND type='text' AND trim(value)!='' LIMIT 1)),1,1200) AS reason,
    e.payload ->> '$.child.layer' AS layer,
    substr(e.payload ->> '$.evidence.review.cause',1,1200) AS benefit
  FROM recent e
  LEFT JOIN events r ON r.id=coalesce(e.payload ->> '$.attempt',e.payload ->> '$.evidence.attempt_id')
    AND r.type='planner_trial_reserved' AND r.payload ->> '$.factory'=e.payload ->> '$.factory'
  LEFT JOIN events p ON p.id=r.id || '/proposal' AND p.type='planner_change_proposed'
    AND p.payload ->> '$.factory'=e.payload ->> '$.factory'
  ORDER BY e.seq DESC`;

// Project selected scalars only. A full activation contains compiler source diffs and TaskInputs.
export function plannerActivity(db, factory, getTimes=serviceTimes) {
  const rows = db.prepare(sql).all(factory);
  const workloads = new Map(rows.filter(r=>r.run && r.workload).map(r=>[r.run,r.workload]));
  const times = rows.some(r=>r.receipt && !r.eventAt) ? getTimes() : new Map();
  return rows.map(row=>{
    const clock = row.eventAt ?? times.get(row.receipt);
    const time = clock ?? row.started;
    return {...row,workload:row.workload ?? workloads.get(row.run),
      at:time != null && Number.isFinite(new Date(time).valueOf()) ? new Date(time).toISOString() : null,
      trialStart:clock == null && row.started != null};
  });
}
