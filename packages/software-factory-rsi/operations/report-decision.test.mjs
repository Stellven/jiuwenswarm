import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { cpSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { createM2ObservationAdapter } from '../integrations/m2/index.js';
import { observerDatabase } from '../integrations/m2/observer.js';
import { withObserverSnapshot } from '../integrations/m2/observer-store.js';
import { runReproductionHost } from '../integrations/m2/reproduction-host.js';
import { createTTFTFixture } from '../integrations/m2/test-support/ttft-fixture.mjs';
import { Controller } from '../rsi/core/index.js';
import { createRecord, digest } from '../rsi/records/index.js';
import { Store } from '../rsi/store/index.js';
import { decideReport, reportDecisionSignature } from './report-decision.mjs';
import { compareSealedArms } from './report-comparison.mjs';

const decode = {quantity:'decode_ms_per_token', unit:'ms/token', boundary:'server_eval_decode',
  aggregation:'single', direction:'lower'};
const throughput = {quantity:'decode_tokens_per_second', unit:'tokens/s', boundary:'server_decode_after_first_token',
  aggregation:'median', direction:'higher'};
const cost = {tokens:10, model_calls:0, spark_time_h:0.1, hidden_loop_queries:0};
const deadline = '2098-01-01T00:00:00Z';

async function setup(t, metric, {relocated = false, ...fixtureOptions} = {}) {
  let store;
  t.after(() => store?.close());
  const f = await createTTFTFixture(t, {metric, ...fixtureOptions});
  const directory = join(f.directory,'ops');
  const factoryPath = join(f.directory,'checkout');
  const hostRoot = relocated ? join(f.directory,'relocated') : f.factoryHome;
  if (relocated) cpSync(f.factoryHome,hostRoot,{recursive:true});
  mkdirSync(factoryPath);
  const git = (...args) => execFileSync('git',args,{cwd:factoryPath,encoding:'utf8',windowsHide:true}).trim();
  git('init','-q');
  git('config','core.autocrlf','false');
  writeFileSync(join(factoryPath,'cc.md'),'interface: sealed build\n');
  git('add','cc.md');
  const revision = git('-c','user.name=RSI test','-c','user.email=rsi@example.test',
    'commit-tree',git('write-tree'),'-m','Fixture');
  const profile = JSON.parse(readFileSync(new URL('../rsi/profiles/runtime-profile.json',import.meta.url)));
  const config = {factoryPath,profile};
  const reopen = () => {
    store?.close();
    store = new Store(join(directory,'controller'));
    return new Controller({store,profile,factoryId:'fixture'});
  };
  const controller = reopen();
  controller.setBudget({id:'operator-grant',expires_at:'2099-01-01T00:00:00Z',autonomy_level_ceiling:'A1',
    spark_time_h:3,tokens:1000,model_calls:10,improver_share:0.1,concurrent_sessions:1,
    hidden_loop_queries:{per_session:0,lifetime:0}},{role:'human'});
  const mapRef = store.put(createRecord({id:'map',kind:'factory_map_snapshot',factory_id:'fixture',
    payload:{sources:[],findings:[],readiness:[],mapping:[],gaps:[]}}));
  const source = {root:hostRoot,origin_root:f.originHome,mount:f.factoryHome,observerWorkspace:f.observerWorkspace,python:f.python};
  const review = {schema:'software-factory-rsi/m2-opportunity-review/1', development_run_ids:f.developmentRunIds,
    mapping:f.measurementMapping, targets:[{kind:'cc',id:'engine',paths:['cc.md'],factory_revision:revision,
      target_ref:f.measurementMapping.measurements[0].target_ref, headroom_minimum:0.1,
      mandatory_checks:[{test_id:'output-parity',check:'output-match'}], reproduction:f.reproduction}],
    diagnosis_cost:cost,session_cost:cost};
  const receipt = cell => withObserverSnapshot(join(f.observerWorkspace,observerDatabase), db =>
    db.report(cell.run_id,cell.request_id,cell.report_sha256));
  const writeReview = (report, content) => {
    const dir = join(directory,'report-reviews');
    mkdirSync(dir,{recursive:true});
    writeFileSync(join(dir,`${report.ref.sha256}.json`),JSON.stringify({schema:'software-factory-rsi/m2-report-review/1',
      receipt_ref:report.ref,review:content}));
  };
  return {f, reopen, review, receipt, writeReview, options:{controller,config,mapRef,directory,source}};
}

test('verified decode report is reconsidered after an exact review arrives across a relocated observer source', async t => {
  const {options,review,receipt,writeReview} = await setup(t,decode,{relocated:true});
  const report = await receipt(review.mapping.measurements[0].measurement);
  const args = {...options,report};
  assert.equal((await decideReport(args)).status,'needs_evidence');
  const before = await reportDecisionSignature(args);
  const wrong = structuredClone(review);
  wrong.mapping.measurements[0].measurement.report_sha256 = 'f'.repeat(64);
  writeReview(report,wrong);
  assert.match((await decideReport(args)).reason,/exact incoming run, request and report digest/);
  assert.notEqual(await reportDecisionSignature(args),before);
  const differentHardware = structuredClone(review);
  differentHardware.mapping.measurements[0].measurement.hardware_ref = {id:'other',sha256:digest('other')};
  writeReview(report,differentHardware);
  assert.match((await decideReport(args)).reason,/hardware/);
  assert.equal(options.controller.store.events({type:'observer_assessment_reviewed'}).length,0);
  writeReview(report,review);
  const repairable = new DatabaseSync(join(options.source.root,'sched-one','factory.sqlite'));
  try {
    const update = repairable.prepare('UPDATE decisions SET action=?');
    const {action} = repairable.prepare('SELECT action FROM decisions').get();
    update.run('{');
    const gap = await decideReport(args);
    assert.equal(gap.status,'waiting_report');
    assert.match(gap.reason,/M2 trace failed:/);
    const unaffected = await reportDecisionSignature(args);
    update.run(action);
    assert.equal(await reportDecisionSignature(args),unaffected);
  } finally { repairable.close(); }
  const result = await decideReport(args);
  assert.equal(result.status,'assessed',JSON.stringify(result));
  assert.equal(result.opportunity_refs.length,1);
  assert.deepEqual(await decideReport(args),result);
  assert.equal(options.controller.store.events({type:'observer_assessment_reviewed'}).length,1);
});

test('client-streamed decode opens an opportunity with reviewed recurrence and an independent reproduction', async t => {
  const metric = {...throughput,quantity:'decode',boundary:'client_first_to_last_streamed_token_id'};
  const {options,review,receipt,writeReview} = await setup(t,metric,{editReport: body => {
    const cell = body.results[0];
    cell.value = cell.samples[1];
  }});
  const report = await receipt(review.mapping.measurements[0].measurement);
  assert.equal((await decideReport({...options,report})).status,'needs_evidence');
  writeReview(report,review);
  const decision = await decideReport({...options,report});
  assert.equal(decision.status,'assessed',decision.reason);
  assert.equal(decision.opportunity_refs.length,1);
});

test('orchestrator records paired decode from a sealed contract once across restart without a review file', async t => {
  const metric = {...throughput,quantity:'decode',boundary:'client_first_to_last_streamed_token_id'};
  const {options,review,reopen,receipt} = await setup(t,metric,{
    editPackage(pkg) {
      pkg.contract.document = {arms:[{id:'A',role:'baseline'},{id:'C3',role:'candidate'}],
        measurement:{metrics:{decode:{better:'higher',unit:'tokens/s'}}}};
      pkg.lab_task.tests = [{...pkg.lab_task.tests[0], arms:['A','C3']}];
    },
    editReport(body) {
      body.results.push({...body.results[0],arm:'A',samples:[6,7,8],value:7});
    },
  });
  const report = await receipt(review.mapping.measurements[0].measurement);
  const result = await decideReport({...options,report});
  assert.equal(result.status,'observed',result.reason);
  const controller = reopen();
  const {comparisons, receipt_ref} = controller.store.resolve(result.comparison_refs[0]).payload.content;
  assert.deepEqual(receipt_ref, report.ref);
  assert.deepEqual(comparisons[0].baseline,{arm:'A',pointer:'/body/results/1',value:7});
  assert.deepEqual(comparisons[0].candidate,{arm:'C3',pointer:'/body/results/0',value:10});
  assert.deepEqual(await decideReport({...options,controller,report}),result);
  assert.equal(controller.store.events({type:'observer_assessment_reviewed'}).length,0);
  const adapter = createM2ObservationAdapter({factoryHome:options.source.root, originHome:options.source.origin_root,
    observerWorkspace:options.source.observerWorkspace, python:options.source.python, developmentRunIds:[report.packet.run_id]});
  const request = (await adapter.readTrace(report.packet.run_id)).requests[0];
  const ambiguous = structuredClone(request);
  ambiguous.report.results.push({...ambiguous.report.results[0]});
  assert.match(compareSealedArms(ambiguous).reason,/ambiguous/);
  const wrongWorkload = structuredClone(request);
  wrongWorkload.report.results[1].request = 'different-input';
  assert.equal(compareSealedArms(wrongWorkload).comparisons.length,0);
  request.comparison_plan.tests[0].compare = {base:'C3',candidate:'A'};
  assert.match(compareSealedArms(request).reason,/unambiguous baseline/);
});

test('one standing scope resolves fresh report identities and evaluates the opening gates for multiple receipts', async t => {
  const {options,review,receipt,reopen} = await setup(t,throughput);
  const reports = await Promise.all(review.mapping.measurements.slice(0,2).map(pair => receipt(pair.measurement)));
  const scoped = structuredClone(review);
  for (const pair of [...scoped.mapping.measurements,scoped.targets[0].reproduction]) {
    for (const cell of [pair.measurement,pair.baseline]) {
      delete cell.report_pointer;
      delete cell.report_sha256;
      delete cell.request_id;
    }
  }
  const template = scoped.mapping.measurements[0];
  scoped.mapping.measurements = [template];
  scoped.development_run_ids = [template.baseline.run_id, scoped.targets[0].reproduction.measurement.run_id];
  delete template.measurement.run_id;
  template.measurement.task_ids = ['task-one','task-two'];
  const dir = join(options.directory,'comparison-scopes');
  mkdirSync(dir,{recursive:true});
  const contract = reports[0].packet.contract_sha256;
  const file = join(dir,contract+'.json');
  const publish = () => writeFileSync(file,JSON.stringify({schema:'software-factory-rsi/m2-comparison-scope/1',
    contract_sha256:contract,development_source_root:options.source.origin_root,review:scoped}));
  publish();
  const first = await decideReport({...options,report:reports[0]});
  assert.equal(first.status,'assessed',first.reason);
  assert.equal(first.opportunity_refs.length,1);
  const controller = reopen();
  const second = await decideReport({...options,controller,report:reports[1]});
  assert.deepEqual(second.opportunity_refs,first.opportunity_refs);
  const pin = await reportDecisionSignature({...options,controller,report:reports[0]});
  scoped.mapping.measurements[0].measurement.lab.name = 'another-spark';
  publish();
  assert.notEqual(await reportDecisionSignature({...options,controller,report:reports[0]}),pin);
  assert.match((await decideReport({...options,controller,report:reports[0]})).reason,/exact incoming/);
});

test('a smoke report remains an observation without a governed measurement', async t => {
  const {options,review,receipt} = await setup(t,decode,{editReport:report => {
    report.results[0].metric = 'generated_tokens';
    report.results[0].unit = 'tokens';
  }});
  const report = await receipt(review.mapping.measurements[0].measurement);
  assert.equal((await decideReport({...options,report})).status,'observed');
  assert.equal(options.controller.store.events({type:'observer_assessment_reviewed'}).length,0);
});

test('arriving native report resolves a lost acknowledgement without submitting or reserving again', async t => {
  const {options,review,reopen,f,receipt} = await setup(t,throughput);
  const {controller,config,mapRef} = options;
  const locations = {factoryHome:f.factoryHome,originHome:f.originHome,observerWorkspace:f.observerWorkspace,python:f.python};
  const adapter = createM2ObservationAdapter({...locations,developmentRunIds:f.developmentRunIds});
  const selected = review.mapping.measurements[0].measurement;
  const initial = f.reproduction.measurement;
  const trace = await adapter.readTrace(initial.run_id);
  const request = trace.requests.find(row => row.request_id === initial.request_id);
  delete review.targets[0].reproduction;
  review.lab_reproduction = {source:{run_id:selected.run_id,request_id:selected.request_id,report_pointer:selected.report_pointer},
    run_id:initial.run_id,task_id:trace.task_id,scheduler_home:'sched-reproduction', package_id:request.package_id,
    package_sha256:request.package.sha256,release_digest:request.release_digest,hardware_ref:selected.hardware_ref,
    environment_ref:selected.environment_ref,deadline};
  let submissions = 0, received;
  const job = await runReproductionHost({controller,config,mapRef,review,...locations,once:true,async call(input) {
    if (input.operation === 'verify') return {state:'verified',endpoint_sha256:digest('lab endpoint'),
      subject:request.arms[initial.arm],run_id:trace.run_id,task_id:trace.task_id,package_id:request.package_id,
      package:request.package,pack_sha256:null,workload_sha256:null};
    assert.equal(input.operation,'submit');
    submissions++;
    received = await f.receiveReproduction(input.idem_key);
    throw Error('Lab acknowledgement lost');
  }});
  assert.equal(job.status,'outcome_unknown');
  const recovered = reopen();
  const report = await receipt(received);
  const other = structuredClone(report);
  other.packet.artifact.sha256 = 'f'.repeat(64);
  other.ref = {id:'m2-report/' + digest({run_id:other.packet.run_id,request_id:other.packet.request_id,
    sha256:other.packet.artifact.sha256}), sha256:digest(other.packet)};
  assert.equal((await decideReport({...options,controller:recovered,report:other})).status,'rejected');
  assert.equal(recovered.status().operations[job.key].status,'outcome_unknown');
  const baseline = new DatabaseSync(join(f.factoryHome,'factory.sqlite'));
  try {
    const update = baseline.prepare('UPDATE decisions SET action=?');
    const {action} = baseline.prepare('SELECT action FROM decisions').get();
    update.run('{');
    const gap = await decideReport({...options,controller:recovered,report});
    assert.equal(gap.status,'waiting_report');
    assert.match(gap.reason,/M2 trace failed:/);
    assert.equal(recovered.status().operations[job.key].status,'completed');
    assert.equal(recovered.status().sessions[`${job.key}/diagnosis`].result,undefined);
    update.run(action);
  } finally { baseline.close(); }
  const result = await decideReport({...options,controller:recovered,report});
  assert.equal(result.status,'resumed',JSON.stringify(result));
  assert.equal(result.result_status,'opened');
  assert.equal(result.reproduction_key,job.key);
  assert.equal(recovered.status().operations[job.key].receipt.report_sha256,received.report_sha256);
  assert.deepEqual(await decideReport({...options,controller:reopen(),report}),result);
  assert.equal(submissions,1);
  const final = reopen();
  assert.equal(final.store.events({type:'operation_intent'}).length,1);
  assert.deepEqual(final.status().budget.spent,cost);
});
