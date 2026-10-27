import copy
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from evalkit.ai import send
from evalkit.common import digest
from ledgerlens.app import App
from ledgerlens.auto_review import blockers, prepare_review, validate_review
from ledgerlens.ez import Ez
from ledgerlens.store import Store
from test_desktop import row, dataset

CONFIG = {'protocol': 'responses', 'endpoint': 'https://example.invalid/v1/responses',
          'model': 'synthetic-model', 'key_env': 'LL_TEST_API_KEY'}


class AutoReviewTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'review.db')
        self.data = dataset([row('ordinary', 1234), row('refund', 200, '商户退款'),
                             row('transfer', 300, '转账'), row('tiny', 99), row('one-yuan', 100)])
        # Different parties avoid manufacturing a refund/duplicate ambiguity for normal rows.
        for r in self.data['records']:
            r['counterparty'] = 'SYNTHETIC-' + r['source_id']
        self.store.ingest(self.data)

    def prepared(self):
        return prepare_review(self.data, self.store.snapshot(include_suppressed=True)['items'], CONFIG)

    def result(self, prepared=None, decisions=None, gaps=None, status='completed_not_a_pass'):
        p = prepared or self.prepared()
        return {'dataset_id': self.data['dataset_id'], 'body_hash': p['body_hash'], 'status': status,
                'model_identity': 'matches', 'review': {'coverage_gaps': gaps or [], 'decisions': decisions if decisions is not None else [
                    {'source_id': r['source_id'], 'decision': 'approve', 'kind': 'expense', 'reason': '合成测试：明确消费'}
                    for r in json.loads(p['body']['input'])['records']]}}

    def apply(self, **kwargs):
        p = self.prepared()
        return self.store.apply_auto_review(self.data['dataset_id'], self.result(p, **kwargs), p)

    def item(self, sid):
        return next(i for i in self.store.snapshot(include_suppressed=True)['items'] if i['id'] == sid)

    def test_explicit_approval_and_rules_both_required(self):
        self.assertEqual(self.apply()['auto_approved'], 2)
        self.assertEqual(self.item('ordinary')['state'], 'approved')
        self.assertEqual(self.item('one-yuan')['state'], 'approved')
        self.assertEqual(self.item('tiny')['state'], 'pending')
        self.assertEqual(self.item('refund')['state'], 'pending')
        self.assertEqual(self.item('transfer')['state'], 'pending')
        self.assertEqual(self.store.snapshot()['auto_approved'], 2)

    def test_small_records_not_sent_and_request_hashes_valid(self):
        p = self.prepared()
        payload = json.loads(p['body']['input'])
        self.assertNotIn('tiny', [r['source_id'] for r in payload['records']])
        self.assertEqual(p['body_hash'], digest(p['body']))
        self.assertNotIn('SYNTHETIC-ordinary', p['body']['input'])
        self.assertEqual(payload['policy'], 'desktop-review-v1')

    def test_human_decision_from_ai_blocks_approval(self):
        p = self.prepared(); result = self.result(p)
        result['review']['decisions'][0]['decision'] = 'human'
        self.store.apply_auto_review(self.data['dataset_id'], result, p)
        self.assertEqual(self.item('ordinary')['state'], 'pending')
        self.assertIn('AI 依据', self.item('ordinary')['review_reason'])

    def test_missing_decisions_and_global_gaps_fail_closed(self):
        for changes in ({'decisions': []}, {'gaps': ['无法核实完整证据']}, {'status': 'incomplete'}):
            self.assertEqual(self.apply(**changes)['auto_approved'], 0)

    def test_old_findings_only_report_is_not_approval(self):
        p = self.prepared(); result = self.result(p)
        result['review'] = {'findings': [], 'checked_source_ids': [], 'coverage_gaps': []}
        with self.assertRaises(ValueError):
            self.store.apply_auto_review(self.data['dataset_id'], result, p)
        self.assertEqual(self.store.snapshot()['auto_approved'], 0)

    def test_unknown_and_repeated_references_reject_whole_response(self):
        for invalid in ('unknown', 'ordinary'):
            p = self.prepared(); result = self.result(p)
            result['review']['decisions'][-1]['source_id'] = invalid
            with self.assertRaises(ValueError):
                self.store.apply_auto_review(self.data['dataset_id'], result, p)
            self.assertEqual(self.store.snapshot()['auto_approved'], 0)

    def test_historical_wrong_hash_or_batch_rejected(self):
        for changes in ({'historical': True}, {'body_hash': 'wrong'}, {'dataset_id': 'wrong'}):
            p = self.prepared(); result = {**self.result(p), **changes}
            with self.assertRaises(ValueError):
                self.store.apply_auto_review(self.data['dataset_id'], result, p)

    def test_model_mismatch_no_approval(self):
        p = self.prepared(); result = self.result(p); result['model_identity'] = 'needs_provider_verification'
        self.assertEqual(self.store.apply_auto_review(self.data['dataset_id'], result, p)['auto_approved'], 0)

    def test_manual_edit_confirm_defer_and_posted_preserved(self):
        for action, expected in [('edit', 'pending'), ('confirm', 'approved'), ('defer', 'deferred')]:
            self.store.decide('ordinary', {'action': action, 'category': '人工分类'})
            self.apply()
            self.assertEqual(self.item('ordinary')['state'], expected)
            self.assertEqual(self.item('ordinary')['approval_source'], 'human')
            self.assertEqual(self.item('ordinary')['category'], '人工分类')
        self.store.set_state('ordinary', 'posted', 'synthetic-id')
        self.apply()
        self.assertEqual(self.item('ordinary')['state'], 'posted')

    def test_audit_and_original_evidence_persist(self):
        raw = self.item('ordinary')['raw']
        self.apply()
        reopened = Store(self.store.path)
        self.assertEqual(reopened.snapshot()['auto_approved'], 2)
        self.assertEqual(self.item('ordinary')['raw'], raw)
        with self.store.db() as db:
            event = db.execute("SELECT payload FROM events WHERE item_id='ordinary' AND action='auto_approved'").fetchone()
        self.assertEqual(json.loads(event['payload'])['policy'], 'desktop-review-v1')

    def test_later_duplicate_reopens_unposted_automatic_decision(self):
        self.apply()
        duplicate = copy.deepcopy(self.item('ordinary')['raw'])
        duplicate.update(source_id='another-platform', transaction_id='another-platform', platform='alipay')
        self.store.ingest(dataset([duplicate]))
        self.assertEqual(self.item('ordinary')['state'], 'pending')
        self.assertIn('新增或更新证据', self.item('ordinary')['review_reason'])

    def test_two_duplicate_rows_blocked_symmetrically(self):
        original = self.item('ordinary')['raw']
        other = {**original, 'source_id': 'other'}
        self.assertTrue(blockers(original, [original, other]))
        self.assertTrue(blockers(other, [original, other]))

    def test_income_qr_transfer_and_refund_risk_never_auto_approve(self):
        base = self.item('ordinary')['raw']
        for changes in ({'direction': '收入'}, {'type': '扫二维码付款'}, {'status': '交易关闭'},
                        {'description': '朋友代付'}, {'description': '转账'}, {'description': '退款'},
                        {'type': '其他'}, {'counterparty': '/'}):
            self.assertTrue(blockers({**base, **changes}, []), changes)

    def test_publish_only_automatic_safe_rows_and_never_tiny(self):
        self.apply()
        ez = Ez(self.root, self.root / 'ez')
        ez.backup = Mock(); ez.account = Mock(return_value='a'); ez.category = Mock(return_value='c')
        ez.request = Mock(side_effect=[{'id': '1'}, {'id': '2'}])
        self.assertEqual(ez.publish(self.store)['posted_now'], 2)
        self.assertEqual(sorted(c.args[1]['sourceAmount'] for c in ez.request.call_args_list), [100, 1234])
        self.assertEqual(ez.publish(self.store)['posted_now'], 0)

    def test_send_transport_validates_new_schema_and_incomplete_output(self):
        p = self.prepared()
        review = self.result(p)['review']
        with patch.dict(os.environ, {'LL_TEST_API_KEY': 'synthetic-test-key'}):
            for provider_status in ('completed', 'incomplete'):
                def transport(request):
                    return json.dumps({'status': provider_status, 'model': CONFIG['model'], 'output': [
                        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(review)}]}]}).encode()
                result = send(p, CONFIG, self.root / provider_status, authorized=True, transport=transport, validator=validate_review)
                self.assertEqual(result['status'], 'completed_not_a_pass' if provider_status == 'completed' else 'incomplete')

    def test_run_all_pending_batches_with_fake_api(self):
        app = App(self.root / 'app', self.root / 'unused')
        app.store.ingest(self.data)
        def fake_send(p, config, folder, **kwargs):
            from test_ai_jobs import approved
            return approved(p)
        with patch('ledgerlens.app.load_api_config', return_value=CONFIG), patch('ledgerlens.app.send', side_effect=fake_send) as sent:
            app.run_ai()
            app.ai_thread.join(timeout=5)
            self.assertFalse(app.ai_thread.is_alive())
            sent.assert_called_once()
            self.assertEqual(app.job['state'], 'done')
            self.assertEqual(app.store.snapshot()['auto_approved'], 2)
            self.assertEqual(app.store.snapshot()['posted'], 0)

    def test_connection_failure_keeps_pending(self):
        app = App(self.root / 'app', self.root / 'unused'); app.store.ingest(self.data)
        with patch('ledgerlens.app.load_api_config', return_value=CONFIG), patch('ledgerlens.app.send', side_effect=TimeoutError):
            app.run_ai(); app.ai_thread.join(timeout=5)
        self.assertEqual(app.job['state'], 'error')
        self.assertEqual(app.store.snapshot()['auto_approved'], 0)


class LegacySmallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'review.db')
        self.store.ingest(dataset([row('legacy-small', 50)]))
        self.store.set_state('legacy-small', 'posted', '7')
        self.ez = Ez(self.root, self.root / 'ez')
        self.path = self.ez.root / 'ledger.db'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE "transaction" (transaction_id TEXT, amount INTEGER, comment TEXT, deleted INTEGER)')
            db.execute('INSERT INTO "transaction" VALUES (?,?,?,0)', ('7', 50, '[LL:legacy-small] SYNTHETIC'))

    def delete(self, *args):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE "transaction" SET deleted=1 WHERE transaction_id=\'7\'')
        return True

    def test_backup_soft_delete_and_source_preserved(self):
        self.ez.request = Mock(side_effect=self.delete)
        self.assertEqual(self.ez.suppress_existing(self.store), 1)
        self.ez.request.assert_called_once_with('/v1/transactions/delete.json', {'id': '7'})
        self.assertEqual(self.ez.suppress_existing(self.store), 0)
        self.assertTrue(list((self.root / 'backups').glob('*.db')))
        self.assertTrue(list((self.ez.root / 'backups').glob('*.db')))
        i = self.store.snapshot(include_suppressed=True)['items'][0]
        self.assertEqual((i['state'], i['raw']['amount_cents']), ('suppressed', 50))

    def test_mismatched_native_evidence_is_not_removed(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE "transaction" SET comment=\'unrelated\'')
        self.ez.request = Mock()
        with self.assertRaises(ValueError):
            self.ez.suppress_existing(self.store)
        self.ez.request.assert_not_called()

    def test_lost_response_reconciled_without_retry(self):
        def lost(*args):
            self.delete(); raise TimeoutError()
        self.ez.request = Mock(side_effect=lost)
        self.assertEqual(self.ez.suppress_existing(self.store), 1)
        self.ez.request.assert_called_once()

    def test_restart_after_delete_does_not_delete_again(self):
        self.delete()
        self.ez.request = Mock()
        self.assertEqual(self.ez.suppress_existing(self.store), 1)
        self.ez.request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
