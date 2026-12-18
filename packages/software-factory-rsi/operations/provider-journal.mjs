function entries(c,key,type) {
  return c.store.db.prepare("SELECT payload FROM events WHERE type=? AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.key')=?")
    .all(type,c.factoryId,key).map(row=>JSON.parse(row.payload));
}

const matches=(intent,receipt)=>intent.role===receipt.role && intent.index===receipt.index && intent.wire_id===receipt.wire_id;

export function providerJournal(c,key,caseId,role) {
  const id=(type,index)=>[type,key,role,index].join('/');
  return {
    onProviderIntent(index,wire_id) {
      c.store.appendEvent('diagnosis_provider_intent',{factory_id:c.factoryId,key,case_id:caseId,role,index,wire_id},
        {id:id('provider-intent',index)});
    },
    onProviderUsage(index,usage,{wire_id,outcome,source,proof}={}) {
      c.store.appendEvent('diagnosis_provider_receipt',{factory_id:c.factoryId,key,case_id:caseId,role,index,usage,
        ...(wire_id && {wire_id,outcome}),...(source && {source}),...(proof && {proof})},{id:id('provider-receipt',index)});
    }
  };
}

function confirmedUsage(intents,receipts) {
  if (!intents.length || intents.length!==receipts.length ||
      intents.some(intent=>!receipts.some(receipt=>matches(intent,receipt)))) return null;
  const usage={input_tokens:0,cached_input_tokens:0,output_tokens:0};
  for (const receipt of receipts) for (const token of Object.keys(usage)) usage[token]+=receipt.usage[token];
  return usage;
}

export function verifyProviderUsage(c,key,reported) {
  const receipts=entries(c,key,'diagnosis_provider_receipt');
  const usage=confirmedUsage(entries(c,key,'diagnosis_provider_intent'),receipts);
  if (!usage || receipts.some(receipt=>receipt.outcome!=='completed') ||
      Object.keys(usage).some(field=>usage[field]!==reported?.[field]))
    throw Error('Trial requires matching completed provider receipts');
}

export function settleUnusableProviderTurn(c,key,reason) {
  if (c.refresh().modelInvocations[key]?.status!=='intent') return false;
  const usage=confirmedUsage(entries(c,key,'diagnosis_provider_intent'),entries(c,key,'diagnosis_provider_receipt'));
  if (usage) {
    c.completeModelInvocation(key,{usage,outcome:'invalid'});
    return true;
  }
  c.markModelInvocationUnknown(key,{reason});
  return false;
}

export function retireQualificationAllowance(c,input) {
  return c.store.transaction(()=>{
    c.refresh();
    const retirement=c.retireQualificationAllowance(input,{role:'human'});
    const call=c.status().modelInvocations[retirement.authorization.key];
    return {retirement,usage_gap:{key:call.key,wire_id:retirement.authorization.wire_id,model:call.model,
      state:call.status,actual_usage:call.completion?.usage??null,
      confirmed_provider_invocations:call.completion?1:0,unconfirmed_provider_invocations:call.completion?0:1}};
  });
}

export function reconcileProviderReceipts(c,{key,timings}) {
  if (typeof key!=='string' || !Array.isArray(timings) || !timings.length || timings.length>128)
    throw Error('Expected the model invocation key and bounded PC timing receipts');
  return c.store.transaction(()=>{
    const call=c.refresh().modelInvocations[key];
    if (!['outcome_unknown','invalid'].includes(call?.status)) throw Error('Expected a stopped model invocation');
    const intents=entries(c,key,'diagnosis_provider_intent');
    const receipts=entries(c,key,'diagnosis_provider_receipt');
    for (const row of timings) {
      const fromNative=['turn.completed','turn.failed'].includes(row?.event?.type) && /^[a-f0-9]{64}$/.test(row.native_event_sha256);
      const nativeZero=row?.event?.type==='exec.not_dispatched';
      const proof=nativeZero?row.event.proof:typeof row?.outcome==='string' && row.outcome.startsWith('not_dispatched:')?
        row.outcome.slice('not_dispatched:'.length):null;
      const zero=['subscription_preflight_failed','pc_deadline_exhausted','cli_spawn_unavailable','bridge_request_rejected','pc_node_spawn_unavailable'].includes(proof);
      const wireId=fromNative||nativeZero?row.wire_id:row?.request_id;
      const intent=intents.find(entry=>entry.wire_id===wireId);
      if (!intent || row.model!==call.model) throw Error('PC receipt does not match the pinned provider invocation');
      const usage=nativeZero && zero?{input_tokens:0,cached_input_tokens:0,output_tokens:0}:fromNative?Object.fromEntries(['input_tokens','cached_input_tokens','output_tokens']
        .map(token=>[token,row.event.usage?.[token]])):{input_tokens:row.tokens?.prompt_tokens,
        cached_input_tokens:row.tokens?.prompt_tokens_details?.cached_tokens,output_tokens:row.tokens?.completion_tokens};
      if (!Object.values(usage).every(value=>Number.isSafeInteger(value) && value>=0) || (!zero && !usage.input_tokens) || (zero && Object.values(usage).some(value=>value!==0)) ||
          usage.cached_input_tokens>usage.input_tokens || !Number.isSafeInteger(usage.input_tokens+usage.output_tokens))
        throw Error('PC timing receipt lacks complete provider usage');
      const prior=receipts.find(receipt=>matches(intent,receipt));
      const outcome=zero?'not_dispatched':fromNative?(prior?.outcome??'failed'):['stop','tool_calls'].includes(row.outcome)?'completed':'failed';
      if (prior) {
        if (outcome!==prior.outcome || (zero && proof!==prior.proof) || Object.keys(usage).some(token=>usage[token]!==prior.usage[token]))
          throw Error('PC timing receipt conflicts with recorded usage');
        continue;
      }
      if (call.status==='invalid') throw Error('Provider turn already settled');
      providerJournal(c,key,intent.case_id,intent.role).onProviderUsage(intent.index,usage,
        {wire_id:intent.wire_id,outcome,source:fromNative||nativeZero?'operator_pc_native_completion':'operator_pc_timings',...(zero && {proof})});
      receipts.push({...intent,usage,outcome,...(zero && {proof})});
    }
    const usage=confirmedUsage(intents,receipts);
    const pending=intents.filter(intent=>!receipts.some(receipt=>matches(intent,receipt))).map(intent=>intent.wire_id);
    if (usage && call.status==='outcome_unknown') c.completeModelInvocation(key,{usage,outcome:'invalid'});
    return {state:usage?'invalid':'outcome_unknown',pending};
  });
}
