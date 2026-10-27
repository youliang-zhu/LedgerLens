import base64
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from evalkit.cmb import HEADERS, money, parse
from evalkit.common import file_hash
from ledgerlens.app import App
from ledgerlens.auto_review import blockers, possible_duplicate, prepare_review
from ledgerlens.ez import Ez
from ledgerlens.store import Store
from test_desktop import row, dataset
from test_auto_review import CONFIG


def word(text, x, top):
    return {'text': text, 'x0': x, 'x1': x + 20, 'top': top, 'bottom': top + 10}


class FakePage:
    height = 842
    def __init__(self, number, rows):
        xs = [36, 99, 156, 235, 308, 418]
        self.words = [word(h, x, 40) for h, x in zip(HEADERS, xs)]
        self.words += [word('Amount', 156, 70), word(f'{number}/2', 540, 803)]
        for n, values in enumerate(rows):
            for value, x in zip(values, xs):
                if isinstance(value, list):
                    self.words += [word(v, x, 100 + n*30 - 6 + j*12) for j, v in enumerate(value)]
                else:
                    self.words.append(word(value, x, 100 + n*30))
    def extract_words(self, **kwargs):
        return self.words
    def extract_text(self):
        return '招商银行交易流水\nTransaction Statement of China Merchants Bank\n2026-10-01 -- 2026-10-31\n户 名：SYNTHETIC USER 账号：1234********5678'


class FakePDF:
    def __init__(self):
        self.pages = [FakePage(1, [
            ['2026-10-01','CNY','1,000.00','1,000.00','代发工资','合成公司'],
            ['2026-10-02','CNY','-20.00','980.00','快捷支付',['合成商户（个体','工商户）']]]),
            FakePage(2, [['2026-10-03','CNY','20.00','1,000.00','快捷支付','合成商户'],
                         ['2026-10-04','CNY','0.63','1,000.63','鼓励金','合成对方']])]
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass


class CMBTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Not a PDF fixture: the text extraction boundary is mocked, no bank data.
        self.path = self.root / 'synthetic.pdf'; self.path.write_bytes(b'SYNTHETIC EXTRACTOR INPUT')
        self.pdf = FakePDF()
        self.reader = patch('pdfplumber.open', return_value=self.pdf)
        self.reader.start(); self.addCleanup(self.reader.stop)

    def test_two_pages_signed_amounts_wrapped_name_and_balance(self):
        rows, meta = parse(self.path)
        self.assertEqual(len(rows), 4)
        self.assertEqual([r['amount_cents'] for r in rows], [100000, 2000, 2000, 63])
        self.assertEqual([r['direction'] for r in rows], ['收入', '支出', '收入', '收入'])
        self.assertEqual(rows[1]['counterparty'], '合成商户（个体工商户）')
        self.assertEqual(rows[2]['source_page'], 2)
        self.assertTrue(all(r['time_precision'] == 'date' for r in rows))
        self.assertEqual(meta['signed_total_cents'], 100063)
        self.assertEqual(meta['opening_balance_inferred_cents'], 0)
        self.assertEqual(meta['balance_check'], 'passed')

    def test_identical_content_new_export_has_stable_ids(self):
        original, _ = parse(self.path)
        # Filename, binary metadata, application time and line wraps are not order IDs.
        self.path.write_bytes(b'NEW PDF METADATA')
        again, _ = parse(self.path)
        self.assertEqual([r['source_id'] for r in original], [r['source_id'] for r in again])

    def test_partial_overlap_not_silently_merged(self):
        first, _ = parse(self.path)
        self.pdf.pages[1].words = [w for w in self.pdf.pages[1].words if w['top'] != 130]
        second, _ = parse(self.path)
        self.assertEqual(first[0]['bank_record_fingerprint'], second[0]['bank_record_fingerprint'])
        self.assertNotEqual(first[0]['source_id'], second[0]['source_id'])

    def test_broken_cross_page_balance_rejects_whole_file(self):
        next(w for w in self.pdf.pages[1].words if w['x0'] == 235 and w['top'] == 100)['text'] = '1,001.00'
        with self.assertRaisesRegex(ValueError, '余额不连续'):
            parse(self.path)

    def test_missing_page_rejected(self):
        self.pdf.pages.pop()
        with self.assertRaisesRegex(ValueError, '缺页'):
            parse(self.path)

    def test_foreign_currency_rejected(self):
        next(w for w in self.pdf.pages[0].words if w['text'] == 'CNY')['text'] = 'USD'
        with self.assertRaisesRegex(ValueError, 'CNY'):
            parse(self.path)

    def test_missing_or_damaged_date_is_not_skipped(self):
        next(w for w in self.pdf.pages[0].words if w['text'] == '2026-10-02')['text'] = '2026/10/02'
        with self.assertRaisesRegex(ValueError, '拒绝跳行'):
            parse(self.path)

    def test_non_text_pdf_rejected(self):
        self.pdf.pages[0].words = []
        with self.assertRaisesRegex(ValueError, '可提取文字'):
            parse(self.path)

    def test_missing_numeric_cell_rejected(self):
        self.pdf.pages[0].words = [w for w in self.pdf.pages[0].words if not (w['x0'] == 156 and w['top'] == 130)]
        with self.assertRaisesRegex(ValueError, '缺少字段'):
            parse(self.path)

    def test_exact_signed_cents(self):
        self.assertEqual(money('-1,234.50'), -123450)
        for invalid in ('1.234', 'NaN', '1e3', '1,23.00'):
            with self.assertRaises(ValueError):
                money(invalid)

    def test_upload_archive_repeat_and_sub_yuan(self):
        app = App(self.root / 'app', self.root / 'unused')
        file = {'platform': 'cmb', 'name': '招商银行合成.pdf', 'content': base64.b64encode(self.path.read_bytes()).decode()}
        self.assertEqual(app.upload([file])['added'], 4)
        self.assertEqual(app.upload([file])['added'], 0)
        snapshot = app.snapshot()
        self.assertEqual(snapshot['suppressed'], 1)
        self.assertEqual(snapshot['pending'], 3)
        archives = app.archive.catalog()['archives']
        self.assertEqual(len(archives), 2)
        for a in archives:
            f = a['files'][0]
            self.assertEqual((f['platform'], f['integrity'], f['name']), ('cmb', 'ok', '招商银行合成.pdf'))
            self.assertEqual(file_hash(f['path']), file_hash(self.path))

    def test_bank_rows_never_auto_approved_and_sensitive_fields_not_sent(self):
        rows, _ = parse(self.path)
        store = Store(self.root / 'review.db'); data = dataset(rows); store.ingest(data)
        self.assertTrue(all(blockers(r, rows) for r in rows))
        prepared = prepare_review(data, store.snapshot(include_suppressed=True)['items'], CONFIG)
        self.assertNotIn('1234********5678', prepared['body']['input'])
        self.assertNotIn('SYNTHETIC USER', prepared['body']['input'])
        self.assertIn('date_only_midnight_placeholder', prepared['body']['input'])

    def test_bank_booking_lag_flags_wallet_without_auto_merging(self):
        rows, _ = parse(self.path)
        bank = rows[1]
        wallet = row('wallet', 2000, date='2026-09-30 15:00:00')
        self.assertTrue(possible_duplicate(bank, wallet))
        self.assertTrue(possible_duplicate(wallet, bank))
        self.assertTrue(blockers(wallet, [bank, wallet]))
        store = Store(self.root / 'review.db'); store.ingest(dataset([bank, wallet]))
        self.assertEqual(store.snapshot()['pending'], 2)
        self.assertEqual(len(store.snapshot()['items']), 2)

    def test_publish_uses_bank_account_not_wechat(self):
        rows, _ = parse(self.path); bank = rows[1]
        store = Store(self.root / 'review.db'); store.ingest(dataset([bank]))
        store.decide(bank['source_id'], {'action': 'confirm', 'kind': 'expense', 'category': '测试'})
        ez = Ez(self.root, self.root / 'ez')
        ez.backup = Mock(); ez.account = Mock(return_value='bank'); ez.category = Mock(return_value='c')
        ez.request = Mock(return_value={'id': '1'})
        self.assertEqual(ez.publish(store)['posted_now'], 1)
        ez.account.assert_called_once_with('招商银行流水')

    def test_bank_incoming_can_duplicate_confirmed_wallet_refund(self):
        rows, _ = parse(self.path); bank = rows[2]
        expense = row('expense', 3000, date='2026-10-01 00:00:00')
        refund = row('refund', 2000, kind='商户退款', date='2026-10-03 00:00:00')
        store = Store(self.root / 'review.db'); store.ingest(dataset([bank, expense, refund]))
        store.decide('expense', {'action': 'confirm', 'kind': 'expense', 'category': '测试'})
        store.decide('refund', {'action': 'confirm', 'kind': 'refund', 'target': 'expense'})
        store.decide(bank['source_id'], {'action': 'confirm', 'kind': 'duplicate', 'target': 'refund', 'note': '合成：已人工核对退款'})
        self.assertEqual(next(i for i in store.snapshot()['items'] if i['id'] == bank['source_id'])['kind'], 'duplicate')


if __name__ == '__main__':
    unittest.main()
