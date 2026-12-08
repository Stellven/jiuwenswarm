import {DatabaseSync} from 'node:sqlite';
import {join} from 'node:path';

export function readPlannerDiff(directory,receipt) {
  if (!/^[a-f0-9]{64}$/.test(receipt)) return null;
  const db=new DatabaseSync(join(directory,'controller','journal.sqlite'),{readOnly:true});
  try {
    const row=db.prepare(`SELECT payload ->> '$.version' AS version, payload ->> '$.evidence.diff' AS diff FROM events
      WHERE type='planner_factory_activation' AND payload ->> '$.action'='admit' AND payload ->> '$.receipt'=?
        AND payload ->> '$.factory'=(SELECT payload ->> '$.factoryId' FROM events WHERE type='workspace_config' ORDER BY seq DESC LIMIT 1)
      ORDER BY seq DESC LIMIT 1`).get(receipt);
    return typeof row?.diff === 'string' ? row : null;
  } finally { db.close(); }
}
