import {readFileSync} from 'node:fs';
import {openWorkspace,operationsDirectory} from './workspace.mjs';
import {qaAdapterFingerprints,reconcileCaseQAPreProvider} from './case-qa-recovery.mjs';

try {
  if (process.argv[2]==='--adapter-fingerprints') {
    console.log(JSON.stringify(qaAdapterFingerprints()));
  } else {
    const bytes=readFileSync(0);
    if (bytes.length>3*1024*1024) throw Error('QA recovery proof exceeds its bounded input size');
    const directory=process.argv[2]??operationsDirectory();
    const {controller}=openWorkspace(directory);
    try {console.log(JSON.stringify(reconcileCaseQAPreProvider(controller,JSON.parse(bytes))));}
    finally {controller.store.close();}
  }
} catch (error) {
  console.error(error.message);
  process.exitCode=1;
}
