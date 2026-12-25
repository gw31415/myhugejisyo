# SPDX-License-Identifier: GPL-3.0-only
import csv
import gzip
import html
import io
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, namedtuple
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from sources import CACHE, digest

KATAKANA, KANA = re.compile('[ァ-ヺー・ヽヾ]+'), re.compile('[ぁ-ゖァ-ヺー・ゝゞヽヾ]+')
KANA_CHAR = re.compile('[ぁ-ゖァ-ヺーゝゞヽヾ]')
READING_SEPARATORS = str.maketrans('', '', '・、。「」【】')
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
# Per-row work of ingest and export: translate tables and precompiled patterns instead of per-character Python loops.
TO_HIRAGANA = {code: code - 0x60 for code in range(ord('ァ'), ord('ヶ') + 1)}
TO_KATAKANA = {code: code + 0x60 for code in range(ord('ぁ'), ord('ゖ') + 1)}
SUPPORTED = re.compile('[ -~ぁ-ゖー]+')
# Whitespace (\s matches what str.isspace accepts), Cc and Cs.
NOT_IN_SKK_KEY = re.compile(r'[\s\x00-\x1f\x7f-\x9f\ud800-\udfff]')
OKURI_KEY = re.compile('[ぁ-ゖー][a-z]$')
UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4}|\{[0-9a-fA-F]+\})')
STEM_READING, KANA_RUN = re.compile('[ぁ-ゖー]+'), re.compile('([ぁ-ゖァ-ヺーゝゞヽヾ]+)')
# kind: SKK okuri-nasi/okuri-ari; scope: all, skk-only or migemo-only; cost: Sudachi; pri: JMdict priority tags;
# inf: JMdict ke_inf/re_inf codes; confidence: 'rule-generated' for okuri-ari entries derived by OKURI rules below.
Entry = namedtuple('Entry', 'reading surface pos kind scope cost pri inf confidence',
                   defaults=('nasi', 'all', None, None, None, 'upstream-provided'))
GENERATED = 'rule-generated'
# JMdict form tags: search-only forms stay in RustMigemo only; irregular/rare/outdated forms are demoted in SKK order.
SEARCH_ONLY, IRREGULAR = {'sK', 'sk'}, {'iK', 'ik', 'oK', 'ok', 'rK', 'rk'}
# SKK okuri letter(s) of the first okurigana kana, as measured on SKK-JISYO.L (scripts/eval_okuri.py): L files っ under both
# t and c (かt/かc 買った) and じ under both j and z (かんj/かんz 感じる); small kana and ー cannot start okurigana.
OKURI_LETTERS = {kana: letters for row, letters in zip(
    ['あ', 'い', 'う', 'え', 'お', 'かきくけこ', 'がぎぐげご', 'さしすせそ', 'ざずぜぞ', 'じ', 'たちつてと', 'だぢづでど', 'なにぬねの',
     'はひふへほ', 'ばびぶべぼ', 'ぱぴぷぺぽ', 'まみむめも', 'やゆよ', 'らりるれろ', 'わゐゑを', 'ん', 'っ', 'ゔ'],
    'a i u e o k g s z jz t d n h b p m y r w n tc v'.split()) for kana in row}
# Sudachi 活用型 whose inflected rows yield okuri-ari entries (modern verbs and adjectives; classical 文語 types excluded).
SUDACHI_OKURI = re.compile('(五段|上一段|下一段)-.+行|サ行変格|カ行変格|形容詞')
# JMdict class -> (dictionary-form ending, replacements forming 未然/連用/終止/仮定/命令/意志 forms incl. 音便; a bare
# 一段/カ変 stem is followed by the auxiliaries た/て/な/ま/ら/よ). Classes not listed generate nothing.
JMDICT_OKURI = {
    'v5k': ('く', 'か き く け こ い'), 'v5k-s': ('く', 'か き く け こ っ'), 'v5g': ('ぐ', 'が ぎ ぐ げ ご い'),
    'v5s': ('す', 'さ し す せ そ'), 'v5t': ('つ', 'た ち つ て と っ'), 'v5n': ('ぬ', 'な に ぬ ね の ん'),
    'v5b': ('ぶ', 'ば び ぶ べ ぼ ん'), 'v5m': ('む', 'ま み む め も ん'), 'v5r': ('る', 'ら り る れ ろ っ ん'),
    'v5r-i': ('る', 'ら り る れ ろ っ'), 'v5aru': ('る', 'ら り る れ ろ っ い'), 'v5u': ('う', 'わ い う え お っ'),
    'v5u-s': ('う', 'わ い う え お'), 'v1': ('る', 'る れ ろ よ た て な ま ら'), 'v1-s': ('る', 'る れ ろ よ た て な ま ら'),
    'vz': ('ずる', 'ずる ずれ じ ぜ'), 'vs-s': ('する', 'さ し す せ'), 'vs-c': ('す', 'さ し す せ そ'),
    # 来る: the kanji also covers the stem vowel change く/き/こ.
    'vk': ('くる', 'くる くれ こい こよ きた きて こな きま こら'),
    # 高さ/高そう/高すぎ: L files the stem under s as well.
    'adj-i': ('い', 'い く かっ けれ き かろ さ'), 'adj-ix': ('い', 'い く かっ けれ き かろ さ'),
}
# Classes SKK-JISYO.L contradicts: the 95% Wilson upper bound of their precision on L keys is below 0.9
# (scripts/eval_okuri.py --all-classes): Sudachi サ行変格 0.83 (rare one-kanji 漢語 verbs 乖する, 箝する), 下一段-タ行 0.82,
# 上一段-ハ行 1/6; JMdict vs-c 0.71 (classical 会す, 嚇す).
OKURI_EXCLUDED = {'サ行変格', '下一段-タ行', '上一段-ハ行', 'vs-c'}


def normalize(reading: str):
    return unicodedata.normalize('NFKC', reading.strip()).lower().translate(TO_HIRAGANA)


def search_key(reading: str):
    return normalize(reading).translate(READING_SEPARATORS)


def supported(reading: str):
    return SUPPORTED.fullmatch(reading) is not None


# (concat "...") of string literals only: what SKK dictionaries write for text with '/' or ';' (escaped as \057, \073).
CONCAT = re.compile(r'\(concat(?: "(?:[^"\\/;]|\\.)*")+\)')
# A word in parentheses that cannot be a Lisp call: (株), (笑).
PARENTHESIZED = re.compile(r'\([^\x00-\x7f()][^()/;]*\)')


def concat(text: str):
    """text as an SKK (concat "...") candidate, with the characters SKK lines and naive readers break on escaped."""
    return '(concat "' + ''.join({'\\': '\\\\', '"': '\\"', '/': '\\057', ';': '\\073', '(': '\\050', ')': '\\051'}.get(c, c)
                                 for c in text) + '")'


def skk_key(key: str):
    """A key an SKK dictionary line can hold: no whitespace or control characters, not a ';' comment."""
    return bool(key) and not key.startswith(';') and not NOT_IN_SKK_KEY.search(key)


def parse_skk(stream: Iterable[str], stats: Counter[str]) -> Iterator[Entry]:
    okuri = False
    for line in stream:
        if line.startswith(';; okuri-ari entries.'):
            okuri = True
        elif line.startswith(';; okuri-nasi entries.'):
            okuri = False
        if line.startswith(';') or not line.strip():
            continue
        key, sep, rest = line.rstrip('\n').partition(' ')
        if not sep or not rest.startswith('/') or not rest.endswith('/'):
            stats['skk_malformed_entry'] += 1
            continue
        # Okuri keys belong to the okuri-ari section.
        if not okuri and OKURI_KEY.search(key):
            stats['skk_misplaced_okuri_entry'] += 1
            continue
        if okuri and not OKURI_KEY.search(key):
            stats['skk_malformed_entry'] += 1
            continue
        if okuri:
            stats['skk_okuri_entry'] += 1
        # Lines with Lisp/okuri-block candidates keep their plain candidates for SKK only.
        rescued = '/(' in rest or '/[' in rest
        if rescued:
            stats['skk_expression_entry'] += 1
        # Numeric entries (#ばん /#1番/#0番/): the IME replaces the digits typed with '#' to look them up and fills the
        # number into the candidate's #0-#9; SKK only, since a search key with '#' means nothing to Migemo.
        number = '#' in key
        if number:
            stats['skk_number_entry'] += 1
        depth, block = 0, False
        for candidate in rest[1:-1].split('/'):
            if not depth and not block:
                surface = candidate.split(';', 1)[0]
                # Strings in (concat "I\057O") and parenthesized words such as (株) are text, not programs: kept, written
                # as (concat "...") for SKK only (the IME decodes it; '/' and ';' cannot be in a candidate otherwise).
                if (CONCAT.fullmatch(surface) or PARENTHESIZED.fullmatch(surface)) and ('#' not in surface or number):
                    stats['skk_concat_candidate'] += 1
                    yield Entry(key, surface if CONCAT.fullmatch(surface) else concat(surface), '', 'ari' if okuri else 'nasi', 'skk')
                    continue
            if depth or candidate.startswith('('):
                depth = max(depth + candidate.count('(') - candidate.count(')'), 0)
                stats['skk_expression_candidate'] += 1
                continue
            if block or candidate.startswith('['):
                block = candidate != ']'
                stats['skk_expression_candidate'] += 1
                continue
            surface = candidate.split(';', 1)[0]
            if not surface or surface.startswith(('(', '[', ']')) or '#' in surface and not number:
                stats['skk_special_candidate'] += 1
                continue
            yield Entry(key, surface, '', 'ari' if okuri else 'nasi', 'skk' if okuri or rescued or number else 'all')


class Prefixed:
    """Byte stream that replays an already read prefix."""
    def __init__(self, prefix, stream):
        self.prefix, self.stream = prefix, stream

    def read(self, size=-1):
        if self.prefix:
            data, self.prefix = self.prefix, b''
            return data
        return self.stream.read(size)


def parse_jmdict(stream, stats: Counter[str], excluded=OKURI_EXCLUDED) -> Iterator[Entry]:
    # The DTD maps entity names (v5k, sK) to the texts ElementTree expands them to; keep the codes for classes and tags.
    prefix = b''
    while b']>' not in prefix and (line := stream.readline()):
        prefix += line
    codes = {}
    for name, text in re.findall(r'<!ENTITY\s+(\S+)\s+"([^"]*)">', prefix.decode('utf-8', 'replace')):
        codes.setdefault(html.unescape(text), name)
    events = ET.iterparse(Prefixed(prefix, stream), events=('start', 'end'))
    _, root = next(events)
    for event, entry in events:
        if event != 'end' or entry.tag != 'entry':
            continue
        kanji = {k.findtext('keb'): {p.text for p in k.findall('ke_pri')} for k in entry.findall('k_ele')}
        kanji_inf = {k.findtext('keb'): {codes.get(i.text, i.text) for i in k.findall('ke_inf')} for k in entry.findall('k_ele')}
        forms = list(kanji)
        pos = '|'.join(sorted({p.text for p in entry.findall('sense/pos') + entry.findall('trans/name_type') if p.text}))
        codes_pos = {codes.get(p.text) for p in entry.findall('sense/pos')}
        # Expressions (気が付く, 人当たりがいい) are phrases, not words SKK files under okuri-ari keys.
        classes = [] if 'exp' in codes_pos else sorted(codes_pos & JMDICT_OKURI.keys())
        for reading in entry.findall('r_ele'):
            key = reading.findtext('reb', '')
            restricted = [r.text for r in reading.findall('re_restr')]
            if reading.find('re_nokanji') is not None or not forms:
                values = [key]
            else:
                values = [s for s in forms if not restricted or s in restricted]
            tags = {p.text for p in reading.findall('re_pri')}
            reading_inf = {codes.get(i.text, i.text) for i in reading.findall('re_inf')}
            for surface in values:
                # A kanji form gets the tags its ke_pri shares with this reading's re_pri: 客 is news1 as きゃく, not as かく.
                # A katakana reading's re_pri stays; candidate_rows moves it to that loanword spelling.
                own = kanji.get(surface, set())
                pri = '|'.join(sorted(own | tags if surface not in kanji or KATAKANA.fullmatch(key) else own & tags)) or None
                inf = reading_inf | kanji_inf.get(surface, set())
                # Search-only forms (sK kanji, sk kana) help RustMigemo but are not SKK candidates.
                search_only = bool(inf & SEARCH_ONLY)
                stats['jmdict_search_only_pair'] += search_only
                yield Entry(key, surface, pos, scope='migemo' if search_only else 'all', pri=pri, inf='|'.join(sorted(inf)) or None)
                # Okuri-ari entries only from the headword spelling or a spelling with its own priority tags, never from
                # forms tagged irregular/rare/outdated: other variants are mostly spellings SKK-JISYO.L does not use.
                if search_only or inf & IRREGULAR or not forms or surface != forms[0] and not own:
                    continue
                for code in classes:
                    for okuri, stem in jmdict_okuri(surface, key, code, excluded):
                        stats['okuri_generated'] += 1
                        yield Entry(okuri, stem, f'okuri-rule|{code}|{key}|{surface}', 'ari', 'skk', pri=pri,
                                    inf='|'.join(sorted(inf)) or None, confidence=GENERATED)
        root.clear()


def xlsx_rows(data: bytes) -> Iterator[dict[str, str]]:
    # Read only cells; never execute formulas, macros or external links.
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        shared = []
        if 'xl/sharedStrings.xml' in book.namelist():
            root = ET.fromstring(book.read('xl/sharedStrings.xml'))
            shared = [''.join(si.itertext()) for si in root]
        with book.open('xl/worksheets/sheet1.xml') as sheet:
            events = ET.iterparse(sheet, events=('start', 'end'))
            _, root = next(events)
            sheet_data = None
            for event, row in events:
                if event == 'start' and row.tag == '{' + NS['m'] + '}sheetData':
                    sheet_data = row
                if event != 'end' or row.tag != '{' + NS['m'] + '}row':
                    continue
                values = {}
                for cell in row:
                    column = re.sub(r'\d', '', cell.get('r', ''))
                    value = cell.findtext('m:v', '', NS)
                    if cell.get('t') == 's':
                        value = shared[int(value)]
                    elif cell.get('t') == 'inlineStr':
                        inline = cell.find('m:is', NS)
                        value = ''.join(inline.itertext()) if inline is not None else ''
                    values[column] = value
                yield values
                row.clear()
                if sheet_data is not None:
                    sheet_data.clear()


def unescape_sudachi(text: str):
    # Same Unicode escape grammar as upstream CsvLexicon.unescape.
    if '\\' not in text:
        return text
    return UNICODE_ESCAPE.sub(lambda m: chr(int(m[1].strip('{}'), 16)), text)


def hiragana(text: str):
    return text.translate(TO_HIRAGANA)


def katakana(text: str):
    return text.translate(TO_KATAKANA)


def okuri_split(surface: str, reading: str):
    """(stem reading, stem, okurigana) of an inflected form: the stem ends with its last non-kana character (normally
    kanji) and the trailing kana must end the reading; None without okurigana, for all-kana words or misaligned kana."""
    i = len(surface)
    while i and KANA_CHAR.fullmatch(surface[i - 1]):
        i -= 1
    stem, okurigana, reading = surface[:i], hiragana(surface[i:]), hiragana(reading)
    if (not stem or not okurigana or unicodedata.category(stem[-1]) not in ('Lo', 'Lm') or KANA_CHAR.fullmatch(stem[0])
            or not reading.endswith(okurigana) or not STEM_READING.fullmatch(reading[:-len(okurigana)])):
        return None
    stem_reading = reading[:-len(okurigana)]
    # Kana inside the stem (取り扱) must appear in its reading: kanji runs match one or more kana.
    parts = KANA_RUN.split(stem)
    if len(parts) > 1 and not re.fullmatch(''.join(re.escape(hiragana(p)) if i % 2 else '.+' for i, p in enumerate(parts) if p),
                                           stem_reading):
        return None
    return stem_reading, stem, okurigana


def okuri_letters(okurigana: str):
    """SKK okuri letters: those of the first kana; a sokuon takes the next kana's (酸っぱ -> p), a final one (買っ+た) t and c."""
    if okurigana[0] == 'っ' and len(okurigana) > 1:
        return OKURI_LETTERS.get(okurigana[1], '')
    return OKURI_LETTERS.get(okurigana[0], '')


def okuri_keys(surface: str, reading: str):
    """SKK okuri-ari (key, candidate) pairs of one inflected form: 書か/かか -> [('かk', '書')], 買っ/かっ -> かt, かc."""
    split = okuri_split(surface, reading)
    return [(split[0] + letter, split[1]) for letter in okuri_letters(split[2])] if split else []


def jmdict_okuri(surface: str, reading: str, code, excluded=OKURI_EXCLUDED):
    """Okuri-ari pairs of a JMdict dictionary form, inflected by its JMDICT_OKURI class table."""
    if code not in JMDICT_OKURI or code in excluded:
        return []
    ending, replacements = JMDICT_OKURI[code]
    if code == 'adj-ix' and reading.endswith('いい'):
        replacements = 'い'
    elif code == 'v5k-s' and not reading.endswith('いく'):
        replacements = replacements.replace('っ', '')  # 行った is いった, never ゆった
    if not reading.endswith(ending):
        return []
    # Trailing kana of the ending written in the surface; the rest (く of 来る) is covered by the kanji.
    written = next(n for n in range(len(ending), -1, -1) if surface.endswith(ending[len(ending) - n:]))
    covered = len(ending) - written
    pairs = []
    for replacement in replacements.split():
        for pair in okuri_keys(surface[:len(surface) - written] + replacement[covered:], reading[:-len(ending)] + replacement):
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def sudachi_okuri(lemmas, stats):
    """Okuri-ari entries from Sudachi verb/adjective rows grouped by lemma (column 13, dictionary form id):
    {id: [(活用型, 活用形, normalized form, surface, reading, cost, (stem reading, stem, okurigana))]}. A lemma counts only with
    its canonical dictionary form (終止形-一般 row spelled as the normalized form, column 12), and every form must keep that
    form's stem and stem reading (カ変 excepted for the reading), so okurigana-omitted or variant spellings (乏い, 取越す,
    観る, 止どめる) and colloquial stems (大っきい) are skipped."""
    best = {}
    for lemma, rows in sorted(lemmas.items()):
        bases = sorted((cost, split, search_key(reading), surface, conjugation) for conjugation, form, normalized, surface, reading, cost, split in rows
                       if form == '終止形-一般' and surface == normalized)
        if not bases:
            stats['okuri_skipped_lemma'] += 1
            continue
        cost, (base_reading, stem, _), reading, surface, conjugation = bases[0]
        for _, form, _, _, _, _, split in rows:
            if split[1] != stem or split[0] != base_reading and conjugation != 'カ行変格':
                stats['okuri_skipped_form'] += 1
                continue
            # Classical/polite adjective ウ音便 (高う, 早う) is not filed under u in SKK-JISYO.L.
            if form == '連用形-ウ音便' and conjugation == '形容詞':
                continue
            for letter in okuri_letters(split[2]):
                value = (cost, reading, surface, conjugation)
                key = (split[0] + letter, stem)
                best[key] = min(best.get(key, value), value)
    for (key, stem), (cost, reading, surface, conjugation) in sorted(best.items()):
        stats['okuri_generated'] += 1
        yield Entry(key, stem, f'okuri-rule|{conjugation}|{reading}|{surface}', 'ari', 'skk', cost, confidence=GENERATED)


def read_skk(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    with path.open(encoding=source['encoding']) as f:
        yield from parse_skk(f, stats)


def read_sudachi(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    with zipfile.ZipFile(path) as archive:
        members = [n for n in archive.namelist() if n.endswith('_lex.csv')]
        if len(members) != 1:
            raise ValueError('Unexpected Sudachi archive members')
        lemmas = {}
        with archive.open(members[0]) as raw:
            for row in csv.reader(io.TextIOWrapper(raw, encoding='utf-8')):
                if len(row) < 18:
                    raise ValueError('Unexpected Sudachi CSV layout')
                # Column 4 is original output surface; 0 is normalized trie key.
                # Inflected forms (column 10) help Migemo but are not SKK okuri-nasi words.
                inflected = row[10] != '*' and not row[10].startswith('終止形')
                reading, surface = unescape_sudachi(row[11]), unescape_sudachi(row[4])
                yield Entry(reading, surface, '|'.join(row[5:11]), scope='migemo' if inflected else 'all', cost=int(row[3]))
                # Each inflected verb/adjective row (column 9: 活用型) is also split into an okuri-ari key. Rows with
                # connection id -1 (columns 1-2, always cost 0) are not lattice words, only split-target variants
                # (散る アカル, 出る イデル, 剥ぐ パグ, 会う アウ ウ音便): they never yield okuri-ari keys.
                split = (row[1] != '-1' and row[5] in ('動詞', '形容詞') and row[13] != '*' and SUDACHI_OKURI.fullmatch(row[9])
                         and row[9] not in excluded and okuri_split(surface, reading))
                if split:
                    lemmas.setdefault(row[13], []).append((row[9], row[10], unescape_sudachi(row[12]), surface, reading, int(row[3]), split))
        yield from sudachi_okuri(lemmas, stats)


def read_mozc(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    # reading, left id, right id, cost, surface[, flag]; flagged rows (SPELLING_CORRECTION) have misspelled readings.
    with path.open(encoding='utf-8', newline='') as f:
        for line in f:
            row = line.rstrip('\n').split('\t')
            if len(row) not in (5, 6) or not row[3].isdigit():
                raise ValueError('Unexpected Mozc dictionary layout')
            if len(row) == 6:
                stats['mozc_flagged_row'] += 1
                continue
            yield Entry(row[0], row[4], '', cost=int(row[3]))


def read_clickstream(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    # prev, curr, type (link/external/other), n: monthly jawiki (referrer, article) pairs with n >= 10. Every row counts
    # toward its article (curr) title, spaces written as _; readings do not exist.
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as f:
        for line in f:
            row = line.rstrip('\n').split('\t')
            if len(row) != 4 or row[2] not in ('link', 'external', 'other') or not row[3].isdigit():
                raise ValueError('Unexpected Clickstream layout')
            yield Entry('', row[1].replace('_', ' '), '', cost=int(row[3]))


def read_jmdict(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    with gzip.open(path) as f:
        yield from parse_jmdict(f, stats, excluded)


def read_reading_tsv(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    with path.open(encoding='utf-8', newline='') as f:
        for row in csv.reader(f, delimiter='\t'):
            if len(row) != 2:
                raise ValueError('Expected reading TAB surface')
            yield Entry(row[0], row[1], 'materialized vocabulary')


def read_jmed(path: Path, source: Mapping[str, Any], stats: Counter[str], excluded: set[str]) -> Iterator[Entry]:
    with zipfile.ZipFile(path) as archive:
        members = [n for n in archive.namelist() if n.endswith('_mini.xlsx')]
        if not members:
            raise ValueError('JMED ZIP contains no mini workbooks')
        for name in members:
            iterator = iter(xlsx_rows(archive.read(name)))
            header = next(iterator)
            columns = {v.strip(): k for k, v in header.items()}
            rc, sc = columns['出現形よみ'], columns['出現形']
            for row in iterator:
                # The workbooks write -1 where no reading is known; as a key it would collect thousands of unrelated terms.
                if row.get(rc, '').strip() == '-1':
                    stats['jmed_without_reading'] += 1
                    continue
                yield Entry(row.get(rc, ''), row.get(sc, ''), Path(name).stem)


READERS = {
    'skk': read_skk,
    'sudachi': read_sudachi,
    'mozc': read_mozc,
    'clickstream': read_clickstream,
    'jmdict': read_jmdict,
    'reading-tsv': read_reading_tsv,
    'jmed': read_jmed,
}


def rows(source: Mapping[str, Any], stats: Counter[str], *, cache=CACHE, excluded=OKURI_EXCLUDED) -> Iterator[Entry]:
    path = cache / source['id'] / 'source'
    if digest(path) != source['sha256']:
        raise ValueError(f"Checksum mismatch: {path}")
    fmt = source['format']
    reader = READERS.get(fmt)
    if reader is None:
        raise ValueError(f'Unknown format: {fmt}')
    yield from reader(path, source, stats, excluded)
