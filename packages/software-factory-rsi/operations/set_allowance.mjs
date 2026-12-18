import {randomUUID} from 'node:crypto';
import {readFileSync} from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {openWorkspace,operationsDirectory} from './workspace.mjs';
import {diagnosisRuntime} from '../integrations/diagnosis/deepagent.mjs';

export function grantAllowance(controller, {tokens,days,expected}, {startDiagnosis=false}={}) {
  return controller.store.transaction(()=>{
    if (!Number.isSafeInteger(tokens) || tokens<0 || ![1,7,30].includes(days)) {
      throw Error('Enter a nonnegative whole token allowance for 1, 7 or 30 days.');
    }
    try {
      const prior = controller.refresh().budget;
      if (expected!==(prior?.id??null)) throw Error('Allowance changed. Refresh and retry.');
      const now = controller.now();
      const active = prior?.budget_unit==='codex_tokens' && Date.parse(prior.expires_at)>now;
      const ceiling = prior?.autonomy_level_ceiling??'A0';
      const grant = {
        id:'budget/'+randomUUID(),budget_unit:'codex_tokens',tokens,
        ...(!active ? {starts_at:new Date(now).toISOString()} :
          prior.starts_at===undefined ? {} : {starts_at:prior.starts_at}),
        expires_at:active ? prior.expires_at : new Date(now+days*86_400_000).toISOString(),
        model_budget_mode:'post_call_usage',model_calls_unit:diagnosisRuntime(active?prior:undefined)==='deepagent'?'agent_invocations':'codex_cli_invocations',model_calls:0,spark_time_h:0,
        hidden_loop_queries:prior?.hidden_loop_queries??{per_session:0,lifetime:0},
        concurrent_sessions:prior?.concurrent_sessions??1,improver_share:prior?.improver_share??0,
        autonomy_level_ceiling:startDiagnosis && ceiling==='A0' ? 'A1' : ceiling,
        post_call:prior?.post_call??{max_invocation_seconds:120,max_context_bytes:131072,max_output_bytes:1048576},
      };
      controller.setBudget(grant,{role:'human'});
      return {tokens,expires:grant.expires_at,spent:controller.status().budget.spent.tokens};
    } catch (error) {
      controller.refresh();
      throw error;
    }
  });
}

if (process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  let controller;
  try {
    ({controller}=openWorkspace(operationsDirectory()));
    console.log(JSON.stringify(grantAllowance(controller,JSON.parse(readFileSync(0,'utf8')))));
  } catch (error) {
    console.log(JSON.stringify({error:error.message}));
    process.exitCode=1;
  } finally {
    controller?.store.close();
  }
}
