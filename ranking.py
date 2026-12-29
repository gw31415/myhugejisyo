# SPDX-License-Identifier: GPL-3.0-only
import itertools
from bisect import bisect_left

from readers import GENERATED, IRREGULAR, KANA, KATAKANA, search_key

# Okuri-nasi order: skk-l candidates in SKK-JISYO.L order, then a pseudo-cost on the Sudachi small_lex cost scale
# (lower first), estimated from dictionary signals (Mozc OSS costs are ranking-only); scripts/eval_order.py measures it.
# JMdict nf01-06,07-12,..,43-48, other *1, other *2: median sudachi-small cost of the pairs having both, by best tag
# (gai1 pooled with *1), made monotone by pooling adjacent violators.
NF_COST = (6517, 7212, 7360, 7401, 7404, 7404, 7488, 7488)
PRI_COST = {'1': 7736, '2': 7906}
# sudachi-small costs katakana low for segmentation: JMdict pairs without priority, median non-katakana 7790 - katakana 2148.
KATAKANA_SHIFT = 5642
# Mozc OSS cost (lowest over its POS ids) -> sudachi-small cost: quantiles 1,2,5,10,15,..,95,98,99% of both costs over the
# 117,750 normalized pairs having both (sudachi cost != 0; kana-only and ASCII surfaces excluded), first knot of each run
# of equal Sudachi values kept (strictly increasing), linear in between, clamped outside. Derived once from Mozc a4541df.
MOZC_KNOTS = ((2708, 5090), (3294, 5848), (4052, 6517), (4628, 6569), (4991, 7288), (5274, 7401), (5514, 7404), (5908, 7725),
              (6082, 7864), (6417, 8302), (6585, 8995), (6759, 9219), (6945, 9428), (7139, 9770), (7370, 9813), (7614, 10376),
              (7928, 10617), (9104, 11137), (10545, 11676), (10824, 11862))
# Kana-only Mozc rows under this cost are function-word/affix POS artifacts (シマウ 0, ヲ 0, ツモリ 0), not usage.
MOZC_KANA_FLOOR = 1000
# Words missing from a selected Mozc are rarer than their Sudachi/JMdict signal: best hold-out shift (0-6000 tried).
MOZC_ABSENT_SHIFT = 3000
# Pairs without signal follow ~96% of sudachi-small costs, by source class; ASCII under kana keys after those.
DEFAULT_COST = dict.fromkeys(['jmdict', 'skk-hukugougo', 'skk-law', 'skk-jis2004'], 12000) | dict.fromkeys(
    ['sudachi-small', 'sudachi-core', 'sudachi-notcore'], 13000) | dict.fromkeys(['skk-jinmei', 'skk-geo', 'skk-station', 'skk-propernoun'], 14000) | {
    'jmnedict': 15000, 'jawiki': 16000, 'jmed': 17000}
# Unevidenced katakana transliterations of the key go after every other non-ASCII candidate, before ASCII.
OTHER_COST, TRANSLITERATION_COST, ASCII_COST = 18000, 19000, 20000
# Forms JMdict tags only as irregular/rare/outdated (IRREGULAR) go after every source default (incl. jmed), before OTHER_COST.
IRREGULAR_COST = 17500
# Monthly Wikipedia Clickstream clicks (all referrer types summed) of the article titled exactly like a candidate -> sudachi-small
# scale: clicks quantiles 1,2,5,10,15,..,95,98,99% matched with the 99,98,95,..,1% quantiles of mozc_cost over the 133,226
# normalized pairs having both (plausible Mozc cost; kana-only and ASCII surfaces excluded), first knot of each run of equal
# click values kept, linear in between, clamped outside. Derived once from Clickstream jawiki 2026-10 and Mozc a4541df.
CLICK_KNOTS = ((10, 11258), (11, 11149), (15, 10903), (24, 10680), (36, 10549), (52, 10421), (71, 10178), (94, 9882), (122, 9796),
               (156, 9772), (197, 9578), (245, 9384), (308, 9236), (387, 9046), (490, 8459), (622, 8101), (806, 7832), (1067, 7624),
               (1483, 7404), (2239, 7332), (4100, 6559), (8155, 6337), (13357, 5895))
# Rows of ranking-only sources attached to candidates by candidate_rows (no vocabulary of their own).
RANKING_ROWS = {'mozc', 'clickstream'}


def pri_cost(pri):
    tags = pri.split('|')
    nf = [int(t[2:]) for t in tags if t.startswith('nf') and t[2:].isdigit()]
    if nf:
        return NF_COST[min(max(min(nf) - 1, 0) // 6, len(NF_COST) - 1)]
    return PRI_COST['1' if any(t.endswith('1') for t in tags) else '2']


def interpolate(knots, x):
    """Piecewise-linear over (x, y) knots with ascending x, clamped outside."""
    i = bisect_left(knots, (x,), lo=1)
    if i == len(knots):
        return knots[-1][1]
    x0, y0 = knots[i - 1]
    x1, y1 = knots[i]
    return round(y0 + (y1 - y0) * (max(x, x0) - x0) / (x1 - x0))


def mozc_cost(cost):
    """Mozc word cost on the sudachi-small scale."""
    return interpolate(MOZC_KNOTS, cost)


def click_cost(clicks):
    """Monthly Clickstream clicks of a title on the sudachi-small scale (more clicks, lower cost)."""
    return interpolate(CLICK_KNOTS, clicks)


def signal_cost(surface, rows):
    """Pseudo-cost: Mozc cost when present, else sudachi-small cost or JMdict priority; None without such a signal."""
    mozc = [mozc_cost(row[2]) for row in rows if row[0] == 'mozc' and plausible_mozc(surface, row[2])]
    if mozc:
        return min(mozc)
    signals = [pri_cost(row[3]) for row in rows if row[0] == 'jmdict' and row[3]]
    # Cost 0 marks irregular variants (ゐざる, たゝく), not frequent words; untagged katakana is shifted.
    shift = KATAKANA_SHIFT if not signals and KATAKANA.fullmatch(surface) else 0
    signals += [row[2] + shift for row in rows if row[0] == 'sudachi-small' and row[2]]
    # Selected Mozc lacks the word (rows ('mozc', 0, None, None)): rarer than its other signals suggest.
    absent = MOZC_ABSENT_SHIFT if any(row[0] == 'mozc' for row in rows) else 0
    return min(signals) + absent if signals else None


def plausible_mozc(surface, cost):
    return cost is not None and (cost >= MOZC_KANA_FLOOR or not KANA.fullmatch(surface))


def irregular(rows):
    """Every JMdict row of the candidate is tagged irregular/rare/outdated (iK, oK, rK, ik, ok, rk)."""
    flags = [row[4] for row in rows if row[0] == 'jmdict' and len(row) > 4]
    return bool(flags) and all(flags)


def candidate_order(key, surface, rows, skk_sources=()):
    """Sort key of one candidate; rows: (source, rank, cost, pri[, irregular]) of every source providing it."""
    ranks = [row[1] for row in rows if row[0] == 'skk-l']
    if ranks:
        return (0, min(ranks))
    cost, tie = signal_cost(surface, rows), (0, '', 0)
    if cost is None:
        cost, source, rank = min((DEFAULT_COST.get(source, OTHER_COST), source, rank) for source, rank, *_ in rows if source not in RANKING_ROWS)
        # A Wikipedia article title without other signal: its clicks may move it before its source default, never after. Like
        # the other signals it is shifted when a selected Mozc lacks the word; hold-out vs SKK-JISYO.L (scripts/eval_order.py):
        # shift 0 0.6817 adjacent, 1500 0.6823, 3000 0.6825, 4500 0.6826, without Clickstream 0.6827; ordering of candidates
        # without other signal against held-out Mozc order: defaults only 0.5366, shift 0 0.5573, 3000 0.5531, 4500 0.5512.
        clicks = next((row[2] for row in rows if row[0] == 'clickstream'), 0)
        if clicks:
            cost = min(cost, click_cost(clicks) + (MOZC_ABSENT_SHIFT if any(row[0] == 'mozc' for row in rows) else 0))
        tie = (-clicks, source, rank if source in skk_sources else 0)
    if irregular(rows):
        cost = max(cost, IRREGULAR_COST)
    if surface.isascii() and not key.isascii():
        cost = max(cost, ASCII_COST)
    elif transliteration(key, surface, rows):
        cost = max(cost, TRANSLITERATION_COST)
    # The kana spelling identical to the key goes last: SKK confirms it without conversion.
    # Ties: more source families (skk, sudachi, jmdict, ...) first, then more clicks (no other signal), SKK source order, code points.
    families = len({row[0].split('-')[0] for row in rows if row[0] not in RANKING_ROWS})
    return (1 + (surface == key and not key.isascii()), cost, -families, *tie, surface)


def transliteration(key, surface, rows):
    """Katakana spelling of the key (トクズ for とくず) without JMdict or plausible Mozc evidence of being a word."""
    return bool(KATAKANA.fullmatch(surface)) and search_key(surface) == key and not any(
        source == 'jmdict' or source == 'mozc' and plausible_mozc(surface, cost) for source, _, cost, *_ in rows)


def candidate_rows(rows, mozc=None, clicks=None, key=None, elsewhere=None):
    """{surface: [(source, rank, cost, pri, irregular)]} from rows (surface, source, rank, cost, pri[, original_reading[, inf]]);
    mozc: {surface: cost} of the key, attached as ('mozc', 0, cost, None, False) to existing candidates only; clicks: {title:
    clicks}, attached as ('clickstream', 0, clicks, None, False) to existing candidates whose surface is a title, unless
    elsewhere ({title: its only signal reading, or None for several}) shows a signal under a reading other than key."""
    rows = list(rows)
    by_surface = {row[0]: [] for row in rows}
    for surface, source, rank, cost, pri, *extra in rows:
        original, inf = (extra + [None, None])[:2]
        # A JMdict katakana reading marks a loanword: its priority belongs to that spelling, not to ateji like 珈琲.
        if (source == 'jmdict' and pri and original and original != surface and original in by_surface
                and KATAKANA.fullmatch(original)):
            by_surface[original].append((source, rank, None, pri, False))
            pri = None
        by_surface[surface].append((source, rank, cost, pri, bool(inf and IRREGULAR & set(inf.split('|')))))
    if mozc is not None:
        for surface, values in by_surface.items():
            values.append(('mozc', 0, mozc.get(surface), None, False))
    if clicks:
        for surface, values in by_surface.items():
            if surface in clicks and (not elsewhere or elsewhere.get(surface, key) == key):
                values.append(('clickstream', 0, clicks[surface], None, False))
    return by_surface


def nasi_candidates(key, rows, skk_sources=(), mozc=None, clicks=None, elsewhere=None):
    """Candidates of one okuri-nasi key in output order; rows, mozc, clicks and elsewhere as for candidate_rows."""
    rows = list(rows)
    # Most keys have one candidate, which needs no costs.
    if len({row[0] for row in rows}) == 1:
        return [rows[0][0]]
    by_surface = candidate_rows(rows, mozc, clicks, key, elsewhere)
    return sorted(by_surface, key=lambda s: candidate_order(key, s, by_surface[s], skk_sources))


def ari_candidates(key, rows, order, mozc=None):
    """Candidates of one okuri-ari key in output order; rows: (surface, source, rank, cost, pri, inf, confidence, base), base the
    dictionary form (reading, surface) of a generated row; order: {source: catalog position, skk-l first}; mozc: {base: cost},
    None when no Mozc is selected. Upstream SKK candidates keep source then source order (skk-l = SKK-JISYO.L first);
    rule-generated ones follow by the okuri-nasi cost of their dictionary forms."""
    upstream, generated = {}, {}
    for surface, source, rank, cost, pri, inf, confidence, base in rows:
        if confidence != GENERATED:
            upstream[surface] = min(upstream.get(surface, (order[source], rank)), (order[source], rank))
            continue
        values = generated.setdefault(surface, [])
        values.append((source, rank, cost, pri, bool(inf and IRREGULAR & set(inf.split('|')))))
        if mozc is not None:
            values.append(('mozc', 0, mozc.get(base), None, False))
    ranked = sorted(upstream, key=upstream.get)
    return ranked + sorted(set(generated) - set(upstream), key=lambda s: candidate_order(key, s, generated[s]))


def okuri_base(pos):
    """Dictionary form (reading, surface) recorded in the pos of a rule-generated okuri-ari row."""
    _, _, reading, surface = pos.split('|', 3)
    return search_key(reading), surface


def ranking_costs(con, sources, selected):
    """Stream (reading, {surface: lowest cost}) of the selected Mozc sources, in reading order."""
    ids = ranking_ids(sources, selected)
    if not ids:
        return iter(())
    query = ('SELECT reading,surface,min(cost) FROM costs WHERE source IN (' + ','.join('?' * len(ids))
             + ') GROUP BY reading,surface ORDER BY reading,surface')
    return ((key, {surface: cost for _, surface, cost in rows})
            for key, rows in itertools.groupby(con.execute(query, ids), key=lambda row: row[0]))


def ranking_ids(sources, selected, format='mozc'):
    return [s['id'] for s in sources if s['id'] in selected and s.get('format') == format]


def click_counts(con, sources, selected):
    """({article title: clicks} summed over the selected Clickstream sources, {title: its only signal reading, None for several}),
    both held in memory; (None, None) when no Clickstream is selected. Signal readings are those where the selected sources give
    the title's surface a plausible Mozc cost, a sudachi-small cost, JMdict priority tags or an skk-l candidate: the article's
    clicks then most likely belong to that word (月 is read つき, not ひかる), so other keys ignore them. With this guard the
    hold-out vs SKK-JISYO.L is 0.6827 adjacent / 0.7300 first-two (without Clickstream 0.6827 / 0.7300, unguarded 0.6825 / 0.7297)."""
    ids = ranking_ids(sources, selected, 'clickstream')
    if not ids:
        return None, None
    marks = lambda values: ','.join('?' * len(values))
    counts = dict(con.execute(f'SELECT surface,sum(clicks) FROM clicks WHERE source IN ({marks(ids)}) GROUP BY surface', ids))
    query = (f"SELECT reading,surface FROM entries WHERE source IN ({marks(selected)}) AND kind='nasi' AND scope IN ('all','skk') "
             "AND (source='skk-l' OR source='sudachi-small' AND cost!=0 OR source='jmdict' AND pri IS NOT NULL)")
    mozc = ranking_ids(sources, selected)
    if mozc:
        con.create_function('plausible_mozc', 2, plausible_mozc, deterministic=True)
        query += (f' UNION SELECT reading,surface FROM costs WHERE source IN ({marks(mozc)}) GROUP BY reading,surface'
                  ' HAVING plausible_mozc(surface,min(cost))')
    elsewhere = {}
    for reading, surface in con.execute(query, [*selected, *mozc]):
        if surface in counts:
            elsewhere[surface] = reading if elsewhere.get(surface, reading) == reading else None
    return counts, elsewhere


def join_costs(groups, costs):
    """Merge (key, rows) groups with (key, {surface: cost}); both ascend by key (SQLite BINARY = code point order)."""
    costs = iter(costs)
    current = next(costs, None)
    for key, rows in groups:
        while current and current[0] < key:
            current = next(costs, None)
        yield key, rows, current[1] if current and current[0] == key else {}
