// Resolve the Scheduler request from the private operations scope, never from
// paths, graph snapshots or source bytes supplied by the requesting process.
import {readFileSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {canonicalJSON,digest} from '../../rsi/records/index.js';
import {Store} from '../../rsi/store/index.js';
import {operationsDirectory} from '../../operations/workspace.mjs';
import {repositoryEvidence} from '../../operations/component-diagnosis.mjs';
import {defects,recordedEvidence} from '../../operations/planner-admission.mjs';
import {boundDiagnosis,schedulerChange,schedulerChangeKey} from '../../operations/scheduler-change.mjs';

export async function recordedRequest(request,requestRef) {
  const directory=operationsDirectory();
  const settings=JSON.parse(readFileSync(join(directory,'planner-scope.json'),'utf8'));
  const run=request.run_id;
  const binding=settings.component_sources?.[run];
  if (settings.scheduler_trial!==true || !/^[a-f0-9]{24}$/.test(run) || !binding || binding.run_id!==run)
    throw Error('No enrolled Scheduler trial');
  const store=new Store(join(directory,'controller'),{readOnly:true});
  try {
    const config=store.events({type:'workspace_config'}).at(-1).payload;
    const key=schedulerChangeKey(config.factoryId,request);
    const row=store.db.prepare('SELECT payload FROM events WHERE id=? AND type=?')
      .get('scheduler-change/'+key+'/request','scheduler_change_requested');
    if (!row) throw Error('Missing Scheduler request');
    const event=JSON.parse(row.payload);
    const record=store.resolve(event.ref);
    if (event.factory_id!==config.factoryId || event.run_id!==run || event.key!==key ||
        (requestRef && canonicalJSON(event.ref)!==canonicalJSON(requestRef)) ||
        record.factory_id!==config.factoryId || record.payload.artifact_type!=='scheduler_change_requested' ||
        canonicalJSON(record.refs)!==canonicalJSON([event.finding]) ||
        canonicalJSON(record.payload.content)!==canonicalJSON(request)) throw Error('Different Scheduler request');
    const body=boundDiagnosis(store,config.factoryId,event.finding,request);
    let enrolled;
    for await (const defect of defects(settings)) {
      if (defect.run_id!==run) continue;
      if (enrolled) throw Error('Ambiguous Scheduler handoff');
      enrolled=defect;
    }
    if (!enrolled) throw Error('Missing Scheduler handoff');
    // The trusted archive reader imports Factory modules. Validate the installed
    // Scheduler against the enrolled Git blob before starting that interpreter.
    const repository=await repositoryEvidence(config,run,binding);
    const installed=readFileSync(new URL('../../../../jiuwenswarm/factory/scheduler.py',import.meta.url));
    if (repository.gap || !repository.rows.length || binding.revision!==request.revision ||
        binding.files['jiuwenswarm/factory/scheduler.py']!==request.source_sha256 ||
        digest(installed)!==request.source_sha256) throw Error('Different Scheduler revision or source');
    const evidence=await recordedEvidence(settings,enrolled);
    const expected=schedulerChange(evidence,binding,body.diagnosis);
    if (!expected || body.correction_id!==(evidence.correction_id??null) ||
        canonicalJSON(expected)!==canonicalJSON(request)) throw Error('Different plan or Scheduler frontier');
    return expected;
  } finally { store.close(); }
}

if (process.argv[1] && import.meta.url===pathToFileURL(resolve(process.argv[1])).href) {
  console.log(JSON.stringify(await recordedRequest(JSON.parse(readFileSync(0,'utf8')))));
}
