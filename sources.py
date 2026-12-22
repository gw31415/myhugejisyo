# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import html
import http.client
import json
import re
import shutil
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'data/raw'
LOCK = ROOT / 'sources.lock.json'
DB = ROOT / 'data/lexicon.sqlite3'
CLICKSTREAM = 'https://dumps.wikimedia.org/other/clickstream/'


# Seconds to wait before each retry of a failed download; upstream hosts (edrdg.org) drop connections for minutes at a time.
RETRY_WAITS = (5, 20, 60, 120, 240)


def request(url: str):
    return urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'myhugejisyo/0.1'}), timeout=60)


def remote_json(url: str):
    with request(url) as r:
        return json.load(r)


def digest(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def write_json(path: str | Path, value: object) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def clickstream_month(index, listing, tries=3):
    """Newest YYYY-MM in the Clickstream index HTML whose month listing (listing(month) -> HTML) has the jawiki file; a new
    month directory is created before every wiki's file is published, so older months are tried next."""
    for month in sorted(set(re.findall(r'href="(\d{4}-\d{2})/"', index)), reverse=True)[:tries]:
        if f'href="clickstream-jawiki-{month}.tsv.gz"' in listing(month):
            return month
    raise ValueError(f'No jawiki Clickstream file in the newest {tries} months of {CLICKSTREAM}')


def remote_text(url: str) -> str:
    with request(url) as r:
        return r.read().decode()


def catalog():
    """Resolve moving upstream references once. Downloads are pinned by SHA-256."""
    gh = 'https://api.github.com/repos/'
    skk_rev = remote_json(gh + 'skk-dev/dict/commits/master')['sha']
    mozc_rev = remote_json(gh + 'google/mozc/commits/master')['sha']
    sudachi = remote_json(gh + 'WorksApplications/SudachiDict/releases/latest')['tag_name']
    if not re.fullmatch(r'v\d{8}', sudachi):
        raise ValueError(f'Unknown Sudachi version/CSV layout: {sudachi}; review before importing')
    wiki = remote_json(gh + 'tokuhirom/jawiki-kana-kanji-dict/releases/latest')
    sources = []

    def add(id, format, url, version, license, homepage, notices=(), **extra):
        sources.append(dict(id=id, format=format, url=url, version=version,
                            license=license, homepage=homepage, notices=list(notices), **extra))

    for name in ['L', 'jinmei', 'geo', 'station', 'propernoun', 'law', 'hukugougo', 'JIS2004']:
        add('skk-' + name.lower(), 'skk', f'https://raw.githubusercontent.com/skk-dev/dict/{skk_rev}/SKK-JISYO.{name}', skk_rev,
            'GPL-2.0-or-later; see source header', 'https://github.com/skk-dev/dict', encoding='euc_jis_2004' if name == 'JIS2004' else 'euc_jp')
    sudachi_tree = remote_json(gh + 'WorksApplications/SudachiDict/git/trees/' + sudachi)['tree']
    additional_notices = [entry['path'] for entry in sudachi_tree
                          if entry['type'] == 'blob' and entry['path'].upper().split('.')[0] == 'NOTICE']
    for part in ['small', 'core', 'notcore']:
        base = f'https://raw.githubusercontent.com/WorksApplications/SudachiDict/{sudachi}/'
        add('sudachi-' + part, 'sudachi', f'https://sudachi.s3.ap-northeast-1.amazonaws.com/sudachidict-raw/{sudachi[1:]}/{part}_lex.zip', sudachi,
            'Apache-2.0 AND bundled upstream notices', 'https://github.com/WorksApplications/SudachiDict',
            [base + 'LICENSE-2.0.txt', base + 'LEGAL'] + [base + name for name in additional_notices])
    mozc = f'https://raw.githubusercontent.com/google/mozc/{mozc_rev}/'
    for i in range(10):
        add(f'mozc-{i:02}', 'mozc', mozc + f'src/data/dictionary_oss/dictionary{i:02}.txt', mozc_rev,
            'BSD-3-Clause AND IPAdic (NAIST/ICOT) terms AND public-domain Okinawa dictionary; costs used for candidate order only',
            'https://github.com/google/mozc', [mozc + 'LICENSE', mozc + 'src/data/dictionary_oss/README.txt'])
    month = clickstream_month(remote_text(CLICKSTREAM), lambda m: remote_text(f'{CLICKSTREAM}{m}/'))
    add('clickstream', 'clickstream', f'{CLICKSTREAM}{month}/clickstream-jawiki-{month}.tsv.gz', month,
        'CC0-1.0 (Wikimedia Analytics datasets); article title click counts used for candidate order only',
        'https://meta.wikimedia.org/wiki/Research:Wikipedia_clickstream', [CLICKSTREAM + 'readme.html', 'https://dumps.wikimedia.org/legal.html'])
    asset = next(a for a in wiki['assets'] if a['name'] == 'SKK-JISYO.jawiki')
    wiki_base = 'https://raw.githubusercontent.com/tokuhirom/jawiki-kana-kanji-dict/' + wiki['tag_name'] + '/'
    add('jawiki', 'skk', asset['browser_download_url'], wiki['tag_name'],
        'MIT declared by upstream; Wikipedia extraction rationale in README', 'https://github.com/tokuhirom/jawiki-kana-kanji-dict',
        [wiki_base + 'README.md'], encoding='utf-8')
    for id, name in [('jmdict', 'JMdict_e.gz'), ('jmnedict', 'JMnedict.xml.gz')]:
        add(id, 'jmdict', 'https://www.edrdg.org/pub/Nihongo/' + name, datetime.now(timezone.utc).strftime('%Y-%m-%d') + ' daily snapshot',
            'CC-BY-SA-4.0', 'https://www.edrdg.org/', ['https://www.edrdg.org/edrdg/licence.html'],
            attribution='JMdict/JMnedict: Copyright James William BREEN and the Electronic Dictionary Research and Development Group')
    page = 'https://sociocom.naist.jp/download/jmed-dict-mini/'
    with request(page) as r:
        page_text = r.read().decode()
    match = re.search(r'data-downloadurl="([^"]+)"', page_text)
    if not match:
        raise ValueError('JMED official download link changed')
    add('jmed', 'jmed', html.unescape(match[1]), 'version recorded in ZIP member names', 'CC-BY-4.0 (reading/surface only)',
        page, [page], attribution='NAIST Social Computing Lab., JMED-DICT working group')
    return sources


def download(source, refresh=False, *, cache=CACHE, request=request):
    folder = cache / source['id']
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'source'
    receipt = folder / 'receipt.json'
    if not refresh and not source.get('sha256') and receipt.exists():
        cached = json.loads(receipt.read_text())
        if all(cached.get(k) == source.get(k) for k in ('url', 'version', 'notices')):
            source = cached
    if source.get('sha256') and path.exists() and digest(path) == source['sha256']:
        pass
    else:
        tmp = folder / 'source.part'
        for wait in (*RETRY_WAITS, None):
            try:
                with request(source['url']) as r, tmp.open('wb') as f:
                    shutil.copyfileobj(r, f)
                    modified = r.headers.get('Last-Modified')
            except (OSError, http.client.HTTPException) as error:  # a changed upstream (below) is not retried
                tmp.unlink(missing_ok=True)
                if wait is None:
                    raise RuntimeError(f"{source['id']}: cannot download {source['url']}: {error}") from error
                print(f"retrying {source['id']} in {wait}s: {error}", file=sys.stderr, flush=True)
                time.sleep(wait)
                continue
            checksum = digest(tmp)
            if source.get('sha256') and checksum != source['sha256']:
                tmp.unlink(missing_ok=True)
                raise ValueError(f"{source['id']}: upstream changed; run fetch --update explicitly")
            tmp.replace(path)
            source.update(sha256=checksum, bytes=path.stat().st_size,
                          fetched_at=datetime.now(timezone.utc).isoformat(), last_modified=modified)
            break
    notice_records = source.get('notice_files', [])
    if not notice_records:
        notice_records = [dict(url=url, file=f'notice-{i}.txt') for i, url in enumerate(source['notices'])]
    for notice in notice_records:
        dest = folder / notice['file']
        if dest.exists() and notice.get('sha256') == digest(dest):
            continue
        with request(notice['url']) as r:
            content = r.read()
        sha = hashlib.sha256(content).hexdigest()
        if notice.get('sha256') and notice['sha256'] != sha:
            raise ValueError(f"{source['id']}: notice changed; run fetch --update")
        dest.write_bytes(content)
        notice['sha256'] = sha
    source['notice_files'] = notice_records
    write_json(receipt, source)
    print(f"fetched {source['id']}: {source['bytes']:,} bytes", flush=True)
    return source
