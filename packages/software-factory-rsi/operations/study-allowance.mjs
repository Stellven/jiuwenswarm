// Explicit human decision for the current sealed study grant.
import {readFileSync} from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {openWorkspace,operationsDirectory} from './workspace.mjs';

export function amendStudyAllowance(c,input) {
  return c.store.transaction(()=>{
    c.refresh();
    return c.amendQualificationStudyAllowance(input,{role:'human'});
  });
}

if (process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  let workspace;
  try {
    const input=JSON.parse(readFileSync(0,'utf8'));
    workspace=openWorkspace(operationsDirectory());
    console.log(JSON.stringify(amendStudyAllowance(workspace.controller,input)));
  } catch(error) {
    console.error(error.message);
    process.exitCode=1;
  } finally {
    workspace?.controller.store.close();
  }
}
