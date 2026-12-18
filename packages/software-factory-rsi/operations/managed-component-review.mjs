// Run the enrolled component investigators over the same read-only PC review transport.
import {createInterface} from 'node:readline';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {digest} from '../rsi/records/index.js';
import {operationsDirectory,openWorkspace} from './workspace.mjs';
import {routesFromFile} from './cc-handoff.mjs';
import {submitComponentRepair} from './component-action.mjs';
import {diagnoseEnrolledRun} from './planner-admission.mjs';

const directory=operationsDirectory();
const runId=process.argv[2];
const settings=JSON.parse(readFileSync(join(directory,'planner-scope.json'),'utf8'));
if (!/^[a-f0-9]{24}$/.test(runId)||!Object.hasOwn(settings.component_sources,runId))
  throw Error('Select an enrolled Factory run');
const channel=createInterface({input:process.stdin,crlfDelay:Infinity});
const lines=channel[Symbol.asyncIterator]();
const {controller,config}=openWorkspace(directory);
async function model({input,timeout,maxBuffer}) {
  const id=digest(input);
  if (JSON.parse(input).run_id!==runId) throw Error('Investigation left the enrolled case');
  console.log(JSON.stringify({type:'diagnosis',caseId:runId,id,input,timeout,maxBuffer}));
  const {done,value}=await lines.next();
  if (done) throw Error('PC review channel closed');
  const result=JSON.parse(value);
  if (result.id!==id || !result.usage || typeof result.text!=='string')
    throw Error('Unbound component review');
  return {text:result.text,usage:result.usage};
}
try {
  const resume=process.argv[3]==='--submit-receipt';
  const result=resume?null:await diagnoseEnrolledRun(directory,controller,config,runId,model);
  const ref=resume?JSON.parse(process.argv[4]):result?.ref;
  const repair=ref && (resume || process.env.RSI_CC_ROUTES) ?
    await submitComponentRepair(controller,config,settings,runId,ref,routesFromFile(process.env.RSI_CC_ROUTES)):undefined;
  const events=kind=>controller.store.events({type:kind}).filter(e=>e.payload.run_id===runId);
  console.log(JSON.stringify({run_id:runId,owner:result?.owner??(ref&&controller.store.resolve(ref).payload.content.diagnosis.owner),diagnosis:ref,repair,
    request:result?.scheduler_change,status:result?.scheduler_change?.status,
    scheduler_requests:events('scheduler_change_requested').length,
    spent:controller.status().budget.spent.tokens}));
} finally {
  channel.close();
  controller.store.close();
}
