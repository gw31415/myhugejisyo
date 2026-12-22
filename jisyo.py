#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Collect versioned public lexicons and export RustMigemo dictionaries (stdlib only)."""
import argparse
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import export as outputs
import readers
import sources as upstream
import store
from export import SKK_ENTRY_CHARS
from ranking import (
    CLICK_KNOTS,
    DEFAULT_COST,
    MOZC_ABSENT_SHIFT,
    MOZC_KNOTS,
    NF_COST,
    OTHER_COST,
    PRI_COST,
    ari_candidates,
    candidate_order,
    candidate_rows,
    click_cost,
    click_counts,
    irregular,
    join_costs,
    mozc_cost,
    nasi_candidates,
    pri_cost,
    ranking_costs,
    signal_cost,
)
from readers import (
    GENERATED,
    NS,
    OKURI_EXCLUDED,
    Entry,
    jmdict_okuri,
    normalize,
    okuri_keys,
    okuri_split,
    parse_jmdict,
    parse_skk,
    search_key,
    supported,
    unescape_sudachi,
    xlsx_rows,
)
from sources import (
    CACHE,
    DB,
    LOCK,
    RETRY_WAITS,
    ROOT,
    catalog,
    clickstream_month,
    digest,
    request,
    write_json,
)
from store import RANKING_FORMATS

__all__ = [
    'CACHE',
    'CLICK_KNOTS',
    'DB',
    'DEFAULT_COST',
    'GENERATED',
    'LOCK',
    'MOZC_ABSENT_SHIFT',
    'MOZC_KNOTS',
    'NF_COST',
    'NS',
    'OKURI_EXCLUDED',
    'OTHER_COST',
    'PRI_COST',
    'RANKING_FORMATS',
    'RETRY_WAITS',
    'ROOT',
    'SKK_ENTRY_CHARS',
    'Entry',
    'ari_candidates',
    'candidate_order',
    'candidate_rows',
    'catalog',
    'click_cost',
    'click_counts',
    'clickstream_month',
    'digest',
    'download',
    'export',
    'export_skk',
    'export_skk_tsv',
    'ingest',
    'irregular',
    'jmdict_okuri',
    'join_costs',
    'main',
    'mozc_cost',
    'nasi_candidates',
    'normalize',
    'okuri_keys',
    'okuri_split',
    'parse_jmdict',
    'parse_skk',
    'pri_cost',
    'ranking_costs',
    'request',
    'rows',
    'search_key',
    'signal_cost',
    'supported',
    'time',
    'unescape_sudachi',
    'write_export',
    'write_json',
    'xlsx_rows',
]


# Resolve overrides at call time for scripts and tests that configure jisyo directly.
def download(source, refresh=False):
    return upstream.download_or_release_copy(source, refresh, cache=CACHE, request=request)


def rows(source, stats):
    return readers.rows(source, stats, cache=CACHE, excluded=OKURI_EXCLUDED)


def ingest(sources):
    return store.ingest(sources, db=DB, root=ROOT, rows=rows)


def write_export(output, records, sources, selected, transformation, extra=None):
    return outputs.write_export(output, records, sources, selected, transformation, extra, cache=CACHE)


def export(ids, output):
    return outputs.export(ids, output, db=DB, write_export=write_export)


def export_skk_tsv(ids, output):
    return outputs.export_skk_tsv(ids, output, db=DB, write_export=write_export)


def export_skk(tsv, output, release_headers=()):
    return outputs.export_skk(tsv, output, release_headers, limit=SKK_ENTRY_CHARS)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    fetch = sub.add_parser('fetch', help='Download official sources, record versions and SHA-256')
    fetch.add_argument('--update', action='store_true', help='Resolve current upstream releases and replace lock')
    sub.add_parser('ingest', help='Rebuild source-aware SQLite master')
    exp = sub.add_parser('export', help='Export normalized UTF-8 reading TAB surface pairs')
    exp.add_argument('--sources', nargs='+', help='Source IDs, omitted = all')
    exp.add_argument('--output', default=str(ROOT / 'dist/all.tsv'))
    build = sub.add_parser('build', help='Export and build RustMigemo compact dictionary')
    build.add_argument('--sources', nargs='+')
    build.add_argument('--output', default=str(ROOT / 'dist/migemo-compact-dict'))
    skk = sub.add_parser('skk', help='Export the SKK input TSV and UTF-8 SKK supplementary dictionary')
    skk.add_argument('--sources', nargs='+')
    skk.add_argument('--output', default=str(ROOT / 'dist/SKK-JISYO.myhugejisyo.utf8'))
    sub.add_parser('list', help='List locked sources')
    args = p.parse_args()
    if args.command == 'fetch':
        sources = catalog() if args.update or not LOCK.exists() else json.loads(LOCK.read_text())['sources']
        with ThreadPoolExecutor(max_workers=4) as executor:
            sources = list(executor.map(lambda source: download(source, refresh=args.update), sources))
        write_json(LOCK, dict(schema_version=1, sources=sources))
        return
    sources = json.loads(LOCK.read_text())['sources']
    if args.command == 'ingest':
        ingest(sources)
    elif args.command == 'list':
        for s in sources:
            print(s['id'], s['version'], s['license'], sep='\t')
    elif args.command == 'export':
        export(args.sources, args.output)
    elif args.command == 'skk':
        tsv = args.output + '.skk.tsv'
        export_skk_tsv(args.sources, tsv)
        export_skk(tsv, args.output)
    elif args.command == 'build':
        tsv = args.output + '.tsv'
        export(args.sources, tsv)
        subprocess.run(['cargo', 'run', '--release', '--locked', '--', 'build', tsv, args.output], cwd=ROOT, check=True)
        manifest = json.loads(Path(tsv + '.manifest.json').read_text())
        manifest.update(binary_sha256=digest(args.output), binary_bytes=Path(args.output).stat().st_size,
                        builder_revision='121101dfcfd9465c998ba53fabe43773b14bf868', verification='all exported pairs round-tripped through CompactDictionary.search')
        write_json(args.output + '.manifest.json', manifest)

if __name__ == '__main__':
    main()
