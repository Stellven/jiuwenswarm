import test from 'node:test';
import assert from 'node:assert/strict';
import {routineDecisionWithinAllowance,settledCorrectionResearch} from './routine-diagnosis-budget.mjs';

test('single-decision fallback preserves the wire reserve and case authority at a small remaining allowance',()=>{
  const report='a'.repeat(64),selection='b'.repeat(64),measurement='c'.repeat(64),source={id:'source',sha256:report};
  const prompt={case_id:'case',task:'ordinary',orientation:'redundant '.repeat(4000),
    qa_available:true,lab_qa_available:true,case_summary:{still_open:['No synchronized GPU trace.']},
    evidence:[{artifact_type:'rsi_engine_observation',evidence_ref:source,content:{report_sha256:report,
      results:{columns:['pointer','metric','value','unit','workload'],
        rows:[['/body/results/0','decode_tokens_per_second',949,'tokens/s',null]]}}}],
    evidence_refs:[source],factory_selection:{wave:6,current_measurement:{tok_s:949,parity:true},
      measurement_pack:{sha256:'pack',format:'q4'},ranking_diagnostics:{rule:{min_mean_gain:0.02}},
      selection_ref:{id:'selection',sha256:selection},measurement_ref:{id:'measurement',sha256:measurement},
      menu_complete:true,menu_columns:['index','candidate_id','choices','anchor','native_forecast_tok_s','native_priority','native_selected','selected','forecast_tok_s','acquisition'],
      menu:[[1,'a',{data:'q4'},false,944,1,true,false,946,null],[2,'b',{data:'q4'},false,943,2,false,true,947,null]]},
    performance_study:{stage:'search',active_ranker:{policy:{method:'adaptive'},methods:['additive','rsi_generated','stock']}},
    engine_proposal_schema:{required:['observation_pointer','change','evaluation','strategy'],
      properties:{strategy:{required:['action','rationale','validation'],properties:{
        action:{enum:['predict','retrieve_evidence']},inquiry:{properties:{owner:{enum:['research','factory_qa']}}}}}}},
    scoped_qa:[{owner:'factory_qa',report_sha256:report,receipt:source,answer:'Independent scoped answer.'}],
    settled_research:[{ref:source,name:'search_web',findings:[{title:'Prior result',url:'https://example.test/paper'}]}],
    strategy_correction:{original_key:'settled',reason:'invalid-format'},
  };
  const normal=routineDecisionWithinAllowance(prompt,100000);
  assert.equal(normal.input,JSON.stringify(prompt));
  const brief=routineDecisionWithinAllowance(prompt,24000);
  assert.ok(brief.compacted);
  assert.ok(brief.estimate>=Buffer.byteLength(brief.input)+16384);
  assert.ok(brief.estimate>=Buffer.byteLength(JSON.stringify(brief.input))+2048);
  assert.equal(routineDecisionWithinAllowance(prompt,brief.estimate-1,{fitsPrompt:()=>false}),null);
  assert.equal(routineDecisionWithinAllowance(prompt,16384),null);
  const body=JSON.parse(brief.input);
  assert.deepEqual(body.case_summary.still_open,prompt.case_summary.still_open);
  assert.equal(body.factory_selection.current_measurement.parity,true);
  assert.equal(body.factory_selection.measurement_pack.format,'q4');
  assert.equal(body.factory_selection.ranking_diagnostics.rule.min_mean_gain,0.02);
  assert.deepEqual(body.performance_study.active_ranker.methods,prompt.performance_study.active_ranker.methods);
  assert.equal(body.settled_research[0].findings[0].url,'https://example.test/paper');
  assert.equal(body.strategy_correction.original_key,'settled');
});

test('correction reads exact settled lookup records and preserves unknown status',()=>{
  const ref={id:'lookup',sha256:'a'.repeat(64)};
  const c={factoryId:'factory',store:{db:{prepare:()=>({all:(...scope)=>{
    assert.deepEqual(scope,['factory','case','settled']);
    return [{payload:JSON.stringify({ref})}];
  }})}},buildContext:(role,refs)=>{
    assert.equal(role,'orchestrator');
    assert.deepEqual(refs,[ref]);
    return [{factory_id:'factory',payload:{artifact_type:'rsi_diagnosis_lookup',
      content:{name:'search_rsi_memory',query:'earlier evidence',data:{status:'target_unknown',reason:'Earlier target unknown'}}}}];
  }};
  assert.deepEqual(settledCorrectionResearch(c,{case_id:'case',strategy_correction:{original_key:'settled'}}),[
    {ref,name:'search_rsi_memory',query:'earlier evidence',status:'target_unknown',reason:'Earlier target unknown',
      findings:undefined,observations:'null'},
  ]);
});

test('an already queued correction reads only its matching authenticated memory attachment',()=>{
  const source={id:'source',sha256:'b'.repeat(64)},lookup={id:'lookup',sha256:'a'.repeat(64)},memory={id:'memory',sha256:'c'.repeat(64)};
  const attachment={factory_id:'factory',case_id:'case',report_sha256:'report',enrollment:'enrolled',
    original_key:'settled',correction_key:'correction',engine_memory_ref:memory};
  const records={
    source:{factory_id:'factory',payload:{content:{qualification:{enrollment:'enrolled'}}}},
    lookup:{factory_id:'factory',payload:{artifact_type:'rsi_diagnosis_lookup',content:{name:'search_rsi_memory',
      query:'historical observations',data:{status:'target_unknown'}}}},
    memory:{factory_id:'factory',refs:[lookup],payload:{artifact_type:'rsi_engine_case_memory',
      content:{status:'verified_engine_case_history',case_id:'case',report_sha256:'report',physical_count:1,
        history:[{wave:6,pack_format:'q4',pack_sha256:'pack',policy:{method:'stock'},tok_s:900,parity:true,
          forecast_tok_s:910,forecast_minus_actual_tok_s:10,report_sha256:'prior-report'}]}}},
  };
  const c={factoryId:'factory',store:{db:{prepare:()=>({all:()=>[{payload:JSON.stringify({ref:lookup})}],
    get:id=>{assert.equal(id,'engine-correction-memory/correction');return {payload:JSON.stringify(attachment)};}})}},
    buildContext:(_,refs)=>refs.map(ref=>records[ref.id])};
  const request={key:'correction',case_id:'case',report_sha256:'report',source_ref:source,
    strategy_correction:{original_key:'settled'}};
  const evidence=settledCorrectionResearch(c,request);
  assert.equal(evidence[0].status,'target_unknown');
  assert.equal(evidence[1].status,'verified_engine_case_history');
  assert.equal(evidence[1].observations[0][4],900);
  attachment.report_sha256='unrelated';
  assert.throws(()=>settledCorrectionResearch(c,request),/differs from the pending correction/);
});
