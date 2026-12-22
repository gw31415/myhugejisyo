#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Tell whether the prepared dictionaries differ from those of the latest release (changed=true|false for GITHUB_OUTPUT)."""
import json
from pathlib import Path
import sys
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import sources


def vocabulary(info):
    """Hashes of the entries and candidate order; the files themselves also hold the tag and build time."""
    return {profile: (record['tsv_sha256'], record['skk_tsv_sha256']) for profile, record in info['profiles'].items()}


def changed(prepared, *, request=sources.request):
    try:
        latest = json.loads(sources.fetch(sources.RELEASES + 'latest/download/RELEASE.json', request=request))
    except RuntimeError as error:
        if isinstance(error.__cause__, urllib.error.HTTPError) and error.__cause__.code == 404:
            return True  # nothing is published yet
        raise
    return vocabulary(prepared) != vocabulary(latest)


if __name__ == '__main__':
    result = changed(json.loads((ROOT/'dist/release/RELEASE.json').read_text()))
    # stdout goes to GITHUB_OUTPUT; "::notice::" shows the line on the run's summary page.
    print('::notice::' + ('The dictionaries differ from the latest release.' if result else
                          'The dictionaries are the same as in the latest release; a scheduled run publishes nothing.'), file=sys.stderr)
    print('changed=' + str(result).lower())
