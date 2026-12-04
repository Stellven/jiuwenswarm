"""Find related source observations across repository swarms without granting eligibility."""
import json
import re
import sqlite3
from contextlib import closing

_STOP = set("this that from with using when into which then each these data returns produce produces implement source engine capsule mechanism operation checker actor verify result".split())


def _terms(text):
    return set(re.findall(r"[a-z0-9]{2,}", str(text).lower())) - _STOP


def lookup(root, current_repo, proposal):
    """Search recent distinct projects, preferring mechanisms sharing specific vocabulary."""
    wanted = _terms(f"{proposal.get('mechanism', '')} {proposal.get('actor_job', '')}")
    if not wanted:
        return []
    candidates = {}
    # Read lane JSON only. Published artifacts can be large and have a separate proof scope.
    with closing(sqlite3.connect(root / 'swarm.sqlite', timeout=10)) as db:
        rows = db.execute("""SELECT data FROM runs WHERE lower(json_extract(data,'$.repo')) != lower(?)
                             AND json_extract(data,'$.status') IN ('partial','completed')
                             ORDER BY rowid DESC LIMIT 128""", (current_repo,))
        for (raw,) in rows:
            run = json.loads(raw)
            if not re.fullmatch(r'[0-9a-f]{40}', run.get('revision') or ''):
                continue
            for lane in run['lanes']:
                if lane.get('status') != 'completed':
                    continue
                result = lane.get('result') or {}
                item = result.get('proposal') or {}
                terms = _terms(f"{item.get('mechanism', '')} {item.get('actor_job', '')}")
                shared = wanted & terms
                if len(shared) < 2 or not item.get('source_path') or not item.get('line'):
                    continue
                # Normalize for long reports, and give each repository only one prompt slot.
                score = len(shared) / len(wanted | terms)
                repo = run['repo'].casefold()
                if repo in candidates and score <= candidates[repo][0]:
                    continue
                candidates[repo] = score, dict(repo=run['repo'], revision=run['revision'],
                    run_id=run['id'], path=item['source_path'], line=item['line'],
                    mechanism=item.get('mechanism', '')[:400],
                    previous_recommendation=(result.get('review') or {}).get('decision'),
                    scope='Historical source inspection only')
    return [record for _, record in sorted(candidates.values(), key=lambda pair: -pair[0])[:4]]
