export function plannerFailure(row) {
  const reason = typeof row.reason === 'string' ? row.reason : '';
  if (/resolve input need .* before dispatch/i.test(reason)) return 'Graph generation stopped on an unresolved input before dispatch.';
  if (/no observable effect on the independent tasks/i.test(reason)) return 'The edit produced no graph change on an independent workload.';
  if (/hardcod|overfit|case.specific/i.test(reason)) return 'The reviewer found the rule specific to one workload.';
  if (/unnecessary blocker|unnecessary prerequisite/i.test(reason)) return 'The reviewer found an unnecessary prerequisite in the graph.';
  if (/material regression/i.test(reason)) return 'The reviewer found a regression on another workload.';
  if (/differs from the recorded correction/i.test(reason)) return 'The graph differed from the historical correction under the earlier admission policy.';
  if (/patch (does not apply|failed)/i.test(reason)) return 'The proposed patch could not be applied to the compiler.';
  if (/Codex subprocess failed/i.test(reason)) return 'The model call failed before comparison.';
  if (/compiler sandbox|isolated planner compil/i.test(reason)) return 'The isolated compiler could not complete the comparison.';
  if (['ir','static','tlc'].includes(row.layer)) return 'The candidate failed the ' + row.layer.toUpperCase() + ' graph check.';
  return row.status === 'error' ? 'The trial ended before an admission decision.' : 'The admission check requested a revision.';
}
