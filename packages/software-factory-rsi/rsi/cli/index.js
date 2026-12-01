#!/usr/bin/env node
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { realpath, access } from 'node:fs/promises';
import { createHash, randomUUID } from 'node:crypto';
import { Store } from '../store/index.js';
import { Controller } from '../core/index.js';
import { canonicalJSON, createRecord } from '../records/index.js';
import { loadProfile, readConfig } from '../profiles/index.js';
import { inspectSources, affectedSessions } from '../inspect/index.js';
import { runLoop } from '../workflow/index.js';
import { loadSkills } from '../skills/index.js';

function argumentsOf(args) {
  const [command,...rest]=args,options={};
  for(let i=0;i<rest.length;i+=2) {
    if(!/^--[a-z-]+$/.test(rest[i])||rest[i+1]===undefined||rest[i+1].startsWith('--'))throw new Error('Options require --name value pairs');
    const key=rest[i].slice(2); if(Object.hasOwn(options,key))throw new Error(`Repeated option --${key}`);options[key]=rest[i+1];
  }
  if(!['init','status','refresh','run','ledger','memory','budget'].includes(command))throw new Error('Commands: init, status, refresh, run, ledger, memory, budget');
  const allowed={init:['factory','workspace','profile'],status:['workspace'],refresh:['workspace'],run:['workspace'],ledger:['workspace'],memory:['workspace'],budget:['workspace','set']}[command];
  for(const key of Object.keys(options))if(!allowed.includes(key))throw new Error(`Unsupported --${key} for ${command}`);
  if(!options.workspace)throw new Error('--workspace is required');
  return {command,options};
}
const within=(child,parent)=>{const relative=path.relative(parent,child);return relative==='' || (!relative.startsWith('..'+path.sep)&&relative!=='..'&&!path.isAbsolute(relative));};
export async function main(args=process.argv.slice(2),{write=value=>process.stdout.write(JSON.stringify(value,null,2)+'\n'),capabilities={},boundary,now=()=>Date.now()}={}) {
  const {command,options}=argumentsOf(args),workspace=path.resolve(options.workspace);
  let factoryPath;
  if(command==='init') {
    if(!options.factory)throw new Error('init requires --factory <local-directory>');
    factoryPath=await realpath(path.resolve(options.factory));
    if(within(workspace,factoryPath))throw new Error('Workspace must be outside the read-only factory source scope');
  }
  if(command!=='init') {try {await access(path.join(workspace,'journal.sqlite'));}catch {throw new Error('Workspace is not initialized; run init first');}}
  const store=new Store(workspace);
  try {
    let config=store.events().filter(e=>e.type==='workspace_config').at(-1)?.payload;
    if(command==='init'&&!config) {
      config={factoryId:'factory/'+createHash('sha256').update(factoryPath).digest('hex'),factoryPath,profile:loadProfile(options.profile),skillRelease:'2'};
      store.appendEvent('workspace_config',config);
    }
    if(!config)throw new Error('Workspace is not initialized; run init --factory <path> --workspace <dir>');
    if(factoryPath&&config.factoryPath!==factoryPath)throw new Error('Workspace is bound to another factory');
    if(command==='init'&&options.profile&&canonicalJSON(loadProfile(options.profile))!==canonicalJSON(config.profile))throw new Error('Workspace already pins another profile; initialize a separate workspace for changed calibration');
    const controller=new Controller({store,profile:config.profile,factoryId:config.factoryId,now,boundary});
    const latestMap=()=>store.events().filter(e=>e.type==='map_published').at(-1)?.payload.ref;
    if(command==='budget') {
      if(!options.set)throw new Error('budget requires --set <JSON-or-YAML-file>; this explicit CLI command is the human budget boundary');
      controller.setBudget(readConfig(options.set),{role:'human'});write({status:'budget_set',budget:controller.status().budget});return;
    }
    if(command==='status'){write({...controller.status(),map_ref:latestMap()??null});return;}
    if(command==='ledger'){write(store.ledger());return;}
    if(command==='memory'){write(controller.memoryContext('orchestrator'));return;}
    if(command==='init'||command==='refresh') {
      const budget=controller.status().budget;
      if(!budget||Date.parse(budget.expires_at)<=now()) {write({status:'budget_required',level:'A0',reason:'Source scope registered. Set a human budget, then repeat init or refresh to inspect.'});return;}
      const previousRef=latestMap(),previous=previousRef?store.resolve(previousRef).payload:null;
      const map=await inspectSources({factoryPath:config.factoryPath,profile:config.profile,previous:command==='refresh'?previous:null,now});
      const record=createRecord({id:'map/'+randomUUID(),factory_id:config.factoryId,kind:'factory_map_snapshot',producer:{role:'orchestrator',skills:[],models:[]},payload:map,refs:previousRef?[previousRef]:[]});
      const ref=store.put(record);store.appendEvent('map_published',{ref});
      for(const readiness of map.readiness)controller.setReadiness(readiness.operation,readiness.status,{map_ref:ref,reason:readiness.reason});
      const sessions=Object.values(controller.status().sessions).filter(s=>!s.paused);
      if(previous)for(const action of affectedSessions(previous,map,sessions.map(s=>({...s,map_dependencies:s.map_dependencies??previous.sources}))))controller.pauseForStaleMap(action.session_id,action);
      write({status:'map_published',level:controller.status().level,map_ref:ref,map});return;
    }
    if(command==='run') {
      // Journals created before the workspace recorded its baseline used release 1.
      const skillRefs=controller.activeSkills(await loadSkills({version:config.skillRelease ?? '1'}));
      for(const skill of skillRefs) {
        const old=store.events().find(e=>e.type==='skill_pinned'&&e.payload.name===skill.name&&e.payload.sha256===skill.sha256);
        const ref=old?.payload.ref??store.put(createRecord({kind:'artifact',factory_id:config.factoryId,payload:{artifact_type:'rsi_skill',content:skill}}));
        if(!old)store.appendEvent('skill_pinned',{name:skill.name,sha256:skill.sha256,ref});
      }
      const opportunities=store.events().filter(e=>e.type==='workflow_opportunity').map(e=>e.payload);
      const result=await runLoop({controller,profile:config.profile,capabilities,ledger:()=>store.ledger(),opportunities,skillRefs,mapRef:latestMap(),onEvent:(type,payload)=>store.appendEvent('workflow_'+type,payload)});
      write(result);return;
    }
  } finally {store.close();}
}
if(process.argv[1]&&import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch(error=>{process.stderr.write(JSON.stringify({error:error.code??'CLI_ERROR',message:error.message})+'\n');process.exitCode=1;});
}
