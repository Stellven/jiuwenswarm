import assert from 'node:assert/strict';
import test from 'node:test';
import {createServer} from 'node:http';
import {mkdtemp,mkdir,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {digest} from '../rsi/records/index.js';
import {LabArtifactSource} from './lab-artifact-source.mjs';

test('the archive binds each arm to its own worker report and the same workload',async t=>{
  const root=await mkdtemp(path.join(tmpdir(),'rsi-lab-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const put=async value=>{
    const bytes=Buffer.from(JSON.stringify(value)),sha256=digest(bytes);
    await mkdir(path.join(root,sha256.slice(0,2)),{recursive:true});
    await writeFile(path.join(root,sha256.slice(0,2),sha256),bytes);
    return {sha256,size:bytes.length};
  };
  const records=new Map();
  const server=createServer((req,res)=>{
    const r=records.get(req.url.split('/').at(-1));
    res.writeHead(r?200:404);res.end(JSON.stringify(r??{}));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  t.after(()=>new Promise(resolve=>server.close(resolve)));
  const source=new LabArtifactSource(root,'http://127.0.0.1:'+server.address().port);
  const workload={context:1024,n_predict:32,prompts:['hello'],stream:true};
  const pair={target:'spark',pack_sha256:digest('model'),workload_sha256:digest(workload)};
  for(const role of ['control','candidate']) {
    const run_id='labrun-'+digest(role).slice(0,24),task_id='task-'+role,request_id='req-'+role,package_id='pkg-'+role;
    const arm={task_id,run_id,manifest_digest:'sha256:'+digest(role),launch_digest:digest('launch'+role),executable_sha256:digest('binary'+role)};
    pair[role]=arm;
    const {sha256:contract_sha256}=await put({contract_id:task_id,extensions:{'factory.lab-loop':workload}});
    const release_digest=digest('release'+role);
    const admission={decision:'admitted',request_id,package_id,contract_sha256,release_digest,launch_digest:arm.launch_digest,
      executable_sha256:arm.executable_sha256,image:{manifest_digest:arm.manifest_digest},pack:{sha256:pair.pack_sha256}};
    const summary=await put({execution:{release_digest,launch_digest:arm.launch_digest},measurement_semantics:{}});
    const {sha256:report_sha256}=await put({request_id,type:'report',sender:'lab',files:[{name:'summary.json',...summary}],
      body:{request_id,package_id,admission,contract:{sha256:contract_sha256},lab:{name:'spark'},outcome:'completed',results:[]}});
    records.set(run_id,{run_id,task_id,request_id,package_id,release_digest,report_sha256,contract_sha256,contract_id:task_id,
      target_id:'spark',outcome:'completed',report_valid:true,state:'reported'});
  }
  const r=records.get(pair.candidate.run_id);
  r.state='running';
  assert.equal(await source.comparison(pair),null);
  r.state='reported';
  const result=await source.comparison(pair);
  assert.equal(result.control.status,'measured');
  assert.equal(result.candidate.report_sha256,r.report_sha256);
  await assert.rejects(source.comparison({...pair,workload_sha256:digest('different')}),/workload contract mismatch/);
  await assert.rejects(source.comparison({...pair,candidate:{...pair.candidate,manifest_digest:pair.control.manifest_digest}}),/differs from enrolled arm/);
  await writeFile(path.join(root,r.report_sha256.slice(0,2),r.report_sha256),'{}');
  await assert.rejects(source.comparison(pair),/digest mismatch/);
  Object.assign(r,{state:'failed',problems:['invalid report']});
  const failure=await source.comparison(pair);
  assert.equal(failure.candidate.report_sha256,null);
  assert.deepEqual(failure.candidate.problems,['invalid report']);
  assert.equal(failure.candidate.metrics,undefined);
  const verified=await source.failedProtocol(pair,'candidate',failure.candidate);
  assert.deepEqual(verified,{run_id:r.run_id,stream:true,contract_sha256:r.contract_sha256});
  await assert.rejects(source.failedProtocol(pair,'candidate',{...failure.candidate,request_id:'wrong'}),/identity mismatch/);
  await assert.rejects(source.failedProtocol({...pair,workload_sha256:digest('other')},'candidate',failure.candidate),/workload contract mismatch/);
});
