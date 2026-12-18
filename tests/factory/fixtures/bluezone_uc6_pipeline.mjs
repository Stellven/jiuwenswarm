import assert from 'node:assert/strict';
import {mkdirSync,readFileSync,writeFileSync} from 'node:fs';
import {randomBytes} from 'node:crypto';
import {pathToFileURL} from 'node:url';
import {join} from 'node:path';
import {once} from 'node:events';

const [, ,repo,root,python]=process.argv;
const base=join(repo,'packages/software-factory-rsi');
const mod=relative=>import(pathToFileURL(join(base,relative)));
const {observeFactory}=await mod('integrations/m2/observer.js');
const {Controller}=await mod('rsi/core/index.js');
const {Store}=await mod('rsi/store/index.js');
const {createRecord}=await mod('rsi/records/index.js');
const {control,tick}=await mod('operations/orchestrator.mjs');
const {ReportHandoff}=await mod('operations/report-handoff.mjs');
const {createCockpitServer}=await mod('operations/cockpit/server.mjs');
const expected=JSON.parse(readFileSync(join(root,'expected.json')));
const profile=JSON.parse(readFileSync(join(base,'rsi/profiles/runtime-profile.json')));
const directory=join(root,'operations'), factoryHome=expected.factory_home, observerWorkspace=join(root,'observer');
const factoryId='isolated-simulation';
mkdirSync(join(directory,'view'),{recursive:true});
mkdirSync(join(directory,'orchestrator'),{recursive:true});
process.env.RSI_REPORT_PYTHON=python;
const info=await observeFactory({factoryHome,workspace:observerWorkspace,python,once:true});
assert.equal(info.processed_reports,1,JSON.stringify(info));
const store=new Store(join(directory,'controller'));
store.appendEvent('workspace_config',{factoryId,profile});
const c=new Controller({store,profile,factoryId});
const mapRef=store.put(createRecord({id:'private-test-map',kind:'factory_map_snapshot',factory_id:factoryId,
  payload:{sources:[],findings:[],readiness:[],mapping:[],gaps:[]}}));
store.appendEvent('map_published',{ref:mapRef});
c.setReadiness('read_runs','verified',{map_ref:mapRef});
c.setBudget({id:'private-test-budget',spark_time_h:0,tokens:240000,model_calls:6,
  hidden_loop_queries:{per_session:0,lifetime:0},concurrent_sessions:1,improver_share:0,
  autonomy_level_ceiling:'A2',expires_at:new Date(Date.now()+86400000).toISOString()},{role:'human'});
c.advanceAutonomy('A1',{mapRef});
control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:240000,days:1,expected:c.status().budget.id});
const handoff=new ReportHandoff(directory);
let modelCalls=0;
const src={root:factoryHome,origin_root:factoryHome,observerWorkspace,standalone_observer:'isolated-observer',
  journal:join(observerWorkspace,'observer.sqlite'),mount:factoryHome};
const config={profile};
const refresh=async(_c,epoch)=>{
  const at=new Date().toISOString();
  const binding={root:factoryHome,origin_root:factoryHome};
  const write=(rel,value)=>writeFileSync(join(directory,rel),JSON.stringify(value));
  write('view/status.json',{at,topology_epoch:epoch,studios:[],observers:[{...binding,service:src.standalone_observer,
    read_only:true,running:true,standalone_run:info.last_discovered_run,runs:[{id:info.last_discovered_run}]}]});
  write('view/report-sources.json',{discovered:at,epoch,sources:[src]});
  return {stores:1};
};
const model=async({input,engineEvidence})=>{
  modelCalls++;
  const prompt=JSON.parse(input);
  assert.equal(engineEvidence?.engine_id,expected.engine_id,JSON.stringify(prompt).slice(0,1000));
  return {usage:{input_tokens:32,output_tokens:24,cached_input_tokens:0},text:JSON.stringify({
    observation_pointer:'/body/results/0',
    change:'Test one CUDA launch specialization for the measured decode workload.',
    evaluation:'Measure decode tokens/s and rerun output correctness with the sealed workload.'})};
};
const r=await tick(c,'3',{directory,config,refresh,handoff,model});
const state=handoff.status();
assert.equal(state.error,null,JSON.stringify(state));
assert.equal(state.items.length,1,JSON.stringify(state));
const [item]=state.items;
assert.equal(item.improvement_status,'proposed',JSON.stringify({r,state}));
assert.equal(modelCalls,1);
assert.equal(item.report_sha256,expected.report_sha256);
const snapshotReceipt=item.receipt_id;
const repeat=await tick(c,'3',{directory,config,refresh,handoff,model});
assert.equal(modelCalls,1,JSON.stringify(repeat));
assert.equal(handoff.status().items[0].receipt_id,snapshotReceipt);
assert.equal(handoff.status().items[0].case_id,item.case_id);
writeFileSync(join(directory,'orchestrator/status.json'),JSON.stringify({...r,reportHandoff:handoff.status(),at:new Date().toISOString()}));
const operatorToken=randomBytes(32).toString('hex');
writeFileSync(join(root,'operator.token'),operatorToken,{mode:0o600});
const server=createCockpitServer({stateDir:directory,operatorToken});
server.listen(5175,'127.0.0.1');
await once(server,'listening');
try {
  const url='http://127.0.0.1:5175';
  const detail=await fetch(url+'/operator/investigations/'+item.case_id,{headers:{'x-rsi-operator':operatorToken}});
  assert.equal(detail.status,200);
  const investigation=await detail.json();
  assert.equal(investigation.status,'Improvement proposed');
  assert.equal(investigation.messages.filter(message=>message.ref===item.improvement_ref.sha256 &&
    message.body===item.improvement_proposal.change).length,1);
  console.log(url);
  process.stdin.resume();
  await once(process.stdin,'end');
} finally {
  server.close();
  handoff.close(); store.close();
}
