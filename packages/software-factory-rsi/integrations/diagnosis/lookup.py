"""Search the curated inference corpus and caller-selected RSI memory using SQLite FTS5."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys


# Keep the column order and BM25 weights of the existing v1 corpus index.
SEARCH = ('title', 'symptom', 'finding', 'model', 'engine', 'hardware', 'quantization', 'workload', 'limitations')
METADATA = ('id', 'source_id', 'kind', 'locator', 'nodes', 'engine_revision', *SEARCH)
SOURCE = ('id', 'title', 'url', 'revision', 'capture', 'path', 'sha256', 'evidence_form')
STOP_WORDS = set('a an and are at by do does for from how in is it of on or the to what why with'.split())
LIMIT = 3


def bundled_index(db):
    # Only curated metadata goes into this transient index. The original captures stay with the corpus owner.
    db.executescript(f"""
        CREATE TABLE records ({', '.join(METADATA)}, PRIMARY KEY(id));
        CREATE TABLE sources ({', '.join(SOURCE)}, PRIMARY KEY(id));
        CREATE TABLE supporting_sources (record_id, source_id);
        CREATE TABLE measurements (record_id, ordinal, metric, value, unit);
        CREATE VIRTUAL TABLE record_search USING fts5({', '.join(SEARCH)}, content='records', tokenize='unicode61');
    """)
    for name in ('comparisons', 'muse', 'platform', 'runs'):
        path = Path(__file__).with_name('data') / (name + '.json')
        manifest = json.loads(path.read_text(encoding='utf-8-sig'))
        for table, columns in [('sources', SOURCE), ('records', METADATA)]:
            placeholders = ','.join('?' for _ in columns)
            db.executemany(f'INSERT INTO {table} VALUES ({placeholders})',
                           (tuple(row.get(k) for k in columns) for row in manifest[table]))
        for record in manifest['records']:
            db.executemany('INSERT INTO measurements VALUES (?,?,?,?,?)',
                           ((record['id'], i, m['metric'], m['value'], m['unit'])
                            for i, m in enumerate(record.get('measurements', []))))
            db.executemany('INSERT INTO supporting_sources VALUES (?,?)',
                           ((record['id'], sid) for sid in record.get('supporting_sources', [])))
    db.execute("INSERT INTO record_search(record_search) VALUES('rebuild')")


def search_expression(text):
    tokens = dict.fromkeys(t for t in re.findall(r'[^\W_]+', text.lower()) if t not in STOP_WORDS)
    return ' OR '.join(f'"{t}"' for t in tokens)


def ranked_records(db, expression, title_focus):
    if not expression:
        return []
    rows = db.execute(f"""
        SELECT {', '.join('r.' + k for k in METADATA)} FROM record_search JOIN records r ON r.rowid=record_search.rowid
        WHERE record_search MATCH ?
        ORDER BY (r.rowid IN (SELECT rowid FROM record_search WHERE record_search MATCH ?)) DESC,
                 bm25(record_search,4,3,2,1,1,1,1,1,0.25), r.id LIMIT ?
    """, (expression, f'title : ({title_focus})', LIMIT))
    findings = []
    for row in rows:
        record = dict(row)
        source = db.execute(f"SELECT {', '.join(SOURCE)} FROM sources WHERE id=?", (row['source_id'],)).fetchone()
        if source is None:
            raise ValueError(f"Finding {row['id']} refers to a missing source")
        record['source'] = dict(source)
        record['supporting_sources'] = [dict(s) for s in db.execute(f"""
            SELECT {', '.join('s.' + k for k in SOURCE)} FROM sources s JOIN supporting_sources l ON s.id=l.source_id
            WHERE l.record_id=? ORDER BY s.id""", (row['id'],))]
        record['measurements'] = [dict(m) for m in db.execute("""
            SELECT metric, value, unit FROM measurements WHERE record_id=? ORDER BY ordinal""", (row['id'],))]
        findings.append(record)
    return findings


def search_memory(entries, expression):
    if not entries or not expression:
        return []
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('CREATE VIRTUAL TABLE memory USING fts5(title, finding, detail)')
        db.executemany('INSERT INTO memory(rowid,title,finding,detail) VALUES (?,?,?,?)',
                       ((i, e['title'], e['finding'], e['detail']) for i, e in enumerate(entries, 1)))
        rows = db.execute('SELECT rowid FROM memory WHERE memory MATCH ? ORDER BY bm25(memory,2,3,1),rowid LIMIT ?',
                          (expression, LIMIT))
        return [{k: v for k, v in entries[i - 1].items() if k != 'detail'} for (i,) in rows]


def lookup(request, corpus_path=None):
    query = request['query']
    expression = search_expression(query)
    database = Path(corpus_path).resolve().as_uri() + '?mode=ro' if corpus_path else ':memory:'
    with closing(sqlite3.connect(database, uri=bool(corpus_path))) as db:
        db.row_factory = sqlite3.Row
        if corpus_path:
            if db.execute('PRAGMA user_version').fetchone()[0] != 1:
                raise ValueError('Expected RSI inference corpus schema version 1')
        else:
            bundled_index(db)
            db.commit()
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        references = ranked_records(db, expression, search_expression(request['target_terms']) or expression)
    return dict(query=query, target_terms=request['target_terms'], limit_per_source=LIMIT,
                corpus=references, memory=search_memory(request['memory'], expression))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', help='Path to an independent v1 corpus.sqlite index')
    args = parser.parse_args()
    try:
        json.dump(lookup(json.load(sys.stdin), args.corpus), sys.stdout, allow_nan=False)
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f'Diagnosis lookup failed: {exc}')
