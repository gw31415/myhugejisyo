#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Rebuild corresponding dictionaries offline from the editable source snapshot."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import jisyo
import parallel
from release_metadata import skk_headers


def rebuild(editable, path, info, profile, expected):
    """One output file from its editable TSV; expected: its original hash, None to accept changes."""
    if path.name.startswith('migemo-'):
        subprocess.run([str(ROOT/'target/release/myhugejisyo'), 'build', str(editable), str(path)], check=True)
    else:
        jisyo.export_skk(editable, path, skk_headers(info, profile))
    if expected and jisyo.digest(path) != expected:
        raise ValueError(f'Rebuild differs: {path.name}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--allow-changes', action='store_true')
    args = parser.parse_args()
    info = json.loads((ROOT/'RELEASE.json').read_text())
    subprocess.run(['cargo', 'build', '--release', '--locked', '--offline'], cwd=ROOT, check=True)
    output = ROOT/'rebuilt'
    output.mkdir(exist_ok=True)
    calls = []
    for profile, record in info['profiles'].items():
        for name, expected in record['dictionary_sha256'].items():
            editable = ROOT/'editable'/(profile+('.tsv' if name.startswith('migemo-') else '.skk.tsv'))
            calls.append((rebuild, editable, output/name, info, profile, None if args.allow_changes else expected))
    parallel.run(sorted(calls, key=lambda call: call[1].stat().st_size, reverse=True))
    print('Rebuilt all profiles; original hashes matched' if not args.allow_changes else 'Rebuilt edited dictionaries')
