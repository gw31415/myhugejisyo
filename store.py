# SPDX-License-Identifier: GPL-3.0-only
import json
import sqlite3
import unicodedata
from collections import Counter

from readers import GENERATED, normalize, rows, search_key, skk_key, supported
from sources import DB, ROOT, write_json

# Formats that only rank candidates, never in entries/exports as vocabulary: Mozc costs per reading/surface (costs table),
# Wikipedia Clickstream clicks per article title (clicks table; no readings).
RANKING_FORMATS = {'mozc', 'clickstream'}


def ingest(sources, *, db=DB, root=ROOT, rows=rows):
    db.parent.mkdir(parents=True, exist_ok=True)
    tmp = db.with_suffix('.tmp')
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.create_function('common_tags', 2, lambda a, b: a and b and '|'.join(sorted(set(a.split('|')) & set(b.split('|')))) or None,
                        deterministic=True)
    con.executescript('''
      PRAGMA journal_mode=OFF;
      PRAGMA cache_size=-131072;
      CREATE TABLE sources(id TEXT PRIMARY KEY, metadata TEXT NOT NULL);
      CREATE TABLE entries(reading TEXT, surface TEXT, source TEXT, kind TEXT NOT NULL CHECK(kind IN ('nasi','ari')),
        scope TEXT NOT NULL CHECK(scope IN ('all','skk','migemo')), rank INTEGER NOT NULL, cost INTEGER, pri TEXT,
        pos TEXT, original_reading TEXT, confidence TEXT NOT NULL DEFAULT 'upstream-provided', inf TEXT,
        PRIMARY KEY(reading,surface,source,kind)) WITHOUT ROWID;
      CREATE TABLE costs(reading TEXT, surface TEXT, source TEXT, cost INTEGER NOT NULL,
        PRIMARY KEY(reading,surface,source)) WITHOUT ROWID;
      CREATE TABLE clicks(surface TEXT, source TEXT, clicks INTEGER NOT NULL, PRIMARY KEY(surface,source)) WITHOUT ROWID;
    ''')
    # Repeated keys within a source keep the first rank/pos/reading, the lowest cost and the widest scope; JMdict form tags
    # (inf) keep only the tags every occurrence has, so a pair is demoted only if all its JMdict rows are irregular.
    insert = '''INSERT INTO entries(reading,surface,source,kind,scope,rank,cost,pri,pos,original_reading,inf,confidence)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(reading,surface,source,kind) DO UPDATE SET rank=min(rank,excluded.rank),
        scope=CASE WHEN scope=excluded.scope THEN scope ELSE 'all' END,
        cost=coalesce(min(cost,excluded.cost),cost,excluded.cost), pri=coalesce(pri,excluded.pri),
        inf=common_tags(inf,excluded.inf)'''
    # Ranking-only sources (Mozc): lowest cost per normalized reading/surface, e.g. over Mozc's POS ids.
    insert_cost = '''INSERT INTO costs VALUES (?,?,?,?) ON CONFLICT(reading,surface,source) DO UPDATE SET cost=min(cost,excluded.cost)'''
    # Clickstream: clicks summed per article title.
    insert_clicks = '''INSERT INTO clicks VALUES (?,?,?) ON CONFLICT(surface,source) DO UPDATE SET clicks=clicks+excluded.clicks'''
    report = {}
    try:
        for source in sources:
            stats = Counter()
            con.execute('INSERT INTO sources VALUES (?,?)', (source['id'], json.dumps(source, ensure_ascii=False)))
            ranking, titles = source.get('format') in RANKING_FORMATS, source.get('format') == 'clickstream'
            table, statement = ('clicks', insert_clicks) if titles else ('costs', insert_cost) if ranking else ('entries', insert)
            batch = []
            for rank, (reading, surface, pos, kind, scope, cost, pri, inf, confidence) in enumerate(rows(source, stats)):
                stats['parsed_pairs'] += 1
                if not titles:
                    original_reading = reading
                    normalized = normalize(reading)
                    reading = search_key(reading)
                    if reading != normalized:
                        stats['separator_joined_pairs'] += 1
                    # SKK keys are looked up as typed (GHQ, Knuth, 「, ぐるーう゛かん): keep the key verbatim for SKK output
                    # besides the normalized search key, which may be unsupported (「 is a separator) or another key (ghq).
                    if source.get('format') == 'skk' and reading != original_reading and skk_key(original_reading):
                        stats['skk_verbatim_key_pairs'] += 1
                        batch.append((original_reading, surface, source['id'], kind, 'skk', rank, cost, pri, pos,
                                      original_reading, inf, confidence))
                    if reading == '*' and source.get('format') != 'skk' or not supported(reading):
                        stats['unsupported_reading'] += 1
                        continue
                if not surface or surface == '*' or any(unicodedata.category(c) in ('Cc', 'Cs') for c in surface):
                    stats['invalid_surface'] += 1
                    continue
                batch.append((surface, source['id'], cost) if titles else (reading, surface, source['id'], cost) if ranking else
                             (reading, surface, source['id'], kind, scope, rank, cost, pri, pos, original_reading, inf, confidence))
                if len(batch) >= 10000:
                    con.executemany(statement, batch)
                    batch.clear()
            con.executemany(statement, batch)
            stats['unique_source_pairs'] = con.execute(f'SELECT COUNT(*) FROM {table} WHERE source=?', (source['id'],)).fetchone()[0]
            generated = con.execute('SELECT COUNT(*) FROM entries WHERE source=? AND confidence=?', (source['id'], GENERATED)).fetchone()[0]
            if generated:
                stats['okuri_generated_unique_pairs'] = generated
            if not stats['unique_source_pairs']:
                raise ValueError(f"{source['id']} produced no vocabulary")
            report[source['id']] = dict(stats)
            con.commit()
            print(f"imported {source['id']}: {dict(stats)}", flush=True)
        report['totals'] = dict(readings=con.execute("SELECT COUNT(DISTINCT reading) FROM entries WHERE kind='nasi'").fetchone()[0],
                                pairs=con.execute("SELECT COUNT(*) FROM (SELECT reading,surface FROM entries WHERE kind='nasi' GROUP BY reading,surface)").fetchone()[0],
                                okuri_ari_pairs=con.execute("SELECT COUNT(*) FROM (SELECT reading,surface FROM entries WHERE kind='ari' GROUP BY reading,surface)").fetchone()[0],
                                okuri_ari_generated_only_pairs=con.execute("SELECT COUNT(*) FROM (SELECT reading,surface FROM entries WHERE kind='ari' "
                                                                           f"GROUP BY reading,surface HAVING max(confidence)='{GENERATED}')").fetchone()[0],
                                ranking_pairs=con.execute('SELECT COUNT(*) FROM (SELECT reading,surface FROM costs GROUP BY reading,surface)').fetchone()[0],
                                ranking_titles=con.execute('SELECT COUNT(DISTINCT surface) FROM clicks').fetchone()[0])
        con.close()
        tmp.replace(db)
        write_json(root / 'data/import-report.json', report)
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise


def selection(ids, db=DB):
    if not db.exists():
        raise ValueError('Run ingest first')
    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    sources = [json.loads(row[0]) for row in con.execute('SELECT metadata FROM sources ORDER BY id')]
    selected = set(ids) if ids else {s['id'] for s in sources}
    unknown = selected - {s['id'] for s in sources}
    if unknown:
        con.close()
        raise ValueError(f'Unknown source IDs: {sorted(unknown)}')
    return con, sources, sorted(selected), ' WHERE source IN (' + ','.join('?' for _ in selected) + ')'
