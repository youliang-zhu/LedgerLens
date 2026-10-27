"""Synthetic, offline tests for recoverable desktop AI jobs (no real API calls)."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ledgerlens.app import App, handler
from ledgerlens.ez import local_open
from test_auto_review import CONFIG
from test_desktop import dataset, row


def approved(prepared):
    payload = json.loads(prepared['body']['input'])
    return {'dataset_id': prepared['dataset_id'], 'body_hash': prepared['body_hash'],
            'status': 'completed_not_a_pass', 'model_identity': 'matches',
            'review': {'coverage_gaps': [], 'decisions': [
                {'source_id': r['source_id'], 'decision': 'approve', 'kind': r['proposal']['kind'],
                 'target': r['proposal']['target'], 'reason': 'Synthetic'}
                for r in payload['records'] if r['source_id'] in payload['target_ids']]}}


class AIJobsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = App(Path(self.temp.name), Path(self.temp.name) / 'unused')
        self.app.store.ingest(dataset([row('first', 1234)]))
        config = patch('ledgerlens.app.load_api_config', return_value=CONFIG)
        config.start()
        self.addCleanup(config.stop)
        self.addCleanup(self.app.cancel_ai)

    def start_blocked(self, fail=False):
        entered, release = threading.Event(), threading.Event()

        def fake_send(p, *args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test release missing')
            if fail:
                raise TimeoutError('synthetic network failure')
            return approved(p)

        fake = patch('ledgerlens.app.send', side_effect=fake_send)
        fake.start()
        self.addCleanup(fake.stop)
        self.app.run_ai()
        worker = self.app.ai_thread
        self.addCleanup(lambda: worker.join(5))
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(5))
        return release, worker

    def test_progress_and_duplicate_submission_guard(self):
        release, worker = self.start_blocked()
        job = self.app.snapshot()['job']
        self.assertEqual(job['batch_index'], 1)
        self.assertEqual(job['batch_count'], 1)
        self.assertGreaterEqual(job['elapsed_seconds'], 0)
        self.assertLessEqual(job['remaining_seconds'], 300)
        self.assertNotIn('deadline', job)
        with self.assertRaises(ValueError):
            self.app.run_ai()
        release.set(); worker.join(5)
        self.assertEqual(self.app.job['state'], 'done')
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 1)
        self.assertIsNone(self.app._ai_timer)

    def test_cancel_unlocks_and_late_approval_cannot_overwrite_human(self):
        release, worker = self.start_blocked()
        self.app.cancel_ai(self.app.job['id'])
        self.assertEqual(self.app.job['state'], 'cancelled')
        self.app.store.decide('first', {'action': 'defer'})
        release.set(); worker.join(5)
        self.assertEqual(self.app.job['state'], 'cancelled')
        item = self.app.snapshot()['items'][0]
        self.assertEqual(item['state'], 'deferred')
        self.assertEqual(item['approval_source'], 'human')
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 0)

    def test_timeout_unlocks_without_browser_poll(self):
        release, worker = self.start_blocked()
        finished = threading.Event()
        original = self.app._watch_ai

        def watch(job_id):
            original(job_id)
            finished.set()

        with self.app.lock:
            self.app._ai_timer.cancel()
            self.app.job['deadline'] = time.monotonic() - 1
            self.app._ai_timer = threading.Timer(0.01, watch, args=(self.app.job['id'],))
            self.app._ai_timer.start()
        self.assertTrue(finished.wait(5))
        self.assertEqual(self.app.job['state'], 'error')
        self.assertIn('超时', self.app.job['message'])
        release.set(); worker.join(5)
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 0)

    def test_result_deadline_checked_even_if_watchdog_has_not_run(self):
        release, worker = self.start_blocked()
        with self.app.lock:
            self.app._ai_timer.cancel()
            self.app.job['deadline'] = time.monotonic() - 1
        release.set(); worker.join(5)
        self.assertEqual(self.app.job['state'], 'error')
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 0)

    def test_old_success_cannot_finish_replacement_job(self):
        release, worker = self.start_blocked()
        old_id = self.app.job['id']
        self.app.cancel_ai(old_id)
        new_release, new_worker = self.start_blocked()
        new_id = self.app.job['id']
        with self.assertRaises(ValueError):
            self.app.cancel_ai(old_id)
        self.app._watch_ai(old_id)
        release.set(); worker.join(5)
        self.assertEqual(self.app.job['id'], new_id)
        self.assertEqual(self.app.job['state'], 'running')
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 0)
        new_release.set(); new_worker.join(5)
        self.assertEqual(self.app.job['state'], 'done')
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 1)

    def test_old_exception_cannot_fail_replacement_job(self):
        release, worker = self.start_blocked(fail=True)
        self.app.cancel_ai()
        new_release, new_worker = self.start_blocked()
        release.set(); worker.join(5)
        self.assertEqual(self.app.job['state'], 'running')
        new_release.set(); new_worker.join(5)
        self.assertEqual(self.app.job['state'], 'done')

    def test_cancel_retains_completed_batch_but_not_inflight_batch(self):
        self.app.store.ingest(dataset([row('second', 2345)]))
        entered, release = threading.Event(), threading.Event()
        calls = []

        def fake_send(p, *args, **kwargs):
            calls.append(p)
            if len(calls) == 2:
                entered.set()
                release.wait(5)
            return approved(p)

        with patch('ledgerlens.app.send', side_effect=fake_send), patch('ledgerlens.app.CHUNK_SIZE', 1):
            self.app.run_ai()
            try:
                self.assertTrue(entered.wait(5))
                self.app.cancel_ai()
            finally:
                release.set(); self.app.ai_thread.join(5)
        snapshot = self.app.snapshot()
        self.assertEqual(snapshot['job']['state'], 'cancelled')
        self.assertEqual(snapshot['auto_approved'], 1)
        self.assertEqual(snapshot['pending'], 1)
        self.assertEqual(snapshot['posted'], 0)

    def test_shutdown_discards_inflight_response(self):
        release, worker = self.start_blocked()
        with patch.object(self.app.ez, 'stop'):
            self.app.stop()
        release.set(); worker.join(5)
        self.assertEqual(self.app.job['state'], 'cancelled')
        self.assertEqual(self.app.store.snapshot()['auto_approved'], 0)

    def test_authenticated_http_cancel_and_manual_operation_recovery(self):
        release, worker = self.start_blocked()
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.app))
        self.app.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{self.app.port}'
        headers = {'Cookie': 'll_session=' + self.app.cookie, 'X-LedgerLens': '1',
                   'Content-Type': 'application/json'}

        def post(path, body, extra=None):
            request = urllib.request.Request(base + path, json.dumps(body).encode(),
                                             headers if extra is None else extra)
            with local_open(request, timeout=5) as response:
                return json.loads(response.read())

        try:
            body = {'job_id': self.app.job['id']}
            for bad_headers in ({'X-LedgerLens': '1'}, {**headers, 'Origin': 'https://evil.invalid'}):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post('/ll/ai/cancel', body, bad_headers)
                self.assertIn(error.exception.code, (401, 403))
            with self.assertRaises(urllib.error.HTTPError):
                post('/ll/decision', {'id': 'first', 'action': 'defer'})
            with self.assertRaises(urllib.error.HTTPError):
                post('/ll/ai/cancel', {})
            self.assertEqual(post('/ll/ai/cancel', body)['state'], 'cancelled')
            self.assertTrue(post('/ll/decision', {'id': 'first', 'action': 'defer'})['saved'])
            release.set(); worker.join(5)
            self.assertEqual(self.app.snapshot()['items'][0]['state'], 'deferred')
        finally:
            server.shutdown(); server.server_close(); thread.join(5)


if __name__ == '__main__':
    unittest.main()
