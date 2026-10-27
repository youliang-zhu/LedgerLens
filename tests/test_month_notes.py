"""Month notes and totals: isolated databases, no private bills or cloud calls."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ledgerlens.app import App, handler
from ledgerlens.ez import Ez, local_open
from ledgerlens.store import Store


class MonthNotesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'review.db')

    def test_month_isolation_restart_clear_and_no_ai_exposure(self):
        before = self.store.snapshot()
        self.assertEqual(self.store.month_note('2026-10')['revision'], 0)
        note = '本月旅行\n<script>not executable</script> 😀'
        self.store.save_month_note('2026-10', note, 0)
        self.store.save_month_note('2026-09', '九月', 0)
        reopened = Store(self.store.path)
        self.assertEqual(reopened.month_note('2026-10')['text'], note)
        self.assertEqual(reopened.month_note('2026-09')['text'], '九月')
        reopened.save_month_note('2026-10', '', 1)
        self.assertEqual(reopened.month_note('2026-10')['text'], '')
        self.assertEqual(reopened.month_note('2026-09')['text'], '九月')
        self.assertEqual(reopened.snapshot(), before)

    def test_stale_window_cannot_overwrite(self):
        self.store.save_month_note('2026-10', '新版本', 0)
        with self.assertRaisesRegex(ValueError, '其他窗口'):
            self.store.save_month_note('2026-10', '过期版本', 0)
        self.assertEqual(self.store.month_note('2026-10')['text'], '新版本')

    def test_validation(self):
        for month in ('', '2026-1', '2026-00', '2026-13', '1899-12', '2101-01', None, 202610):
            with self.subTest(month=month), self.assertRaises(ValueError):
                self.store.month_note(month)
        for text, revision in ((None, 0), ('x' * 5001, 0), ('text', True), ('text', -1), ('text', '0')):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                self.store.save_month_note('2026-10', text, revision)
        self.assertEqual(self.store.month_note('2026-10')['revision'], 0)

    def test_totals_boundaries_empty_month_and_currency_guard(self):
        ez = Ez(self.root / 'unused', self.root / 'ez')
        tz = timezone(timedelta(hours=8))
        for month, end in (('2024-02', '2024-02-29 23:59:59'), ('2026-12', '2026-12-31 23:59:59')):
            with patch.object(ez, 'request', return_value={'thisMonth': {'amounts': [
                    {'currency': 'CNY', 'incomeAmount': '50000', 'expenseAmount': '7500'}]}}) as request:
                result = ez.month_totals(month)
                self.assertEqual(result['income'], 50000)
                self.assertEqual(result['expense'], 7500)
                self.assertEqual(result['net'], 42500)
                self.assertEqual(datetime.fromtimestamp(result['start_time'], tz).strftime('%Y-%m-%d %H:%M:%S'), month + '-01 00:00:00')
                self.assertEqual(datetime.fromtimestamp(result['end_time'], tz).strftime('%Y-%m-%d %H:%M:%S'), end)
                self.assertIn(f"thisMonth_{result['start_time']}_{result['end_time']}", request.call_args.args[0])
        with patch.object(ez, 'request', return_value={'thisMonth': {'amounts': []}}):
            self.assertEqual(ez.month_totals('2026-09')['net'], 0)
        with patch.object(ez, 'request', return_value={'thisMonth': {'amounts': [{'currency': 'USD'}]}}):
            with self.assertRaises(ValueError):
                ez.month_totals('2026-09')

    def test_http_auth_validation_and_notes_when_totals_unavailable(self):
        app = App(self.root / 'app', self.root / 'unused')
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(app))
        app.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        headers = {'Cookie': 'll_session=' + app.cookie, 'X-LedgerLens': '1', 'Content-Type': 'application/json'}

        def call(path, body=None, extra=None):
            request = urllib.request.Request(f'http://127.0.0.1:{app.port}' + path,
                       None if body is None else json.dumps(body).encode(), headers if extra is None else extra)
            with local_open(request, timeout=5) as response:
                return json.load(response)

        try:
            body = {'month': '2026-10', 'text': 'local only', 'revision': 0}
            for bad in ({}, {**headers, 'Origin': 'https://evil.invalid'}, {'Cookie': headers['Cookie']}):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    call('/ll/month-note', body, bad)
                self.assertIn(error.exception.code, (401, 403))
            with self.assertRaises(urllib.error.HTTPError) as error:
                call('/ll/month?month=2026-10', extra={})
            self.assertEqual(error.exception.code, 401)
            self.assertEqual(call('/ll/month-note', body)['revision'], 1)
            with patch.object(app.ez, 'month_totals', side_effect=RuntimeError('offline')):
                result = call('/ll/month?month=2026-10')
            self.assertEqual(result['note']['text'], 'local only')
            self.assertIsNone(result['totals'])
            self.assertTrue(result['totals_error'])
            for path, data in (('/ll/month?month=bad', None), ('/ll/month-note', body)):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    call(path, data)
                self.assertEqual(error.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == '__main__':
    unittest.main()
