"""Run the desktop joint review on a local DB copy; apply saved evidence without re-calling AI."""
import argparse
import json
import secrets
import socket
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledgerlens.app import App, PROJECT
from ledgerlens.store import Store
from ledgerlens.combined_review import plans
from evalkit.common import save_new


def summary(store):
    snap = store.snapshot()
    pending = [i for i in snap['items'] if i['state'] in ('pending', 'deferred')]
    proposed = plans(snap['items'])
    return {'pending': snap['pending'], 'auto_approved': snap['auto_approved'], 'posted': snap['posted'],
            'awaiting_ai': snap['awaiting_ai'],
            'automatic_kinds': dict(Counter(i['kind'] for i in snap['items'] if i['approval_source'] == 'ai' and i['state'] in ('approved', 'posted', 'resolved'))),
            'remaining_platforms': dict(Counter(i['raw']['platform'] for i in pending)),
            'missing_context_nonexclusive': dict(Counter(reason for i in pending for reason in proposed[i['id']]['blockers']))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--send', action='store_true', help='Authorize configured API charges on a private copy')
    mode.add_argument('--apply-from', type=Path, help='Apply previously saved requests/results; no API calls')
    parser.add_argument('--root', type=Path, default=PROJECT / '.local' / 'app')
    args = parser.parse_args()
    if args.send:
        folder = PROJECT / '.local' / 'joint-runs' / secrets.token_hex(12)
        folder.mkdir(parents=True)
        # Consistent SQLite snapshot, no source DB mutation.
        with closing(sqlite3.connect((args.root / 'review.db').resolve().as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(folder / 'review.db')) as target:
            source.backup(target)
        app = App(folder, folder / 'unused-runtime')
        before = summary(app.store)
        save_new(folder / 'before.json', before)
        print('Private run: ' + str(folder), flush=True)
        app.run_ai()
        while app.ai_thread.is_alive():
            app.ai_thread.join(10)
            job = app.snapshot()['job']
            print(job['message'], flush=True)
            if job['state'] != 'running':
                break
        result = {'job': app.snapshot()['job'], 'before': before, 'after': summary(app.store)}
        save_new(folder / 'summary.json', result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return
    # Old desktop workers must not race new review decisions or demote them.
    with socket.socket() as connection:
        if connection.connect_ex(('127.0.0.1', 18083)) == 0:
            raise SystemExit('Close LedgerLens before applying saved results.')
    store = Store(args.root / 'review.db')
    backup = store.backup()
    files = sorted((args.apply_from / 'ai').glob('*/request.json'), key=lambda p: p.stat().st_mtime_ns)
    if not files:
        raise SystemExit('No saved request evidence found.')
    added = 0
    for request in files:
        result_file = request.with_name('result.json')
        if not result_file.exists():
            continue
        prepared = json.loads(request.read_text(encoding='utf-8'))
        result = json.loads(result_file.read_text(encoding='utf-8'))
        added += store.apply_combined_review(result, prepared)['auto_approved']
    print(json.dumps({'backup': str(backup), 'newly_approved': added, 'after': summary(store)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
