"""Snapshot all legacy SQLite tables into privately owned storage, without deleting sources.

Usage: python scripts/takeover_warehouse.py SOURCE_DIR DESTINATION_DIR
Activation is deliberately separate: update runtime configuration only after success.
"""
from contextlib import closing
import argparse
import json
import os
from pathlib import Path
import sqlite3
import time
from datetime import datetime, timezone


def takeover(source, destination, exclude=()):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not source.is_dir() or destination == source or source in destination.parents:
        raise ValueError('Destination must be outside the source directory')
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest_path = destination / 'manifest.json'
    if manifest_path.exists():
        raise ValueError('This destination already has a completed manifest; use a new directory')
    manifest = {'created_at': datetime.now(timezone.utc).isoformat(), 'databases': []}
    for path in sorted(source.rglob('*.db')):
        relative = path.relative_to(source)
        if any(relative == Path(prefix) or Path(prefix) in relative.parents for prefix in exclude):
            continue
        entry = {'source': str(path), 'relative_path': str(relative), 'source_bytes': path.stat().st_size}
        if not path.stat().st_size:
            entry['status'] = 'empty_skipped'
        else:
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if target.exists():
                raise ValueError(f'Destination already exists: {relative}')
            temporary = target.with_suffix('.db.partial')
            if temporary.exists():
                raise ValueError(f'Incomplete prior copy: {relative}')
            temporary.touch(mode=0o600, exist_ok=False)
            print(f'Copying {relative}', flush=True)
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)) as src:
                with closing(sqlite3.connect(temporary)) as dst:
                    last = [time.monotonic()]
                    def progress(status, remaining, total):
                        if time.monotonic() - last[0] > 20:
                            print(f'  {relative}: {total-remaining}/{total} pages', flush=True)
                            last[0] = time.monotonic()
                    src.backup(dst, pages=4096, progress=progress)
                    checks = [r[0] for r in dst.execute('PRAGMA quick_check')]
                    if checks != ['ok']:
                        raise ValueError(f'Integrity check failed: {relative}')
                    entry['tables'] = [r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            os.replace(temporary, target)
            entry.update(status='owned', path=str(target), bytes=target.stat().st_size, quick_check='ok')
        manifest['databases'].append(entry)
    temp_manifest = manifest_path.with_suffix('.json.partial')
    temp_manifest.touch(mode=0o600, exist_ok=False)
    temp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    os.replace(temp_manifest, manifest_path)
    print(f'Completed: {sum(r["status"]=="owned" for r in manifest["databases"])} databases', flush=True)
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('destination')
    parser.add_argument('--exclude', action='append', default=[], help='Relative directory already migrated separately')
    args = parser.parse_args()
    takeover(args.source, args.destination, args.exclude)
