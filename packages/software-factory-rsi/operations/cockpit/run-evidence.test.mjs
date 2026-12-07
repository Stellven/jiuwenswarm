import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {mkdtemp,mkdir,realpath,rm,symlink,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {readRunEvidence} from './run-evidence.mjs';
import {projectStatus} from './status.mjs';

test('SEEN follows the verified run identity and only reads published final messages from its sessions',async t => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(),'rsi-cockpit-run-')));
  t.after(() => rm(root,{recursive:true,force:true}));
  const task = 'same-task', origin = '/studio', at = new Date().toISOString();
  const id = createHash('sha256').update('/studio/sched-a\0'+task).digest('hex').slice(0,24);
  const source = {root,origin_root:origin};
  for (const name of ['sched-a','sched-b']) {
    const session = path.join(root,name,'sessions',task);
    await mkdir(path.dirname(session),{recursive:true});
    await writeFile(session+'.jsonl',JSON.stringify({event_type:'chat.tool_result',content:'unpublished'})+'\n'+
      JSON.stringify({event_type:'chat.final',content:'Finished '+name+' token=private-value',t:1})+'\n');
    await writeFile(session+'.state.json','{"outcome":"partial","turns":5}');
  }
  const view = {at,topology_epoch:'demo', studios:[{...source,active:true,runs:[id]}],
    observers:[{...source,running:true,read_only:true,service:'reader',runs:[{id,task,discovered:at}]}],
    local_observer:{at,advice:{signal:'watch',summary:'Monitoring all telemetry.'}}};
  const manifest = {epoch:'demo',discovered:at,sources:[source]};
  const result = await readRunEvidence(id,view,manifest);
  assert.deepEqual(result.comments,[{agent:'Factory agent',text:'Finished sched-a [redacted]',at:'1970-01-01T00:00:01.000Z'}]);
  assert.deepEqual(result.details.map(d=>d.value),['partial','5']);
  if (process.platform === 'linux') {
    // A task-controlled symlink must not turn the operator endpoint into a file reader.
    await symlink(path.join(root,'sched-b','sessions',task+'.jsonl'),
      path.join(root,'sched-a','sessions',task+'.scheduler.jsonl'));
    assert.deepEqual(await readRunEvidence(id,view,manifest),result);
  }
  const seen = projectStatus(view,null,null,true).operatorEvents.find(e=>e.level==='SEEN');
  assert.equal(seen.runId,id);
  assert.deepEqual(seen.comments,[]);  // Fleet-wide watch advice has no run identity.
  assert.equal(projectStatus(view,null,null,false).operatorEvents,undefined);
  assert.equal(await readRunEvidence(id,view,manifest,Date.parse(at)+76_000),null);
  view.observers[0].read_only=false;
  assert.equal(await readRunEvidence(id,view,manifest),null);
});
