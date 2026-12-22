# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import re
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing
from operator import itemgetter
from pathlib import Path
from collections.abc import Iterable

import parallel
from readers import GENERATED, READING_SEPARATORS, normalize, rows, skk_key, supported
from sources import DB, ROOT, write_json

# Formats that only rank candidates, never in entries/exports as vocabulary: Mozc costs per reading/surface (costs table),
# Wikipedia Clickstream clicks per article title (clicks table; no readings).
RANKING_FORMATS = {'mozc', 'clickstream'}


# Repeated keys within a source keep the first rank/pos/reading, the lowest cost and the widest scope; JMdict form tags
# (inf) keep only the tags every occurrence has, so a pair is demoted only if all its JMdict rows are irregular.
INSERT_ENTRY = '''INSERT INTO entries(reading,surface,source,kind,scope,rank,cost,pri,pos,original_reading,inf,confidence)
  VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
  ON CONFLICT(reading,surface,source,kind) DO UPDATE SET rank=min(rank,excluded.rank),
    scope=CASE WHEN scope=excluded.scope THEN scope ELSE 'all' END,
    cost=coalesce(min(cost,excluded.cost),cost,excluded.cost), pri=coalesce(pri,excluded.pri),
    inf=common_tags(inf,excluded.inf)'''
PRIMARY_KEYS = {'entries': 'reading,surface,source,kind', 'costs': 'reading,surface,source', 'clicks': 'surface,source'}
INVALID_SURFACE = re.compile(r'[\x00-\x1f\x7f-\x9f\ud800-\udfff]')
# Sources larger than this in total are imported by parallel workers into one file each, divided by estimated cost per byte.
SHARD_BYTES = 32 * 1024 * 1024
SHARD_COSTS = {'jmdict': 4, 'clickstream': 0.4}


def connect(path):
    """A new database with the schema of the master, for a file that replaces the old one only when complete."""
    con = sqlite3.connect(path)
    con.create_function('common_tags', 2, lambda a, b: a and b and '|'.join(sorted(set(a.split('|')) & set(b.split('|')))) or None,
                        deterministic=True)
    con.executescript('''
      PRAGMA journal_mode=OFF;
      PRAGMA synchronous=OFF;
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
    return con


def import_source(con, source, rows):
    """Import and commit one source; returns its stats."""
    started = time.monotonic()
    stats = Counter()
    id, format = source['id'], source.get('format')
    ranking, titles = format in RANKING_FORMATS, format == 'clickstream'
    table = 'clicks' if titles else 'costs' if ranking else 'entries'
    # Ranking-only sources are reduced in memory and inserted once: the lowest cost per normalized reading/surface (Mozc,
    # e.g. over its POS ids), clicks summed per article title (Clickstream).
    totals, batch = {}, []

    def insert_batch():
        # In primary-key order for the B-tree; the sort is stable, so rows of one key keep their order for ON CONFLICT.
        batch.sort(key=itemgetter(0, 1, 2, 3))
        con.executemany(INSERT_ENTRY, batch)
        batch.clear()

    for rank, (reading, surface, pos, kind, scope, cost, pri, inf, confidence) in enumerate(rows(source, stats)):
        stats['parsed_pairs'] += 1
        if not titles:
            original_reading = reading
            normalized = normalize(reading)
            reading = normalized.translate(READING_SEPARATORS)
            if reading != normalized:
                stats['separator_joined_pairs'] += 1
            # SKK keys are looked up as typed (GHQ, Knuth, 「, ぐるーう゛かん): keep the key verbatim for SKK output
            # besides the normalized search key, which may be unsupported (「 is a separator) or another key (ghq).
            if format == 'skk' and reading != original_reading and skk_key(original_reading):
                stats['skk_verbatim_key_pairs'] += 1
                batch.append((original_reading, surface, id, kind, 'skk', rank, cost, pri, pos, original_reading, inf, confidence))
            if reading == '*' and format != 'skk' or not supported(reading):
                stats['unsupported_reading'] += 1
                continue
        if not surface or surface == '*' or INVALID_SURFACE.search(surface):
            stats['invalid_surface'] += 1
            continue
        if titles:
            totals[surface] = totals.get(surface, 0) + cost
        elif ranking:
            key = reading, surface
            totals[key] = min(totals.get(key, cost), cost)
        else:
            batch.append((reading, surface, id, kind, scope, rank, cost, pri, pos, original_reading, inf, confidence))
            if len(batch) >= 100000:
                insert_batch()
    if titles:
        con.executemany('INSERT INTO clicks VALUES (?,?,?)', ((surface, id, n) for surface, n in sorted(totals.items())))
    elif ranking:
        con.executemany('INSERT INTO costs VALUES (?,?,?,?)', ((*key, id, cost) for key, cost in sorted(totals.items())))
    else:
        insert_batch()
    stats['unique_source_pairs'] = con.execute(f'SELECT COUNT(*) FROM {table} WHERE source=?', (id,)).fetchone()[0]
    generated = con.execute('SELECT COUNT(*) FROM entries WHERE source=? AND confidence=?', (id, GENERATED)).fetchone()[0]
    if generated:
        stats['okuri_generated_unique_pairs'] = generated
    if not stats['unique_source_pairs']:
        raise ValueError(f"{id} produced no vocabulary")
    con.commit()
    print(f"imported {id}: {dict(stats)} {time.monotonic() - started:.1f}s", flush=True)
    return dict(stats)


def import_shard(path, sources, rows):
    """Worker: import some of the sources into a file of their own; returns {id: stats}."""
    with closing(connect(path)) as con:
        return {source['id']: import_source(con, source, rows) for source in sources}


def shard_plan(sources, count):
    """Sources divided into count lists, largest estimated cost first, each to the list with the least so far."""
    def cost(source):
        return source.get('bytes', 0) * SHARD_COSTS.get(source.get('format'), 1)
    shards = [[] for _ in range(count)]
    for source in sorted(sources, key=cost, reverse=True):
        min(shards, key=lambda shard: sum(map(cost, shard))).append(source)
    return shards


def insert_source(con, source):
    con.execute('INSERT INTO sources VALUES (?,?)', (source['id'], json.dumps(source, ensure_ascii=False)))


def import_sharded(con, sources, rows, count, parent):
    """Import through count worker files in parent, then copy them into con in primary-key order; returns {id: stats}."""
    with tempfile.TemporaryDirectory(prefix='shards-', dir=parent) as temp:
        paths = [Path(temp) / f'{i}.sqlite' for i in range(count)]
        stats = {}
        for result in parallel.run([(import_shard, path, shard, rows) for path, shard in zip(paths, shard_plan(sources, count))]):
            stats.update(result)
        for i, path in enumerate(paths):
            con.execute(f'ATTACH DATABASE ? AS s{i}', (str(path),))
        # The rowid order of sources is the catalog order that ranks upstream okuri-ari candidates.
        for source in sources:
            insert_source(con, source)
        for table, key in PRIMARY_KEYS.items():
            con.execute(f'INSERT INTO {table} ' + ' UNION ALL '.join(f'SELECT * FROM s{i}.{table}' for i in range(count))
                        + f' ORDER BY {key}')
        con.commit()
        for i in range(count):
            con.execute(f'DETACH DATABASE s{i}')
    return stats


def ingest(sources, *, db=DB, root=ROOT, rows=rows):
    db.parent.mkdir(parents=True, exist_ok=True)
    tmp = db.with_suffix('.tmp')
    tmp.unlink(missing_ok=True)
    con = connect(tmp)
    try:
        count = min(parallel.MAX_WORKERS, os.cpu_count() or 1, len(sources))
        if count > 1 and sum(source.get('bytes', 0) for source in sources) > SHARD_BYTES:
            stats = import_sharded(con, sources, rows, count, db.parent)
            report = {source['id']: stats[source['id']] for source in sources}
        else:
            report = {}
            for source in sources:
                insert_source(con, source)
                report[source['id']] = import_source(con, source, rows)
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


def selection(ids: Iterable[str] | None, db=DB):
    if not db.exists():
        raise ValueError('Run ingest first')
    con = sqlite3.connect(db.absolute().as_uri() + '?mode=ro', uri=True)
    sources = [json.loads(row[0]) for row in con.execute('SELECT metadata FROM sources ORDER BY id')]
    selected = set(ids) if ids else {s['id'] for s in sources}
    unknown = selected - {s['id'] for s in sources}
    if unknown:
        con.close()
        raise ValueError(f'Unknown source IDs: {sorted(unknown)}')
    return con, sources, sorted(selected), ' WHERE source IN (' + ','.join('?' for _ in selected) + ')'
