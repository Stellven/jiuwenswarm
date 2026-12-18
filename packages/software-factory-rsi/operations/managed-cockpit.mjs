import {createHash} from 'node:crypto';
import {execFile,spawn} from 'node:child_process';
import {existsSync,mkdirSync,mkdtempSync,readFileSync,realpathSync,rmSync} from 'node:fs';
import {once} from 'node:events';
import path from 'node:path';
import {createInterface} from 'node:readline';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import {promisify} from 'node:util';
import {createCockpitServer} from './cockpit/server.mjs';
import {publish} from './orchestrator.mjs';
import {ReportHandoff} from './report-handoff.mjs';
import {publishFile} from './workspace.mjs';

const run = promisify(execFile);
const location = relative => fileURLToPath(new URL(relative,import.meta.url));
const privateDir = directory => mkdirSync(directory,{recursive:true,mode:0o700});
const childEnv = () => Object.fromEntries(Object.entries(process.env)
  .filter(([key]) => !/^(BLUEZONE|COCKPIT|FACTORY|JIUWENSWARM|RSI)_/.test(key)));
const repo = location('../../../');
const python = () => process.env.RSI_REPORT_PYTHON || 'python3';
const factoryMount = '/factory-source';
const journalMount = '/observer-state';

function verifyScope(directory,factoryHome) {
  if (process.platform!=='linux') throw Error('Managed Cockpit verification requires a Linux worker.');
  const root = realpathSync(factoryHome);
  const operations = realpathSync(directory);
  const contains = (parent,child) => parent===child || child.startsWith(parent+path.sep);
  if (!path.isAbsolute(factoryHome) || !path.isAbsolute(directory) || contains(root,operations) ||
      contains(operations,root) || !existsSync(path.join(root,'factory.sqlite'))) {
    throw Error('Select a canonical standalone Factory home and a separate isolated operations directory.');
  }
  return {root,operations};
}

async function readStartup(child,stream,name) {
  const reader = createInterface({input:stream,crlfDelay:Infinity});
  const startup = async()=>{
    let document = '';
    for await (const line of reader) {
      document += line;
      if (document.length>8192) throw Error(name+' returned invalid startup information.');
      if (document.trim().endsWith('}')) return JSON.parse(document);
    }
    throw Error(name+' returned no startup information.');
  };
  const abort = new AbortController();
  try {
    return await Promise.race([
      startup(),
      once(child,'exit',{signal:abort.signal}).then(([status])=>{
        throw Error(name+' stopped during startup ('+status+').');
      }),
      delay(10_000,undefined,{ref:false,signal:abort.signal}).then(()=>{
        throw Error(name+' startup timed out.');
      }),
    ]);
  } finally {
    abort.abort();
    reader.close();
  }
}

async function stopChild(child,signal='SIGTERM') {
  if (child.exitCode!==null || child.signalCode!==null || child.pid===undefined) return;
  const done = once(child,'exit');
  child.kill(signal);
  const stopped = await Promise.race([done.then(()=>true),delay(5_000,undefined,{ref:false}).then(()=>false)]);
  if (!stopped) {
    child.kill('SIGKILL');
    await done;
  }
}

async function useObserver({operations,root},callback) {
  const observer = createHash('sha256').update(root).digest('hex');
  const work = path.join(operations,'managed-observers',observer);
  privateDir(work);
  const binding = mkdtempSync(path.join(path.dirname(work),'binding-'));
  const pidFile = path.join(binding,'pid');
  const journal = path.join(work,'observer.sqlite');
  const configFile = path.join(binding,'instances.json');
  // A private PID namespace lets the kernel reap the complete observer tree on teardown.
  const args = ['--unshare-net','--unshare-pid','--as-pid-1','--die-with-parent','--new-session','--clearenv','--setenv','PATH','/usr/bin',
    '--info-fd','3','--proc','/proc','--dev','/dev','--tmpfs','/tmp','--ro-bind','/usr','/usr'];
  for (const library of ['/lib','/lib64','/etc/ld.so.cache']) {
    if (existsSync(library)) args.push('--ro-bind',library,library);
  }
  args.push('--ro-bind',process.execPath,'/rsi-node','--ro-bind',location('../'),'/rsi-package',
    '--ro-bind',root,factoryMount,'--bind',work,journalMount,
    '/rsi-node','/rsi-package/rsi/cli/index.js','observe',
    '--home',factoryMount,'--origin-home',root,'--workspace',journalMount,
    '--python','/usr/bin/python3','--poll-ms','500');
  const child = spawn('bwrap',args,{env:childEnv(),stdio:['ignore','ignore','inherit','pipe']});
  let observerPid;
  try {
    const info = await readStartup(child,child.stdio[3],'Factory observer');
    const pid = info['child-pid'];
    if (!Number.isSafeInteger(pid) || pid<=0) throw Error('Bubblewrap did not identify the Factory observer PID.');
    observerPid = pid;
    publishFile(pidFile,String(pid));
    publishFile(configFile,JSON.stringify({observers:[{
      id:'managed-'+observer,standalone_root:root,root,mount:factoryMount,pid_file:pidFile,journal,
    }]}));
    return await callback(configFile);
  } finally {
    if (observerPid && child.exitCode===null && child.signalCode===null) {
      try { process.kill(observerPid,'SIGKILL'); } catch (error) {
        if (error.code!=='ESRCH') throw error;
      }
    }
    await stopChild(child);
    rmSync(binding,{recursive:true,force:true});
  }
}

async function collect(operations,configFile) {
  await run(python(),['-B',location('./collect.py'),'--once','--configured-only'],{
    cwd:repo,env:{...childEnv(),RSI_OPERATIONS_DIR:operations,RSI_STUDIO_INSTANCES:configFile},timeout:12_000,
  });
  return JSON.parse(readFileSync(path.join(operations,'view','status.json'),'utf8'));
}

async function withManagedReport({directory,controller,config,request_id,factory_home,consume},callback) {
  if (!/^labreq-[a-f0-9]{24}$/.test(request_id)) throw Error('A native Lab Manager request identifier is required.');
  const scope = verifyScope(directory,factory_home);
  const start = controller.store.events({type:'orchestration_start'}).at(-1);
  if (!start || start.payload.factory_id!==controller.factoryId) {
    throw Error('Start RSI in the isolated controller before observing the managed report.');
  }
  publishFile(path.join(scope.operations,'orchestrator','discover'),start.id);
  return useObserver(scope,async configFile=>{
    let issue = 'No matching observer report.';
    const deadline = Date.now()+35_000;
    do {
      const view = await collect(scope.operations,configFile);
      const entry = view.observers.find(item=>item.root===scope.root);
      if (entry?.standalone_run && entry.last_report && !entry.error) {
        const handoff = new ReportHandoff(scope.operations);
        try {
          await handoff.poll(controller,config,start.id,{consume});
          const {items,error} = handoff.status();
          const item = items.find(row=>row.request_id===request_id && row.status==='observed' &&
            row.run_id===entry.standalone_run && row.receipt_id && row.receipt_sha256);
          if (item && !error) return callback(item);
          issue = error || items.find(row=>row.request_id===request_id)?.reason || issue;
        } finally {
          handoff.close();
        }
      } else {
        issue = entry?.error || issue;
      }
      await delay(500);
    } while (Date.now()<deadline);
    throw Error('Native handoff for '+request_id+' is unavailable. '+issue);
  });
}

export async function observeManaged(input) {
  return withManagedReport(input,item=>item);
}

export async function withManagedCockpits({directory,factory_home,lab_url},callback) {
  const {root,operations} = verifyScope(directory,factory_home);
  const rsi = createCockpitServer({stateDir:operations});
  rsi.listen(0,'127.0.0.1');
  await once(rsi,'listening');
  const rsiUrl = 'http://127.0.0.1:'+rsi.address().port;
  const cockpit = spawn(python(),['-uB',location('./managed_cockpit.py'),'serve',operations,root,rsiUrl,lab_url||''],{
    cwd:repo,env:{...childEnv(),PYTHONPATH:repo},stdio:['ignore','pipe','inherit'],
  });
  try {
    const {url:factoryUrl} = await readStartup(cockpit,cockpit.stdout,'Factory Cockpit');
    if (!/^http:\/\/127\.0\.0\.1:[1-9][0-9]*$/.test(factoryUrl)) throw Error('Factory Cockpit must listen on IPv4 loopback.');
    return await callback({factoryUrl,rsiUrl});
  } finally {
    await stopChild(cockpit);
    await new Promise(resolve=>rsi.close(resolve));
  }
}

export async function verifyManaged(input) {
  return withManagedReport(input,item=>verifyHandoff(input,item));
}

async function verifyHandoff(input,item) {
  if (!item.improvement_proposal || !item.improvement_ref) {
    throw Error('The managed report has no verified RSI proposal yet.');
  }
  const {directory,controller,request_id,not_before} = input;
  const handoff = new ReportHandoff(directory);
  try {
    publish(controller,directory,{state:'Diagnosis recorded.'},handoff);
  } finally {
    handoff.close();
  }
  const evidenceRoot = path.join(directory,'managed-evidence');
  privateDir(evidenceRoot);
  const evidenceDir = mkdtempSync(path.join(evidenceRoot,request_id+'-'));
  const junit = path.join(evidenceDir,'uc6.xml');
  return withManagedCockpits(input,async ({factoryUrl})=>{
    const env = {...childEnv(),PYTHONPATH:repo,BLUEZONE_LIVE:'1',BLUEZONE_COCKPIT_URL:factoryUrl};
    const pins = ['run_id','request_id','package_id','release_digest','report_sha256','receipt_sha256','engine_id'];
    for (const key of pins) {
      if (!item[key]) throw Error('Missing verified handoff pin '+key+'.');
      env['BLUEZONE_RSI_'+key.toUpperCase()] = item[key];
    }
    if (not_before) env.BLUEZONE_RSI_NOT_BEFORE = not_before;
    try {
      const {stdout,stderr} = await run(python(),['-B',location('./managed_cockpit.py'),'verify',junit],{
        cwd:repo,env,timeout:90_000,maxBuffer:1024*1024,
      });
      if (stderr) process.stderr.write(stderr);
      return {...JSON.parse(stdout),junit:path.relative(evidenceRoot,junit),
        junit_sha256:createHash('sha256').update(readFileSync(junit)).digest('hex')};
    } catch (error) {
      if (error.stderr) process.stderr.write(error.stderr);
      throw Error('Live UC6 did not pass for '+request_id+'. '+error.message.split('\n')[0]);
    }
  });
}

export async function verifyObservedDelivery(input) {
  const handoff=new ReportHandoff(input.directory);
  try {
    handoff.reconcileImprovements(input.controller,null);
    const item=handoff.status().items.find(row=>row.request_id===input.request_id &&
      row.report_sha256===input.report_sha256 && row.case_id===input.case_id &&
      row.improvement_ref?.sha256===input.proposal.sha256);
    if (!item) throw Error('The observer has not linked the native report to this DeepAgent proposal');
    return await verifyHandoff(input,item);
  } finally { handoff.close(); }
}

// Keep the read-only observer alive while the standard orchestrator performs model turns.
export async function withQualificationObserver(directory,factoryHome,controller,run) {
  const scope=verifyScope(directory,factoryHome);
  const start=controller.store.events({type:'orchestration_start'}).at(-1);
  if (!start || start.payload.factory_id!==controller.factoryId) throw Error('Start the enrolled controller first');
  publishFile(path.join(scope.operations,'orchestrator','discover'),start.id);
  return useObserver(scope,async configFile=>{
    await collect(scope.operations,configFile);
    let closed=false,collection=Promise.resolve();
    const timer=setInterval(()=>{
      if (!closed) collection=collection.then(()=>collect(scope.operations,configFile)).catch(error=>process.stderr.write(error.message+'\n'));
    },10000);
    try {return await run(configFile);}
    finally {closed=true;clearInterval(timer);await collection;}
  });
}
