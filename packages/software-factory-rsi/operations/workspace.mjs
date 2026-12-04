import {randomUUID} from 'node:crypto';
import {accessSync, mkdirSync, renameSync, rmSync, writeFileSync} from 'node:fs';
import path from 'node:path';
import {Controller} from '../rsi/core/index.js';
import {Store} from '../rsi/store/index.js';

export function operationsDirectory() {
  const directory = process.env.RSI_OPERATIONS_DIR;
  if (!directory) throw Error('Set RSI_OPERATIONS_DIR to the operations state directory.');
  return path.resolve(directory);
}

export function openWorkspace(directory) {
  const workspace = path.join(directory,'controller');
  accessSync(path.join(workspace,'journal.sqlite'));
  const store = new Store(workspace);
  try {
    const config = store.events({type:'workspace_config'}).at(-1)?.payload;
    if (!config) throw Error('Initialize the controller workspace before starting RSI operations.');
    return {controller:new Controller({store,profile:config.profile,factoryId:config.factoryId}),config};
  } catch (error) {
    store.close();
    throw error;
  }
}

export function publishFile(file, value) {
  mkdirSync(path.dirname(file),{recursive:true,mode:0o700});
  const temporary = file+'.'+randomUUID()+'.tmp';
  try {
    writeFileSync(temporary,value,{flag:'wx',mode:0o600});
    renameSync(temporary,file);
  } finally {
    rmSync(temporary,{force:true});
  }
}
