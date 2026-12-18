import {readFileSync} from 'node:fs';
import path from 'node:path';
import {digest} from '../rsi/records/index.js';

const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const same=(a,b)=>digest(a)===digest(b);

function pinnedDocument(file,pin) {
  if (typeof file!=='string' || !path.isAbsolute(file) || !sha(pin))
    throw Error('Fixed control requires an absolute digest-pinned evidence file');
  const bytes=readFileSync(file);
  if (digest(bytes)!==pin) throw Error('Changed fixed-control evidence file');
  return JSON.parse(bytes);
}

export function fixedControlEnrollment(route) {
  const control=route.fixed_control;
  if (control===undefined) return null;
  const slots=route.selection?.slots;
  if (typeof route.study_id!=='string' || !route.study_id.trim() ||
      !Number.isSafeInteger(control?.count) || control.count<1 || control.count>route.max_jobs ||
      !sha(control.source_report_sha256) || !sha(control.source_job_id) || !Array.isArray(slots) ||
      slots.length!==3 || !same(control.choices,{compute:'stock',data:'stock',runtime:'stock'}) ||
      !same(slots.map(slot=>slot.name).sort(),Object.keys(control.choices).sort()))
    throw Error('Fixed control requires the enrolled stock C/D/R row and an explicit study allocation');
  const stockSlots=slots.map(slot=>{
    const stock=slot.options.filter(option=>option.name===control.choices[slot.name]);
    if (stock.length!==1) throw Error('Fixed control does not identify a unique native stock option');
    return {...slot,options:stock};
  });
  const catalog=pinnedDocument(control.source_catalog,control.source_catalog_sha256);
  const archived=catalog.history?.filter(row=>row.job_id===control.source_job_id &&
    row.report_sha256===control.source_report_sha256)??[];
  const archive=archived[0];
  const candidates=route.prediction_context.history?.filter(row=>row.receipt_digest===control.source_report_sha256 &&
    row.status==='measured' && row.parity===true)??[];
  const historical=candidates[0];
  const binding=route.bindings.filter(row=>same(row.choices,{compute:'stock',data:'stock'}));
  const runtime=route.runtime_options.filter(row=>row.name===control.choices[route.runtime_slot]);
  if (catalog.case_id!==route.case_id || catalog.factory_id!==route.factory_id ||
      archived.length!==1 || archive.parity!==true || archive.stable!==true ||
      !same(archive.choices,catalog.stock) || binding.length!==1 || runtime.length!==1 ||
      !same(binding[0].subject,archive.subject) || !same(runtime[0].recipe,archive.recipe) ||
      candidates.length!==1 || !sha(historical.candidate?.id) || !sha(historical.candidate?.digest) ||
      !sha(historical.comparison_digest))
    throw Error('Fixed control differs from the verified historical stock measurement');
  const byName=Object.fromEntries(stockSlots.map(slot=>[slot.name,slot]));
  const compute=byName.compute.options[0].matrix_identity, data=byName.data.options[0].matrix_identity;
  if (byName.compute.dimension!=='C' || byName.data.dimension!=='D' || byName.runtime.dimension!=='R' ||
      ['head_tree','executable_sha256','build_key'].some(key=>compute?.[key]!==archive.subject[key]) ||
      data?.pack_sha256!==archive.subject.model_sha256 || data.reference_sha256!==binding[0].reference_sha256 ||
      !same(byName.runtime.options[0].matrix_identity?.recipe??null,archive.recipe))
    throw Error('Native stock options do not seal the physical control subject');
  const config=pinnedDocument(binding[0].config,binding[0].config_sha256);
  const original=catalog.bindings?.find(row=>row.choices.C===catalog.stock.C && row.choices.D===catalog.stock.D);
  if (!original || !same(original.subject,binding[0].subject) ||
      config.case_id!==route.case_id || config.factory_id!==route.factory_id || config.root!==route.worker_root ||
      config.timing!=='client_stream' || config.repeats!==2 || config.first_seen!==true ||
      config.workloads_sha256!==route.workloads_sha256 || config.reference_sha256!==original.reference_sha256 ||
      config.model_sha256!==original.subject.model_sha256 || config.head_tree!==original.subject.head_tree ||
      config.gpu_uuid!==original.measurement?.gpu_uuid || config.timing!==original.measurement?.timing ||
      config.repeats!==original.measurement?.repeats)
    throw Error('Fixed control requires the historical GPU, exact input pins and two repeated plus first-seen streams');
  return {control,stockSlots,candidate:historical.candidate,comparison_digest:historical.comparison_digest,
    binding:binding[0],recipe:runtime[0].recipe,gpu_uuid:config.gpu_uuid};
}

export function fixedControlSelection(route,fixed,waveId) {
  return {...route.selection,slots:fixed.stockSlots,wave_id:waveId,max_combos:1,
    dimension_shape:{C:1,D:1,R:1},parent_winner:fixed.control.choices,expected_anchor:fixed.control.choices};
}

export function fixedControlDecision(fixed,{selection,native,number,enrollment,taskId}) {
  if (!Number.isSafeInteger(number) || number<1 || number>fixed.control.count || !sha(enrollment))
    throw Error('Fixed control ordinal falls outside the enrolled allocation');
  const report=native.cdr_report;
  const ref=native.direct?.artifacts?.report;
  if (!native.verification?.done || native.direct?.node_id!=='combine_cdr' ||
      native.direct.wave_id!==selection.wave_id || native.direct.selected_count!==1 ||
      report?.wave_id!==selection.wave_id || report.deliveries_budget!==1 ||
      report.matrix?.length!==1 || !same(report.matrix[0].choices,fixed.control.choices) || !ref)
    throw Error('Factory did not select the single enrolled stock control');
  const retained=pinnedDocument(native.direct.report_path,ref.sha256);
  if (!same(retained,report)) throw Error('Fixed-control result differs from the retained Factory report');
  const proof={schema:'rsi.fixed-control/1',enrollment,ordinal:number,task_id:taskId,choices:fixed.control.choices,
    source_catalog_sha256:fixed.control.source_catalog_sha256,source_job_id:fixed.control.source_job_id,
    source_report_sha256:fixed.control.source_report_sha256,factory_report_sha256:ref.sha256,
    candidate_id:fixed.candidate.id,candidate_sha256:fixed.candidate.digest,gpu_uuid:fixed.gpu_uuid};
  return {...proof,decision_sha256:digest(proof)};
}
