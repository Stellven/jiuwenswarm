import {createRecord} from '../records/index.js';

const versionOne = 'You work in RSI, reviewing completed software Factory runs. The planner compiles the accepted task input and available capabilities into a graph and node contracts. The Factory scheduler admits inputs, binds nodes, and dispatches eligible work. A capability capsule (CC) performs its contracted work and returns artifacts. Verifiers check results. Lab measures delivered builds. An observed correction can originate at any of these boundaries. An attribution does not authorize an edit.';

export const factoryContext = versionOne;

export function pinFactoryContext(controller) {
  return controller.store.put(createRecord({kind:'artifact',factory_id:controller.factoryId,
    payload:{artifact_type:'factory_context',content:{version:1,text:factoryContext}}}));
}

export function sessionFactoryContext(controller,session) {
  // Sessions created before the first explicit pin used this exact released text.
  if (!session.factoryContextRef) return versionOne;
  const record=controller.store.resolve(session.factoryContextRef);
  if (record.factory_id!==controller.factoryId || record.payload.artifact_type!=='factory_context' ||
      typeof record.payload.content?.text!=='string') throw Error('Invalid pinned Factory context');
  return record.payload.content.text;
}
