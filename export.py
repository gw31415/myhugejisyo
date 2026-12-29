# SPDX-License-Identifier: GPL-3.0-only
import itertools
import json
import re
import shutil
import unicodedata
import zipfile
from collections import Counter
from pathlib import Path

from ranking import (
    ari_candidates,
    click_counts,
    join_costs,
    nasi_candidates,
    okuri_base,
    ranking_costs,
    ranking_ids,
)
from readers import CONCAT, GENERATED, OKURI_KEY, katakana, skk_key
from sources import CACHE, DB, digest, write_json
from store import selection


def write_export(output, records, sources, selected, transformation, extra=None, *, cache=CACHE):
    """Write TAB-separated records atomically, then the manifest and upstream notices."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + '.tmp')
    count = 0
    with tmp.open('w', encoding='utf-8', newline='') as f:
        for record in records:
            f.write('\t'.join(record) + '\n')
            count += 1
    if not count:
        tmp.unlink(missing_ok=True)
        raise ValueError('No pairs selected')
    tmp.replace(output)
    manifest = dict(pairs=count, sha256=digest(output), sources=[s for s in sources if s['id'] in selected],
                    transformation=transformation, **(extra or {}))
    write_json(str(output) + '.manifest.json', manifest)
    notices = output.parent / (output.name + '.notices')
    notices.mkdir(exist_ok=True)
    for source in manifest['sources']:
        folder = notices / source['id']
        folder.mkdir(exist_ok=True)
        for notice in source['notice_files']:
            path = cache / source['id'] / notice['file']
            if digest(path) != notice['sha256']:
                raise ValueError(f'Notice checksum mismatch: {path}')
            shutil.copy2(path, folder / notice['file'])
        if source['format'] == 'skk':
            with (cache / source['id'] / 'source').open(encoding=source['encoding']) as f:
                header = []
                for line in f:
                    if not line.startswith(';'):
                        break
                    header.append(line)
            (folder / 'source-header.txt').write_text(''.join(header))
        if source['format'] == 'jmed':
            with zipfile.ZipFile(cache / source['id'] / 'source') as z:
                for name in z.namelist():
                    if name.endswith('README.pdf'):
                        (folder / 'README.pdf').write_bytes(z.read(name))
    print(f'exported {count:,} pairs: {output}', flush=True)
    return manifest


def export(ids, output, *, db=DB, write_export=write_export):
    """RustMigemo input: reading TAB surface, okuri-nasi entries not restricted to SKK."""
    con, sources, selected, where = selection(ids, db)
    query = ('SELECT reading,surface FROM entries' + where + " AND kind='nasi' AND scope IN ('all','migemo')"
             ' GROUP BY reading,surface ORDER BY reading,surface')
    try:
        return write_export(output, con.execute(query, selected), sources, selected,
                            'NFKC/lowercase/hiragana readings; Japanese separator punctuation removed from search keys (original readings in SQLite); original surfaces; duplicate reading/surface pairs merged; see import-report.json for exclusions')
    finally:
        con.close()


def export_skk_tsv(ids, output, *, db=DB, write_export=write_export):
    """SKK input: kind TAB key TAB surface, already in final SKK line and candidate order."""
    con, sources, selected, where = selection(ids, db)
    # okuri-ari: keys descending; upstream candidates by source (skk-l, then catalog order), then rank in source;
    # rule-generated candidates after them by estimated cost of their dictionary form.
    order = {id: (id != 'skk-l', i) for i, (id,) in enumerate(con.execute('SELECT id FROM sources ORDER BY rowid'))}
    ari = {}
    for row in con.execute('SELECT reading,surface,source,rank,cost,pri,inf,confidence,pos FROM entries' + where
                           + " AND kind='ari' AND scope IN ('all','skk') ORDER BY reading,surface,source", selected):
        ari.setdefault(row[0], []).append(row[1:-1] + (okuri_base(row[-1]) if row[-2] == GENERATED else None,))
    mozc, ranking = None, ranking_ids(sources, selected)
    if ranking:
        lookup = ('SELECT min(cost) FROM costs WHERE reading=? AND surface=? AND source IN (' + ','.join('?' * len(ranking)) + ')')
        bases = sorted({row[-1] for rows in ari.values() for row in rows if row[-1]})
        mozc = {base: con.execute(lookup, (*base, *ranking)).fetchone()[0] for base in bases}
    # Candidate origins for the manifest: upstream SKK sources, or generated only (by Sudachi, JMdict or both).
    origin = Counter()
    for rows in ari.values():
        kinds = {}
        for surface, source, *_, confidence, _ in rows:
            kinds.setdefault(surface, set()).add('skk' if confidence != GENERATED else source.split('-')[0])
        origin['keys'] += 1
        origin['keys_with_upstream'] += any('skk' in k for k in kinds.values())
        for k in kinds.values():
            origin['candidates_' + ('skk' if 'skk' in k else '+'.join(sorted(k)))] += 1
    ari = {key: ari_candidates(key, rows, order, mozc) for key, rows in ari.items()}
    # okuri-nasi: keys ascending, streamed in primary-key order one key at a time.
    skk_sources = {s['id'] for s in sources if s.get('format') == 'skk'}
    query = ('SELECT reading,surface,source,rank,cost,pri,original_reading,inf FROM entries' + where
             + " AND kind='nasi' AND scope IN ('all','skk') ORDER BY reading,surface,source")
    groups = itertools.groupby(con.execute(query, selected), key=lambda row: row[0])
    # A second cursor streams Mozc costs alongside; candidates still come only from entries.
    clicks, elsewhere = click_counts(con, sources, selected)
    nasi = (('nasi', key, surface) for key, rows, mozc in join_costs(groups, ranking_costs(con, sources, selected))
            for surface in nasi_candidates(key, (row[1:] for row in rows), skk_sources, mozc, clicks, elsewhere))
    records = itertools.chain((('ari', key, surface) for key in sorted(ari, reverse=True) for surface in ari[key]), nasi)
    try:
        return write_export(output, records, sources, selected,
                            'kind (ari/nasi) TAB key TAB candidate in SKK output order; okuri-ari keys descending with upstream SKK candidates by source then source order, '
                            'then rule-generated ones (Sudachi inflected forms / JMdict conjugation tables split into stem+okuri letter) by the estimated cost of their dictionary form; '
                            'okuri-nasi keys ascending with skk-l candidates first in SKK-JISYO.L order, then by estimated cost (Mozc OSS cost when selected and present, '
                            'else sudachi-small cost/JMdict priority, else the Wikipedia Clickstream clicks of an article titled like the candidate when selected, before the source default '
                            'and no such signal or skk-l candidate gives that surface another reading, '
                            'else source defaults; JMdict irregular/rare/outdated-only forms after source defaults; JMdict search-only forms excluded); '
                            'Mozc and Clickstream rank only and add no candidates; normalization as the RustMigemo TSV', dict(okuri_ari=dict(sorted(origin.items()))))
    finally:
        con.close()


# skkeleton's Deno KV source stores one entry per value and a value holds at most 64 KiB (UTF-16 in V8's serialization),
# and one oversized entry aborts its whole import; candidates past this many characters of a key are dropped (lowest ranked).
SKK_ENTRY_CHARS = 30000


def joins_previous(char):
    """Characters that form one grapheme cluster with the character before them: combining marks, emoji skin-tone
    modifiers, joiners, halfwidth (han)dakuten and tag characters. A candidate starting with one fuses with the '/' before
    it for readers that split on user-perceived characters (macSKK is written in Swift), which then reject the line."""
    code = ord(char)
    return (unicodedata.category(char) in ('Mn', 'Me', 'Mc') or 0x1F3FB <= code <= 0x1F3FF or char in '\u200c\u200d\uff9e\uff9f'
            or 0xE0020 <= code <= 0xE007F)


# SKK keys spelled in hiragana (and the long vowel mark) only, the keys whose kana spellings SKK types without conversion.
KANA_KEY = re.compile('[ぁ-ゖー]+')
# Characters a plain candidate cannot hold.
UNSAFE_CANDIDATE = re.compile(r'[/;\[\]]')


def is_kana_spelling(kind, key, value):
    """Candidates that are the key itself in hiragana, or (okuri-nasi) the key turned into katakana character by character
    (こーひー -> コーヒー). SKK enters both without the dictionary: confirm the hiragana, or q for katakana. Spellings that differ
    from the key (ばいおりん -> ヴァイオリン, small kana or long vowels), kanji and hiragana-katakana mixes (あんパン) stay.
    Okuri-ari: only a hiragana stem (あるk -> ある) gives the plain kana word; a katakana stem with hiragana okurigana
    (ばずr -> バズ + る) is a mix SKK cannot type in one mode, so it stays."""
    stem = key[:-1] if kind == 'ari' else key
    if len(value) != len(stem):
        return False
    if value == stem:
        return bool(KANA_KEY.fullmatch(stem))
    return (kind == 'nasi' and value == katakana(stem)
            and bool(KANA_KEY.fullmatch(stem)))


def export_skk(tsv, output, release_headers=(), *, limit=SKK_ENTRY_CHARS):
    """UTF-8 SKK dictionary from export_skk_tsv order; plain candidates only."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + '.tmp')
    stats = Counter()
    previous = None
    candidates = {}
    size = 0
    # Keys end at the first space, so '/', '[' and '#' are fine in them (SKK-JISYO.L has '/', '[[' and the numeric '#ばん').
    def valid_key(kind, key):
        return skk_key(key) and bool(OKURI_KEY.search(key)) == (kind == 'ari')
    # '#' in a candidate is a number field (#1) of a numeric entry, so it is kept only under a key with '#'.
    def valid_candidate(numeric, value):
        return (value and (numeric or '#' not in value) and not joins_previous(value[0])
                and (CONCAT.fullmatch(value) or not UNSAFE_CANDIDATE.search(value) and not value.startswith('(')))
    try:
        with open(tsv, encoding='utf-8') as source, tmp.open('w', encoding='utf-8', newline='\n') as dest:
            dest.write(';; -*- mode: fundamental; coding: utf-8 -*-\n'
                       ';; myhugejisyo: generated supplementary dictionary; see accompanying notices.\n'
                       + ''.join(';; ' + line + '\n' for line in release_headers)
                       + ';; okuri-ari entries.\n')
            def flush():
                if candidates:
                    dest.write(previous[1] + ' /' + '/'.join(candidates) + '/\n')
                    stats[previous[0] + '_readings'] += 1
            for line in source:
                kind, key, value = line.rstrip('\n').split('\t')
                stats['input_pairs'] += 1
                if (kind, key) != previous:
                    # okuri-ari keys descend, then okuri-nasi keys ascend (standard SKK layout).
                    if kind not in ('ari', 'nasi') or previous and (
                            (previous[0], kind) == ('nasi', 'ari') or kind == previous[0] and (key > previous[1]) == (kind == 'ari')):
                        raise ValueError('SKK input TSV must be in SKK output order')
                    flush()
                    if kind == 'nasi' and (not previous or previous[0] == 'ari'):
                        dest.write(';; okuri-nasi entries.\n')
                    candidates = {}
                    size = len(key)
                    previous = kind, key
                    usable, numeric = valid_key(kind, key), '#' in key
                if not usable:
                    stats['unsupported_key_pairs'] += 1
                elif not valid_candidate(numeric, value):
                    stats['unsafe_candidate_pairs'] += 1
                elif is_kana_spelling(kind, key, value):
                    stats['kana_spelling_pairs'] += 1
                elif value in candidates:
                    stats['duplicate_pairs'] += 1
                elif size + len(value) + 1 > limit:
                    stats['overlong_entry_pairs'] += 1
                else:
                    size += len(value) + 1
                    candidates[value] = None
                    stats[kind + '_pairs'] += 1
            flush()
            if not previous or previous[0] == 'ari':
                dest.write(';; okuri-nasi entries.\n')
        stats['pairs'] = stats['ari_pairs'] + stats['nasi_pairs']
        stats['readings'] = stats['ari_readings'] + stats['nasi_readings']
        if not stats['pairs']:
            raise ValueError('SKK export contains no candidates')
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(output)
    manifest = json.loads(Path(str(tsv) + '.manifest.json').read_text())
    manifest.update(format='SKK UTF-8 supplement with okuri-ari and okuri-nasi sections', skk=dict(stats),
                    sha256=digest(output), candidate_order='okuri-ari: upstream SKK candidates first (skk-l in SKK-JISYO.L order, then other SKK sources in catalog '
                                    'order, each in source order), then rule-generated candidates (stem+okuri letter split from Sudachi inflected forms '
                                    'or JMdict conjugation tables; no generative AI) by the okuri-nasi cost of their dictionary form; okuri-nasi: as in the input TSV '
                                    '(jisyo.py: skk-l first in SKK-JISYO.L order, then ascending estimated cost on the sudachi-small scale: '
                                    'Mozc OSS word cost (ranking-only source, quantile-mapped) when selected and present, otherwise sudachi-small cost '
                                    'or JMdict priority tags (+ a shift when missing from a selected Mozc); without those, the monthly Wikipedia Clickstream clicks '
                                    '(ranking-only source, CC0) of the article titled exactly like the candidate, quantile-mapped and shifted like the other '
                                    'signals, when that comes before the per-source default and the surface has no such signal or skk-l candidate under '
                                    'another reading; then per-source defaults; JMdict forms tagged only '
                                    'irregular/rare/outdated after the defaults; katakana spellings of the key without JMdict/Mozc evidence after other words, '
                                    'ASCII after those); not measured usage frequency; use after personal/base SKK dictionaries',
                    exclusions='unrepresentable plain SKK keys/candidates omitted; no Lisp expressions emitted; JMdict search-only forms (sK/sk) omitted; '
                               'candidates equal to their key in hiragana, or in katakana character by character, omitted (okuri-ari: hiragana stems '
                               'only), as SKK types them without conversion; kana spellings differing from the key and kana mixes kept')
    write_json(str(output) + '.manifest.json', manifest)
    print(f"exported SKK: {dict(stats)}", flush=True)
    return manifest
