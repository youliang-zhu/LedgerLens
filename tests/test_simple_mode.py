import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from evalkit.common import digest
from ledgerlens.store import Store
from ledgerlens.ez import Ez
from ledgerlens.taxonomy import normalize, suggest


def row(sid, amount=10000, kind='商户消费', date='2026-10-01 12:00:00', direction='支出',
        counterparty='合成测试商户', platform='wechat'):
    return {'source_id': sid, 'platform': platform, 'source_row': 19, 'datetime': date,
            'amount_cents': amount, 'direction': direction, 'counterparty': counterparty,
            'status': '支付成功', 'type': kind, 'transaction_id': sid, 'method': '零钱',
            'description': '合成测试', 'raw': {}}


def dataset(rows):
    data = {'schema_version': 1, 'records': rows, 'sources': []}
    return {'dataset_id': digest(data), **data}


class TaxonomyTest(unittest.TestCase):
    def test_legacy_categories_collapse_to_fixed_list(self):
        self.assertEqual(normalize('expense', '餐饮美食'), '餐饮')
        self.assertEqual(normalize('expense', '住房物业'), '居住')
        self.assertEqual(normalize('expense', '通讯'), '居住')
        self.assertEqual(normalize('expense', '娱乐'), '购物')
        self.assertEqual(normalize('expense', '没见过的分类'), '其他')
        self.assertEqual(normalize('income', '其他收入'), '其他收入')

    def test_suggestions_include_tribute_and_rent(self):
        self.assertEqual(suggest(row('x', counterparty='🐰')), '上贡')
        self.assertEqual(suggest(row('x', counterparty='麦田掌柜')), '居住')
        self.assertEqual(suggest(row('x', counterparty='滴滴出行')), '交通')


class SimpleSummaryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'review.db')
        self.store.ingest(dataset([
            row('meal', 10000, '商户消费', '2026-11-01 12:00:00'),
            row('refund', 2000, '商户退款', '2026-11-02 12:00:00', direction='收入'),
            row('rebate', 500, '其他', '2026-11-03 12:00:00'),
            row('work', 3000, '商户消费', '2026-11-04 12:00:00', counterparty='OpenRouter'),
            row('salary', 50000, '工资', '2026-11-05 12:00:00', direction='收入'),
        ]))

    def tearDown(self):
        self.temp.cleanup()

    def confirm(self, sid, kind, category='', target='', note=''):
        self.store.decide(sid, {'action': 'confirm', 'kind': kind, 'category': category,
                                'target': target, 'note': note})
        self.store.set_state(sid, 'posted', 'ez-' + sid)

    def test_refund_and_rebate_reduce_expense_not_income(self):
        self.confirm('meal', 'expense', '餐饮')
        self.confirm('refund', 'refund', target='meal')
        self.confirm('rebate', 'rebate', '餐饮', note='AA 返款')
        self.confirm('work', 'expense', '工作垫付')
        self.confirm('salary', 'income', '工资')
        summary = self.store.summary('2026-11')
        self.assertEqual(summary['expense'], 10500)
        self.assertEqual(summary['personal_expense'], 7500)
        self.assertEqual(summary['reimbursable'], 3000)
        self.assertEqual(summary['income'], 50000)
        self.assertEqual(summary['net'], 39500)
        self.assertEqual(summary['by_category']['餐饮'], 7500)
        self.assertEqual(summary['by_category']['工作垫付'], 3000)

    def test_publish_rebate_as_negative_expense(self):
        self.store.decide('rebate', {'action': 'confirm', 'kind': 'rebate',
                                     'category': '餐饮', 'note': 'AA 返款'})
        ez = Ez(Path(self.temp.name), Path(self.temp.name) / 'ez')
        ez.backup = Mock()
        ez.account = Mock(return_value='a')
        ez.category = Mock(return_value='c')
        ez.request = Mock(return_value={'id': '1'})
        self.assertEqual(ez.publish(self.store)['posted_now'], 1)
        self.assertEqual(ez.request.call_args.args[1]['sourceAmount'], -500)

    def test_rebate_requires_note(self):
        with self.assertRaises(ValueError):
            self.store.decide('rebate', {'action': 'confirm', 'kind': 'rebate', 'category': '餐饮'})


if __name__ == '__main__':
    unittest.main()
