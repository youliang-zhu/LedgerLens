import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evalkit.common import digest
from ledgerlens import combined_review as joint
from ledgerlens.store import Store
from ledgerlens.app import App
from test_desktop import row, dataset
from test_auto_review import CONFIG
from test_ai_jobs import approved


def wallet(sid='wallet', amount=1200, **changes):
    r = row(sid, amount)
    r.update(method='招商银行储蓄卡(1234)', counterparty='SYNTHETIC-MERCHANT', **changes)
    return r


def bank(sid='bank', amount=1200, **changes):
    r = row(sid, amount, '快捷支付', '2026-10-01 00:00:00')
    r.update(platform='cmb', status='已记账', method='招商银行 621****1234',
             counterparty='SYNTHETIC-MERCHANT', time_precision='date')
    r.update(changes)
    return r


class CombinedReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'review.db')

    def ingest(self, *rows):
        for r in rows:  # Deliberately separate uploads.
            self.store.ingest(dataset([r]))

    def prepare(self, targets=None):
        items = self.store.snapshot(include_suppressed=True)['items']
        data = joint.context(items)
        targets = targets or [i['id'] for i in items if i['state'] == 'pending' and i['raw']['amount_cents'] >= 100]
        return joint.prepare(data, items, CONFIG, targets)

    def plan(self):
        return joint.plans(self.store.snapshot(include_suppressed=True)['items'])

    def apply(self):
        p = self.prepare()
        return self.store.apply_combined_review(approved(p), p)

    def item(self, sid):
        return next(i for i in self.store.snapshot()['items'] if i['id'] == sid)

    def test_joint_card_merchant_unique_match_and_income(self):
        self.ingest(wallet(), bank(), bank('salary', 100000, type='代发工资', direction='收入'))
        self.assertEqual(self.apply()['auto_approved'], 3)
        self.assertEqual(self.item('bank')['kind'], 'duplicate')
        self.assertEqual(self.item('bank')['target'], 'wallet')
        self.assertEqual(self.item('salary')['kind'], 'income')
        self.assertEqual(self.store.snapshot()['posted'], 0)
        self.store.recheck_auto()
        self.assertEqual(self.store.snapshot()['pending'], 0)

    def test_amount_date_without_merchant_or_card_not_merged(self):
        self.ingest(wallet(), bank(counterparty='UNRELATED'))
        self.assertTrue(self.plan()['bank']['blockers'])
        self.assertEqual(self.apply()['auto_approved'], 0)
        self.assertEqual(joint.bank_candidates(bank(method='招商银行 ****5678'), [wallet()]), [])

    def test_multiple_candidates_and_reverse_collision_are_not_merged(self):
        self.ingest(wallet(), wallet('wallet2', datetime='2026-10-01 13:00:00'), bank())
        self.assertTrue(self.plan()['bank']['blockers'])
        self.assertEqual(self.apply()['auto_approved'], 0)

    def test_two_bank_rows_do_not_share_one_wallet(self):
        self.ingest(wallet(), bank(), bank('bank2'))
        self.assertEqual(self.apply()['auto_approved'], 0)

    def test_bank_lag_bounded_and_direction_checked(self):
        self.assertEqual(len(joint.bank_candidates(bank(datetime='2026-10-04 00:00:00'), [wallet()])), 1)
        self.assertEqual(joint.bank_candidates(bank(datetime='2026-10-05 00:00:00'), [wallet()]), [])
        self.assertEqual(joint.bank_candidates(bank(direction='收入'), [wallet()]), [])

    def test_unrelated_refund_does_not_block_all_merchant_orders(self):
        self.ingest(wallet(), wallet('refund', 200, type='商户退款', direction='收入', status='已全额退款'))
        self.assertFalse(self.plan()['wallet']['blockers'])
        self.assertEqual(self.apply()['auto_approved'], 1)

    def test_distinct_wallet_transactions_not_duplicates_just_same_price(self):
        self.ingest(wallet(), wallet('later', datetime='2026-10-01 18:00:00'))
        self.assertEqual(self.apply()['auto_approved'], 2)

    def test_cross_platform_near_identical_purchase_requires_human(self):
        self.ingest(wallet(), wallet('alipay', platform='alipay', datetime='2026-10-01 12:00:10'))
        self.assertEqual(self.apply()['auto_approved'], 0)

    def test_full_refund_original_then_refund_and_bank_copy(self):
        self.ingest(wallet(status='已全额退款'), wallet('refund', type='商户退款', direction='收入',
                    status='已全额退款', datetime='2026-10-01 13:00:00'), bank(), bank('bank-refund', direction='收入'))
        self.assertEqual(self.apply()['auto_approved'], 4)
        self.assertEqual(self.item('refund')['target'], 'wallet')
        self.assertEqual(self.item('bank-refund')['target'], 'refund')

    def test_partial_sub_yuan_refund_is_not_restored(self):
        self.ingest(wallet(status='已退款(¥0.63)'), wallet('tiny', 63, type='商户退款', direction='收入'))
        self.assertEqual(self.apply()['auto_approved'], 1)
        self.assertNotIn('tiny', self.prepare()['body']['input'])

    def test_over_refund_and_unknown_original_stay_pending(self):
        self.ingest(wallet(status='已全额退款'), wallet('refund1', type='商户退款', direction='收入', datetime='2026-10-01 13:00:00'),
                    wallet('refund2', type='商户退款', direction='收入', datetime='2026-10-01 14:00:00'))
        self.assertEqual(self.apply()['auto_approved'], 0)

    def test_rent_exact_memo_only_and_unknown_transfers_human(self):
        self.ingest(wallet('rent', 300000, type='转账', status='对方已收钱', description='转账备注:房租'),
                    wallet('unknown', 50000, type='转账', status='对方已收钱', description='不是房租'))
        self.assertEqual(self.apply()['auto_approved'], 1)
        self.assertEqual(self.item('rent')['category'], '住房物业')

    def test_scoped_gap_does_not_veto_other_records(self):
        self.ingest(wallet(), wallet('other', 2345))
        p = self.prepare(); result = approved(p)
        result['review']['coverage_gaps'] = [{'source_ids': ['other'], 'reason': '缺少用途'}]
        result['status'] = joint.validate(result['review'], p)
        self.assertEqual(self.store.apply_combined_review(result, p)['auto_approved'], 1)
        self.assertEqual(self.item('other')['state'], 'pending')

    def test_missing_decision_does_not_imply_approval(self):
        self.ingest(wallet(), wallet('other', 2345))
        p = self.prepare(); result = approved(p); result['review']['decisions'] = result['review']['decisions'][:1]
        result['status'] = joint.validate(result['review'], p)
        self.assertEqual(self.store.apply_combined_review(result, p)['auto_approved'], 1)
        self.assertEqual(self.store.snapshot()['awaiting_ai'], 1)

    def test_failed_refund_and_unbooked_salary_are_not_approved(self):
        self.ingest(wallet(status='已全额退款'), wallet('failed-refund', type='商户退款',
                    direction='收入', status='退款失败', datetime='2026-10-01 13:00:00'),
                    bank('salary', 100000, type='代发工资', direction='收入', status='失败'))
        self.assertTrue(self.plan()['failed-refund']['blockers'])
        self.assertTrue(self.plan()['salary']['blockers'])
        self.assertEqual(self.apply()['auto_approved'], 0)

    def test_duplicate_replay_is_idempotent_and_keeps_originals(self):
        self.ingest(wallet(), bank()); p = self.prepare(); result = approved(p)
        self.assertEqual(self.store.apply_combined_review(result, p)['auto_approved'], 2)
        self.assertEqual(self.store.apply_combined_review(result, p)['auto_approved'], 0)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM items').fetchone()[0], 2)

    def test_unknown_target_with_equal_amount_does_not_get_ai_merge(self):
        self.ingest(wallet(), bank(counterparty='OTHER'))
        p = self.prepare(); result = approved(p)
        for d in result['review']['decisions']:
            if d['source_id'] == 'bank': d.update(kind='duplicate', target='wallet')
        self.assertEqual(self.store.apply_combined_review(result, p)['auto_approved'], 0)

    def test_unknown_duplicate_and_unscoped_gaps_reject(self):
        self.ingest(wallet()); p = self.prepare()
        for changes in ('unknown', 'duplicate', 'unscoped'):
            r = approved(p)['review']
            if changes == 'unknown':r['decisions'][0]['source_id'] = 'invented'
            elif changes == 'duplicate':r['decisions'].append(copy.deepcopy(r['decisions'][0]))
            else:r['coverage_gaps'] = ['missing context']
            with self.assertRaises(ValueError):joint.validate(r, p)

    def test_model_mismatch_network_failure_wrong_target_fail_closed(self):
        self.ingest(wallet(), bank()); p = self.prepare()
        for changes in ('model', 'network', 'target'):
            r = approved(p)
            if changes == 'model':r['model_identity'] = 'unknown'
            elif changes == 'network':r.update(status='incomplete', review=None)
            else:
                for d in r['review']['decisions']:d['target'] = 'invented'
            self.assertEqual(self.store.apply_combined_review(r, p)['auto_approved'], 0)

    def test_human_decision_during_request_is_preserved(self):
        self.ingest(wallet()); p = self.prepare()
        self.store.decide('wallet', {'action': 'defer'})
        self.assertEqual(self.store.apply_combined_review(approved(p), p)['auto_approved'], 0)
        self.assertEqual(self.item('wallet')['state'], 'deferred')

    def test_source_change_rejects_stale_context(self):
        self.ingest(wallet()); p = self.prepare(); self.ingest(bank())
        with self.assertRaises(ValueError):self.store.apply_combined_review(approved(p), p)

    def test_new_ambiguous_evidence_reopens_unposted_auto_record(self):
        self.ingest(wallet(), bank()); self.apply()
        self.ingest(bank('another'))
        self.assertEqual(self.item('wallet')['state'], 'pending')
        self.assertEqual(self.item('bank')['state'], 'pending')

    def test_context_and_privacy_all_platforms_but_only_target_decisions(self):
        self.ingest(wallet(), bank(), wallet('alipay', 9999, platform='alipay'))
        p = self.prepare(['bank']); payload = json.loads(p['body']['input'])
        self.assertEqual({r['platform'] for r in payload['records']}, {'cmb', 'wechat', 'alipay'})
        self.assertNotIn('SYNTHETIC-MERCHANT', p['body']['input'])
        self.assertNotIn('1234', p['body']['input'])
        self.assertEqual(payload['target_ids'], ['bank'])
        self.assertEqual(p['body_hash'], digest(p['body']))

    def test_upload_batch_parameter_still_checks_all_pending_sources(self):
        self.ingest(wallet(), bank())
        app = App(Path(self.tmp.name), Path(self.tmp.name) / 'unused')
        with patch('ledgerlens.app.load_api_config', return_value=CONFIG), patch('ledgerlens.app.send', side_effect=lambda p,*a,**k: approved(p)) as send:
            app.run_ai(dataset([bank()])['dataset_id']); app.ai_thread.join(5)
            self.assertEqual(app.job['state'], 'done')
            sent = json.loads(send.call_args.args[0]['body']['input'])
            self.assertEqual(set(sent['target_ids']), {'wallet', 'bank'})
            self.assertEqual(app.store.snapshot()['auto_approved'], 2)


if __name__ == '__main__':unittest.main()
