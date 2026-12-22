# SPDX-License-Identifier: GPL-3.0-only
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock
import urllib.error
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from release_metadata import LICENSES, archive_directory, release_identity, skk_headers
from verify_release import REQUIRED, verify_archive
import changed
import jisyo


class ReleaseTests(unittest.TestCase):
    def make_bundle(self, stage):
        for name in REQUIRED - {'CONTENTS.sha256.json'}:
            (stage/name).write_text('notice\n')
        (stage/'LICENSES').mkdir()
        (stage/'LICENSES/manifest.json').write_text('{"files": []}')
        (stage/'LICENSES/GPL-3.0.txt').write_text('notice\n')
        (stage/'all.tsv').write_text('あ\t亜\n')
        (stage/'migemo-compact-dict').write_bytes(b'dictionary')
        info = dict(tag='test-1', corresponding_source_url='https://github.com/a/b/releases/download/test-1/dictionary-sources.tar.gz',
                    profiles={'all': dict(tsv_sha256=jisyo.digest(stage/'all.tsv'), dictionary_sha256={'migemo-compact-dict': jisyo.digest(stage/'migemo-compact-dict')})})
        (stage/'RELEASE.json').write_text(json.dumps(info))

    def test_archive_detects_missing_notice_and_inconsistent_dictionary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage = root/'stage'
            stage.mkdir()
            self.make_bundle(stage)
            archive = root/'all-dictionaries.tar.gz'
            archive_directory(stage, archive)
            verify_archive(archive)
            (stage/'migemo-compact-dict').write_bytes(b'changed')
            archive_directory(stage, archive)
            with self.assertRaisesRegex(ValueError, 'does not match'):
                verify_archive(archive)
            (stage/'CHANGES.md').unlink()
            archive_directory(stage, archive)
            with self.assertRaisesRegex(ValueError, 'Missing release documents'):
                verify_archive(archive)

    def test_archive_rejects_incorrect_license_reference(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage = root/'stage'
            stage.mkdir()
            self.make_bundle(stage)
            (stage/'LICENSES/manifest.json').write_text(json.dumps({'files': [
                {'file': 'LICENSE', 'sha256': 'incorrect'}]}))
            path = root/'all-dictionaries.tar.gz'
            archive_directory(stage, path)
            with self.assertRaisesRegex(ValueError, 'License/notice checksum mismatch'):
                verify_archive(path)

    def test_archive_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'bad.tar.gz'
            with tarfile.open(path, 'w:gz') as archive:
                member = tarfile.TarInfo('../escape')
                member.size = 1
                archive.addfile(member, io.BytesIO(b'x'))
            with self.assertRaisesRegex(ValueError, 'Unsafe archive'):
                verify_archive(path)

    def test_skk_reproducible_release_headers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tsv = root/'all.skk.tsv'
            tsv.write_text('ari\tあk\t開\nnasi\tあ\t亜\n')
            Path(str(tsv)+'.manifest.json').write_text('{}')
            info = dict(modifier='maintainers', generated_at='2026-09-24T00:00:00Z', tag='test-1',
                        corresponding_source_url='https://example.com/test-1/dictionary-sources.tar.gz')
            for name in ['first', 'second']:
                jisyo.export_skk(tsv, root/name, skk_headers(info, 'all'))
            self.assertEqual((root/'first').read_bytes(), (root/'second').read_bytes())
            self.assertIn('GPL-3.0-only', (root/'first').read_text())
            self.assertTrue((root/'first').read_text().endswith(';; okuri-ari entries.\nあk /開/\n;; okuri-nasi entries.\nあ /亜/\n'))
            self.assertIn(info['corresponding_source_url'], (root/'first').read_text())

    def test_ranking_sources_gpl_profiles_only(self):
        import release
        lock = json.loads(jisyo.LOCK.read_text())['sources']
        ranking = [s['id'] for s in lock if s['format'] in jisyo.RANKING_FORMATS]
        self.assertEqual(ranking, release.RANKING)
        self.assertEqual(release.RANKING, release.MOZC + ['clickstream'])
        self.assertEqual(len(release.MOZC), 10)
        for profile, ids in release.PROFILES.items():
            used = set(ranking) & set(ids)
            # CC-BY(-SA) profiles neither rank with nor ship Mozc or Clickstream; GPL profiles archive all eleven files.
            self.assertEqual(used, set(ranking) if LICENSES[profile] == 'GPL-3.0-only' else set(), profile)
        self.assertEqual(set(release.PROFILES['edrdg'] + release.PROFILES['medical']) & set(ranking), set())

    def test_archived_python_sources_run_on_their_own(self):
        import release
        with tempfile.TemporaryDirectory() as temp:
            for name in release.PYTHON_SOURCES:
                shutil.copy2(release.ROOT/name, temp)
            subprocess.run([sys.executable, '-I', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import jisyo', temp],
                           cwd=temp, check=True)

    def test_only_changed_dictionaries_count_as_a_change(self):
        def info(tag, **profiles):
            return dict(tag=tag, generated_at=tag, profiles={name: dict(tsv_sha256=tsv, skk_tsv_sha256=skk, dictionary_sha256={'file': tag})
                                                             for name, (tsv, skk) in profiles.items()})

        def against(latest, prepared):
            return changed.changed(prepared, request=Mock(return_value=io.BytesIO(json.dumps(latest).encode())))
        published = info('dict-1', all=('a', 'b'), medical=('c', 'd'))
        self.assertFalse(against(published, info('dict-2', all=('a', 'b'), medical=('c', 'd'))))  # another tag, date and header
        self.assertTrue(against(published, info('dict-2', all=('a', 'B'), medical=('c', 'd'))))  # the candidate order
        self.assertTrue(against(published, info('dict-2', all=('a', 'b'), medical=('C', 'd'))))
        self.assertTrue(against(published, info('dict-2', all=('a', 'b'))))
        missing = urllib.error.HTTPError('https://example.invalid/', 404, 'Not Found', {}, None)
        self.assertTrue(changed.changed(published, request=Mock(side_effect=missing)))

    def test_release_identity_rejects_unsafe_tag(self):
        with self.assertRaises(ValueError):
            release_identity(Path('.'), 'owner/repo', '../../other', 'maintainer', 'date')
