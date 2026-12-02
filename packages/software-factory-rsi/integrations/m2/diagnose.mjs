import { parseArgs } from 'node:util';
import { createM2ObservationAdapter } from './index.js';

try {
  const { values } = parseArgs({ options: Object.fromEntries(
    ['home', 'origin-home', 'run-id', 'request-id', 'result', 'focus', 'corpus', 'python'].map(key => [key, { type: 'string' }])
  ) });
  for (const key of ['home', 'run-id', 'request-id', 'result']) {
    if (!values[key]) throw new Error(`Missing --${key}`);
  }
  const runId = values['run-id'];
  const adapter = createM2ObservationAdapter({
    factoryHome: values.home, originHome: values['origin-home'], developmentRunIds: [runId],
    corpusPath: values.corpus, python: values.python,
  });
  const packet = await adapter.lookupMeasurement({
    runId, requestId: values['request-id'], reportPointer: values.result, focus: values.focus,
  });
  console.log(JSON.stringify(packet, null, 2));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
