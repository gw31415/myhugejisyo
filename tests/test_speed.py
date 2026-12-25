# SPDX-License-Identifier: GPL-3.0-only
"""The faster paths give what the straightforward ones do."""
import io
import json
import os
import sqlite3
import tempfile
import unicodedata
import unittest
from contextlib import closing, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch

import jisyo
import parallel
import readers
import store


def fail(message):
    raise ValueError(message)


class CharacterTests(unittest.TestCase):
    def test_same_as_per_character_definitions_for_every_code_point(self):
        for code in range(0x110000):
            c = chr(code)
            expected = (' ' <= c <= '~' or 'ぁ' <= c <= 'ゖ' or c == 'ー',
                        c != ';' and not (c.isspace() or unicodedata.category(c) in ('Cc', 'Cs')),
                        chr(code - 0x60) if 'ァ' <= c <= 'ヶ' else c, chr(code + 0x60) if 'ぁ' <= c <= 'ゖ' else c,
                        unicodedata.category(c) in ('Cc', 'Cs'))
            actual = (readers.supported(c), readers.skk_key(c), readers.hiragana(c), readers.katakana(c),
                      bool(store.INVALID_SURFACE.search(c)))
            if actual != expected:
                self.fail(f'U+{code:04X}: {actual} != {expected}')

    def test_normalize(self):
        for text in [' ｱｲｳﾞヴヵヶヷヺ・ー ', 'ＡＢＣ　ａｂｃ１２３', 'ぁゖァヶヽヾ㌔㍿①', 'MiXed İ ﬁ']:
            folded = unicodedata.normalize('NFKC', text.strip()).lower()
            self.assertEqual(readers.normalize(text), ''.join(chr(ord(c) - 0x60) if 'ァ' <= c <= 'ヶ' else c for c in folded))


class ParallelTests(unittest.TestCase):
    def test_results_in_call_order_and_first_exception(self):
        self.assertEqual(parallel.run([(divmod, 7, 2), (len, 'abc'), (max, 1, 5)], workers=2), [(3, 1), 3, 5])
        with self.assertRaisesRegex(ValueError, 'broken'):
            parallel.run([(len, ''), (fail, 'broken'), (len, 'a')], workers=2)


class ShardTests(unittest.TestCase):
    def test_sharded_ingest_matches_direct(self):
        texts = {'skk-l': ('skk', ';; okuri-ari entries.\nかk /書/描/\n;; okuri-nasi entries.\nGHQ /総司令部/\nけんさく /検索/研削/検索/\n'),
                 'mozc-00': ('mozc', 'けんさく\t1\t1\t900\t検索\nけんさく\t2\t2\t500\t検索\n'),
                 'clickstream': ('clickstream', None),
                 'other': ('skk', 'けんさく /献策/検索/\nあ /亜/\n')}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            lock = []
            for id, (format, text) in texts.items():
                path = root/'raw'/id/'source'
                path.parent.mkdir(parents=True)
                if text is None:
                    import gzip
                    path.write_bytes(gzip.compress('a\t検索\tlink\t10\nb\t検索\tother\t20\n'.encode()))
                else:
                    path.write_text(text)
                lock.append(dict(id=id, format=format, encoding='utf-8', sha256=jisyo.digest(path), bytes=path.stat().st_size))
            results = []
            for name, limit in [('direct', store.SHARD_BYTES), ('sharded', 0)]:
                with patch.object(store, 'SHARD_BYTES', limit), patch.object(os, 'cpu_count', return_value=3), \
                        redirect_stdout(io.StringIO()):
                    store.ingest(lock, db=root/name/'db.sqlite', root=root/name, rows=partial(readers.rows, cache=root/'raw'))
                with closing(sqlite3.connect(root/name/'db.sqlite')) as db:
                    tables = [db.execute(f'SELECT * FROM {table} ORDER BY {key}').fetchall() for table, key in store.PRIMARY_KEYS.items()]
                    tables.append(db.execute('SELECT * FROM sources ORDER BY rowid').fetchall())
                report = (root/name/'data/import-report.json').read_text()
                results.append((tables, report))
                self.assertEqual(sorted(p.name for p in (root/name).iterdir()), ['data', 'db.sqlite'])
            self.assertEqual(results[0], results[1])
            self.assertEqual(list(json.loads(results[1][1])), [*texts, 'totals'])


if __name__ == '__main__':
    unittest.main()
