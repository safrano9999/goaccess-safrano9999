#!/usr/bin/env python3
"""Copy an existing Cloudflare journal/index into a new site's named-volume data."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import sqlite3


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def migrate(source, data, site):
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', site):
        raise ValueError('Invalid site ID')
    target = data / 'sites' / site
    original = source / 'logs/access-cloudflare.json'
    journal = target / 'logs/access-cloudflare.json'
    journal.parent.mkdir(parents=True, exist_ok=True)
    if journal.exists():
        if digest(original) != digest(journal):
            raise ValueError('Target journal already exists with different content')
    else:
        shutil.copy2(original, journal)
    state = target / 'cloudflare-state'
    state.mkdir(parents=True, exist_ok=True)
    database = source / 'cloudflare-state/logs.sqlite3'
    if database.exists() and not (state / 'logs.sqlite3').exists():
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as old:
            with sqlite3.connect(state / 'logs.sqlite3') as new:
                old.backup(new)
    for name in ('last-success.json',):
        path = source / 'cloudflare-state' / name
        if path.exists() and not (state / name).exists():
            shutil.copy2(path, state / name)
    print(site, 'journal bytes:', journal.stat().st_size, 'SHA256 verified:', digest(original) == digest(journal))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--site', required=True)
    args = parser.parse_args()
    migrate(args.source.resolve(), args.data.resolve(), args.site)
