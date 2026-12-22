# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'data/raw'
LOCK = ROOT / 'sources.lock.json'
DB = ROOT / 'data/lexicon.sqlite3'
CLICKSTREAM = 'https://dumps.wikimedia.org/other/clickstream/'
RELEASES = 'https://github.com/gw31415/myhugejisyo/releases/'
# Upstream now hands JMED-DICT mini out only after a survey form, so it cannot be fetched unattended. Its v1.1.2 vocabulary
# (CC BY 4.0) is taken from the release that last read the upstream ZIP; JMED_ORIGIN records that ZIP.
JMED_ARCHIVE = RELEASES + 'download/dict-46834464413-1/medical-dictionaries.tar.gz'
JMED_ORIGIN = dict(url='https://sociocom.naist.jp/download/jmed-dict-mini/', format='jmed', bytes=19757273,
                   sha256='2784c46993085e44eb31cefe1517b3bd3c3754022b9a7389032d6b60299cff7e', fetched_at='2026-12-02T07:40:07.181014+00:00')
# edrdg.org is unreachable for hours at a time; these sources may then reuse the latest release's copy, up to this age.
RELEASE_COPY = {'jmdict', 'jmnedict'}
RELEASE_COPY_MAX_AGE = timedelta(days=60)  # a week with no change publishes nothing, so a good copy may be some weeks old


# Seconds to wait before each retry of a failed download; upstream hosts (edrdg.org) drop connections for minutes at a time.
RETRY_WAITS = (5, 20, 60, 120, 240)


def request(url: str):
    req = urllib.request.Request(url, headers={'User-Agent': 'myhugejisyo/0.1'})
    token = os.environ.get('GITHUB_TOKEN')
    if token and url.startswith('https://api.github.com/'):  # 60 anonymous requests/hour are shared by everyone on a runner's IP
        req.add_unredirected_header('Authorization', 'Bearer ' + token)
    return urllib.request.urlopen(req, timeout=60)


def retrying(label, action):
    """Run action, repeating it after connection failures but not once upstream says that the file is gone."""
    for wait in (*RETRY_WAITS, None):
        try:
            return action()
        except (OSError, http.client.HTTPException, tarfile.TarError, EOFError) as error:
            if wait is None or isinstance(error, urllib.error.HTTPError) and error.code in (404, 410):
                raise RuntimeError(f'{label}: {error}') from error
            print(f'retrying in {wait}s: {label}: {error}', file=sys.stderr, flush=True)
            time.sleep(wait)


@contextmanager
def open_member(response, member):
    """The response itself, or one file of the .tar.gz that it carries."""
    if not member:
        yield response
        return
    with tarfile.open(fileobj=response, mode='r|gz') as archive:
        for info in archive:
            if info.name == member and info.isfile():
                yield archive.extractfile(info)
                return
    raise ValueError(f'{member} is not in the archive')


def fetch(url: str, member=None, *, request=request) -> bytes:
    def read():
        with request(url) as r, open_member(r, member) as data:
            return data.read()
    return retrying(f'cannot download {url}', read)


def remote_json(url: str):
    return json.loads(fetch(url))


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
    return fetch(url).decode()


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
    add('jmed', 'reading-tsv', JMED_ARCHIVE, 'JMED-DICT-mini v1.1.2 (2025-04-30)', 'CC-BY-4.0 (reading/surface only)',
        'https://sip3-d2.naist.jp/jmed-dict.html', attribution='NAIST Social Computing Lab., JMED-DICT working group',
        member='medical.tsv', sha256='4bd2cd27fd8527410946bcadd0d2880a00d9f287ca50fa1f1949959c662aec78',
        notice_files=[dict(url=JMED_ARCHIVE, member='UPSTREAM_NOTICES/jmed/' + file, file=file, sha256=sha256) for file, sha256 in [
            ('README.pdf', '97b8abfcb830cd4858fb7e8a778ebb968b1a1551cf0258d06fe0caff7d77fbc3'),
            ('notice-0.txt', '66a1facb838395863cf6a21676d3d0a0787a56263b468d412aaac475400e1b1b')]],
        materialized_from=JMED_ORIGIN, materialization='Accepted normalized reading/surface pairs only; no external medical codes')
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
    if source.get('fetched_at') and path.exists() and digest(path) == source['sha256']:
        pass
    else:
        tmp = folder / 'source.part'

        def save():
            with request(source['url']) as r, open_member(r, source.get('member')) as data, tmp.open('wb') as f:
                shutil.copyfileobj(data, f)
                return r.headers.get('Last-Modified')
        try:
            modified = retrying(f"{source['id']}: cannot download {source['url']}", save)
            checksum = digest(tmp)
            if source.get('sha256') and checksum != source['sha256']:
                raise ValueError(f"{source['id']}: upstream changed; run fetch --update explicitly")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        source.update(sha256=checksum, bytes=path.stat().st_size,
                      fetched_at=datetime.now(timezone.utc).isoformat(), last_modified=modified)
    notice_records = source.get('notice_files', [])
    if not notice_records:
        notice_records = [dict(url=url, file=f'notice-{i}.txt') for i, url in enumerate(source['notices'])]
    for notice in notice_records:
        dest = folder / notice['file']
        if dest.exists() and notice.get('sha256') == digest(dest):
            continue
        content = fetch(notice['url'], notice.get('member'), request=request)
        sha = hashlib.sha256(content).hexdigest()
        if notice.get('sha256') and notice['sha256'] != sha:
            raise ValueError(f"{source['id']}: notice changed; run fetch --update")
        dest.write_bytes(content)
        notice['sha256'] = sha
    source['notice_files'] = notice_records
    write_json(receipt, source)
    print(f"fetched {source['id']}: {source['bytes']:,} bytes", flush=True)
    return source


def release_copy(source, *, cache=CACHE, request=request):
    """The source as the latest release archived it, with that copy's own version and dates."""
    folder = cache / source['id']
    prefix = f"data/raw/{source['id']}/"

    def unpack():
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        with request(RELEASES + 'latest/download/dictionary-sources.tar.gz') as r, tarfile.open(fileobj=r, mode='r|gz') as archive:
            for info in archive:
                name = info.name.removeprefix(prefix)
                if info.isfile() and name != info.name and '/' not in name:
                    with (folder / name).open('wb') as f:
                        shutil.copyfileobj(archive.extractfile(info), f)
    retrying(f"{source['id']}: cannot read the latest release", unpack)
    copy = json.loads((folder / 'receipt.json').read_text())
    for name, sha in [('source', copy['sha256'])] + [(n['file'], n['sha256']) for n in copy['notice_files']]:
        if digest(folder / name) != sha:
            raise ValueError(f"{source['id']}: {name} of the latest release does not match its receipt")
    if copy['url'] != source['url'] or datetime.now(timezone.utc) - datetime.fromisoformat(copy['fetched_at']) > RELEASE_COPY_MAX_AGE:
        raise ValueError(f"{source['id']}: the latest release's copy ({copy['version']}) is too old or from another URL")
    return copy


def download_or_release_copy(source, refresh=False, *, cache=CACHE, request=request):
    pinned = source.get('sha256')  # a locked version is never replaced by another one
    try:
        return download(source, refresh, cache=cache, request=request)
    except RuntimeError as error:
        if pinned or source['id'] not in RELEASE_COPY:
            raise
        try:
            copy = release_copy(source, cache=cache, request=request)
        except (RuntimeError, ValueError) as second:
            raise RuntimeError(f'{error}; no usable release copy: {second}') from error
        # "::warning::" makes GitHub Actions show the line on the run's summary page.
        print(f"::warning::{error}; using the latest release's copy ({copy['version']})", flush=True)
        return copy
