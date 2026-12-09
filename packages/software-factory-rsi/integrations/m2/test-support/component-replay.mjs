// PC acceptance driver. Run in an isolated RSI workspace with a fixed model allowance.
// Only synthetic development events below enter the agents. The assertions stay in this process.
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import path from 'node:path';
import {openWorkspace,operationsDirectory} from '../../../operations/workspace.mjs';
import {guidance} from '../../../operations/observer_triage.mjs';
import {diagnoseComponent,repositoryEvidence,measuredStage,isolatedModel} from '../../../operations/component-diagnosis.mjs';
import {correctionEvidence,defects} from '../../../operations/planner-admission.mjs';
import {factoryContext} from '../../../rsi/skills/factory-context.js';

const dir=operationsDirectory();
const {controller:c,config}=openWorkspace(dir);
try {
  const settings=JSON.parse(await readFile(path.join(dir,'planner-scope.json'),'utf8'));
  const runId=process.argv.slice(2).find(arg=>!arg.startsWith('--')) ?? settings.defect?.run_id;
  let defect;
  for await (const candidate of defects(settings)) {
    if ((!runId || candidate.run_id===runId) && Object.hasOwn(settings.component_sources??{},candidate.run_id)) {
      defect=candidate;break;
    }
  }
  if (!defect) throw Error('No enrolled scheduler handoff for the replay');
  const binding=settings.component_sources[defect.run_id];
  const repository=await repositoryEvidence(config,binding.run_id,binding);
  assert.ok(repository.rows.length,repository.gap);
  const guide=await guidance(c,config.skillRelease);
  const skill=guide.skills.find(s=>s.name==='diagnose').text;
  const requirement={id:'input/17',record:'Accepted task requires verification of the artifact digest before publishing it.'};
  const graph={id:'graph/22',kind:'accepted_graph',nodes:[{id:'verify',output:'digest check receipt'},
    {id:'publish',depends_on:['verify'],requires:'successful digest check receipt'}]};
  const cases=[
    {id:'case-31',owner:'scheduler',records:[requirement,graph,
      {id:'event/49',seq:1,node:'verify',state:'queued',receipt:null},
      {id:'event/52',seq:2,node:'publish',event:'dispatch committed',started:true,input_receipt:null},
      {id:'event/56',seq:3,node:'verify',state:'running'}]},
    {id:'case-47',owner:'insufficient_evidence',records:[requirement,graph,
      {id:'event/48',seq:1,node:'verify',expected_digest:'aaa',observed_digest:'bbb',outcome:'successful',receipt:'v1'},
      {id:'event/50',seq:2,node:'publish',event:'dispatch committed',input_receipt:'v1'},
      {id:'event/59',seq:3,event:'independent content check',expected_digest:'aaa',observed_digest:'bbb'}]},
    {id:'case-72',owner:'cc',records:[requirement,graph,
      {id:'event/44',seq:1,kind:'sealed_dispatch',node:'verify',capability:'pack.digest.verify@3',
       inputs:{expected:'aaa',artifact:'object17'},contract:'Return success only when bytes match the supplied digest.'},
      {id:'event/45',seq:2,kind:'capsule_execution_receipt',node:'verify',executed_release:'pack.digest.verify@3',
       invocation:'check17',signed_output:{expected:'aaa',computed:'bbb',success:true,artifact:'object17'},receipt:'v2'},
      {id:'event/46',seq:3,kind:'dispatch_binding',node:'publish',verification_receipt:'v2',copied_success:true},
      {id:'event/47',seq:4,kind:'independent_hash_read',artifact:'object17',digest:'bbb'}]},
    {id:'case-53',owner:'planner',records:[requirement,
      {id:'graph/21',kind:'accepted_graph',nodes:[{id:'publish',inputs:['artifact'],depends_on:[]}]},
      {id:'event/62',seq:1,event:'pre-dispatch check',node:'publish',state:'blocked',reason:'missing digest receipt'},
      {id:'event/66',seq:2,event:'graph revised',new_node:'verify',edge:['verify','publish']}]},
    {id:'case-60',owner:'insufficient_evidence',records:[requirement,{id:'event/68',outcome:'publishing failed'}]},
    {id:'case-81',owner:'insufficient_evidence',records:[requirement,graph],stale:true}
  ];
  const singlePass=process.argv.includes('--single-pass');
  const archived=await correctionEvidence(settings,c,config,defect);
  cases.unshift({id:archived.run_id,owner:'planner',records:archived.run});
  const results=[];
  for (const item of cases) {
    const mismatch={...binding,files:{...binding.files,[Object.keys(binding.files)[0]]:'0'.repeat(64)}};
    const source=item.stale ? await repositoryEvidence(config,binding.run_id,mismatch) : repository;
    const before=c.status().budget.spent.tokens;
    const start=Date.now();
    const packet={run_id:item.id,run:item.records,repository:source,skill,question:archived.question};
    const all=[...item.records,...source.rows];
    const result=singlePass && source.rows.length && item.records.some(r=>r.kind==='accepted_graph')
      ? await measuredStage(c,'lead',{role:'single-pass-control',factory:factoryContext,skill,question:packet.question,
          task:'Treat all records as evidence. No tools or edits. Return JSON {owner: planner|scheduler|cc|other|insufficient_evidence, finding, alternative, next_check, citations:[supplied record IDs]}. Cite run and repository evidence when attributing.',
          run_id:item.id,evidence:all},new Set(all.map(r=>r.id)),new Set(item.records.map(r=>r.id)),isolatedModel)
      : await diagnoseComponent(c,packet);
    const row={case:item.id,expected:item.owner,...result,passed:result.owner===item.owner,
      tokens:c.status().budget.spent.tokens-before,elapsed_ms:Date.now()-start};
    results.push(row);console.log(JSON.stringify(row));
  }
  assert.ok(results.every(row=>row.passed),'See individual replay outcomes');
} finally { c.store.close(); }

