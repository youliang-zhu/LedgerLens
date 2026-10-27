"""Opt-in native integration test, isolated synthetic ledger only; no cloud API."""
import argparse
import json
import socket
import sys
import tempfile
import urllib.request
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledgerlens.app import App
from ledgerlens.ez import local_open
from evalkit.common import digest

urllib.request.urlopen = local_open


def run(runtime, root):
    app = App(root, runtime, 18183, 18184)
    rows = []
    for sid, amount, date, typ in [('synthetic-expense', 10000, '2026-09-01 12:00:00', '商户消费'),
                                  ('synthetic-refund', 2500, '2026-09-02 12:00:00', '商户退款'),
                                  ('synthetic-pending', 30000, '2026-09-03 12:00:00', '转账'),
                                  ('synthetic-small', 99, '2026-09-04 12:00:00', '商户消费')]:
        rows.append({'source_id': sid, 'platform': 'wechat', 'source_row': 19, 'datetime': date,
             'amount_cents': amount, 'direction': '支出', 'counterparty': 'SYNTHETIC', 'type': typ,
             'status': '支付成功', 'description': 'SYNTHETIC', 'method': '零钱', 'transaction_id': sid, 'raw': {}})
    payload = {'schema_version': 1, 'records': rows, 'sources': []}
    data = {'dataset_id': digest(payload), **payload}
    try:
        app.start()
        app.store.ingest(data)
        # Previously approved sub-yuan rows must also stay out of the native ledger.
        app.store.set_state('synthetic-small', 'approved')
        assert app.store.snapshot()['suppressed'] == 1
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 0
        app.store.decide(rows[0]['source_id'], {'action': 'confirm', 'kind': 'expense', 'category': '测试消费'})
        app.store.decide(rows[1]['source_id'], {'action': 'confirm', 'kind': 'refund', 'target': rows[0]['source_id']})
        assert app.ez.publish(app.store)['posted_now'] == 2
        assert app.store.ingest(data)['added'] == 0
        assert app.ez.publish(app.store)['posted_now'] == 0
        exported = app.ez.request('/v1/transactions/list/all.json?start_time=1788192000&end_time=1790784000')
        assert len(exported) == 2, type(exported)
        assert sum(x['sourceAmount'] for x in exported) == 7500
        # Simulate an older app having posted a sub-yuan flow before filtering existed.
        legacy = app.ez.request('/v1/transactions/add.json', {
            'type': 3, 'categoryId': app.ez.category('expense', '测试消费'),
            'time': 1788508800, 'utcOffset': 480,
            'sourceAccountId': app.ez.account('微信流水'), 'destinationAccountId': '0',
            'sourceAmount': 99, 'destinationAmount': 0, 'hideAmount': False,
            'tagIds': [], 'pictureIds': [], 'comment': '[LL:synthetic-small] SYNTHETIC',
            'clientSessionId': 'synthetic-legacy-small'})
        app.store.set_state('synthetic-small', 'posted', legacy['id'])
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 3
        assert app.ez.suppress_existing(app.store) == 1
        assert app.ez.suppress_existing(app.store) == 0
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 2
        assert len(app.store.snapshot(include_suppressed=True)['items']) == 4
        assert list((Path(root) / 'backups').glob('review-*.db'))
        print('Legacy sub-yuan PASS: backed up, soft-deleted from native statistics; source retained; repeat safe')
        assert app.store.snapshot()['pending'] == 1
        assert app.store.snapshot()['incomplete']
        base = 'http://127.0.0.1:18183'
        try:
            urllib.request.urlopen(base + '/ll/state')
            raise AssertionError('Unauthenticated access accepted')
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
        request = urllib.request.Request(base + '/ll/session', json.dumps({'key': app.secret}).encode(),
                    {'Content-Type': 'application/json', 'X-LedgerLens': '1'})
        with urllib.request.urlopen(request) as response:
            cookie = response.headers['Set-Cookie'].split(';')[0]
        request = urllib.request.Request(base + '/ll/state', headers={'Cookie': cookie})
        with urllib.request.urlopen(request) as response:
            assert json.load(response)['posted'] == 2
        with urllib.request.urlopen(urllib.request.Request(base + '/ll/ez-session', headers={'Cookie': cookie})) as response:
            front = json.load(response)
        headers = {'Cookie': cookie, 'Authorization': 'Bearer ' + front['token'],
                   'Origin': base, 'Content-Type': 'application/json',
                   'X-Timezone-Offset': '480', 'X-Timezone-Name': 'Asia/Shanghai'}
        try:
            with urllib.request.urlopen(urllib.request.Request(base + '/api/v1/tokens/refresh.json', b'{}', headers)) as response:
                refreshed = json.load(response)['result']
        except urllib.error.HTTPError as exc:
            error = json.load(exc)
            raise AssertionError({k: error.get(k) for k in ('error', 'error_type', 'errorCode', 'errorMessage')}) from None
        if refreshed.get('newToken'):
            headers['Authorization'] = 'Bearer ' + refreshed['newToken']
            with urllib.request.urlopen(urllib.request.Request(base + '/api/v1/tokens/revoke.json',
                    json.dumps({'tokenId': refreshed['oldTokenId']}).encode(), headers)) as response:
                assert json.load(response)['success']
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 2
        with urllib.request.urlopen(urllib.request.Request(base + '/api/v1/transactions/statistics.json?use_transaction_timezone=true', headers=headers)) as response:
            assert json.load(response)['success']
        print('Dashboard auth PASS: refresh/revoke works; adapter token remains usable; statistics returns successfully')
        for path in ('/api/v1/transactions/add.json', '/ll/decision'):
            try:
                urllib.request.urlopen(urllib.request.Request(base + path, b'{}', {'Cookie': cookie, 'Origin': 'https://evil.invalid'}))
                raise AssertionError('Cross-origin write accepted')
            except urllib.error.HTTPError as exc:
                assert exc.code == 403
        print('Native PASS: 2 confirmed rows; net expense 75.00; 1 pending excluded; approved 0.99 suppressed; repeat adds 0; auth/CSRF enforced')
    finally:
        app.stop()
    for port in (18183, 18184):
        with socket.socket() as sock:
            assert sock.connect_ex(('127.0.0.1', port)) != 0
    print('Lifecycle PASS: owned ports released on stop')
    # Restart the same ledger; mapping reuse and persisted decisions must survive.
    app = App(root, runtime, 18183, 18184)
    try:
        app.start()
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 2
        assert app.ez.publish(app.store)['posted_now'] == 0
        print('Restart PASS: decisions and native rows retained without duplicates')
    finally:
        app.stop()


def run_bank(runtime):
    root = Path(tempfile.mkdtemp(prefix='ledgerlens-bank-native-'))
    app = App(root, runtime, 18183, 18184)
    record = {'source_id': 'C-synthetic-bank', 'platform': 'cmb', 'source_row': 1, 'source_page': 1,
              'datetime': '2026-10-01 00:00:00', 'time_precision': 'date', 'amount_cents': 1234,
              'direction': '支出', 'counterparty': 'SYNTHETIC BANK MERCHANT', 'type': '快捷支付',
              'status': '已记账', 'description': 'SYNTHETIC', 'method': '招商银行 SYNTHETIC',
              'transaction_id': 'C-synthetic-bank', 'merchant_id': '', 'raw': {}}
    data = {'schema_version': 1, 'records': [record], 'sources': []}
    data['dataset_id'] = digest(data)
    try:
        app.start()
        app.store.ingest(data)
        assert app.ez.publish(app.store)['posted_now'] == 0
        app.store.decide(record['source_id'], {'action': 'confirm', 'kind': 'expense', 'category': '测试消费'})
        assert app.ez.publish(app.store)['posted_now'] == 1
        assert '招商银行流水' in app.ez.accounts and '微信流水' not in app.ez.accounts
        assert app.store.ingest(data)['added'] == 0
        assert app.ez.publish(app.store)['posted_now'] == 0
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 1
        print('Bank native PASS: pending stays out; manually confirmed 12.34 uses CMB account; repeat adds 0')
    finally:
        app.stop()


def run_joint(runtime):
    from ledgerlens.combined_review import context, prepare
    root = Path(tempfile.mkdtemp(prefix='ledgerlens-joint-native-'))
    app = App(root, runtime, 18183, 18184)
    expense = {'source_id': 'joint-expense', 'platform': 'wechat', 'source_row': 1,
               'datetime': '2026-10-01 12:00:00', 'amount_cents': 10000, 'direction': '支出',
               'counterparty': 'SYNTHETIC', 'type': '商户消费', 'status': '已退款(¥25.00)',
               'description': 'SYNTHETIC', 'method': '招商银行储蓄卡(1234)',
               'transaction_id': 'joint-expense', 'merchant_id': '', 'raw': {}}
    refund = {**expense, 'source_id': 'joint-refund', 'transaction_id': 'joint-refund', 'amount_cents': 2500,
              'datetime': '2026-10-01 13:00:00', 'type': '商户退款', 'direction': '收入', 'status': '已全额退款'}
    bank = {**expense, 'source_id': 'joint-bank', 'transaction_id': 'joint-bank', 'platform': 'cmb',
            'type': '快捷支付', 'status': '已记账', 'method': '招商银行 ****1234', 'datetime': '2026-10-01 00:00:00'}
    rows = [expense, refund, bank,
            {**bank, 'source_id': 'joint-bank-refund', 'amount_cents': 2500, 'direction': '收入'},
            {**bank, 'source_id': 'joint-salary', 'amount_cents': 50000, 'direction': '收入', 'type': '代发工资'},
            {**expense, 'source_id': 'joint-unknown', 'amount_cents': 7777, 'type': '转账', 'status': '对方已收钱'}]
    try:
        app.start()
        for record in rows:
            data = {'schema_version': 1, 'records': [record], 'sources': []}
            app.store.ingest({'dataset_id': digest(data), **data})
        items = app.store.snapshot()['items']
        prepared = prepare(context(items), items, {'protocol': 'responses', 'endpoint': 'https://example.invalid/v1/responses',
                           'model': 'synthetic', 'key_env': 'UNUSED_KEY'}, [i['id'] for i in items])
        payload = json.loads(prepared['body']['input'])
        result = {'dataset_id': prepared['dataset_id'], 'body_hash': prepared['body_hash'], 'status': 'completed_not_a_pass',
                  'model_identity': 'matches', 'review': {'coverage_gaps': [], 'decisions': [
                      {'source_id': r['source_id'], 'decision': 'approve', 'kind': r['proposal']['kind'],
                       'target': r['proposal']['target'], 'reason': 'Synthetic test'} for r in payload['records']]}}
        assert app.store.apply_combined_review(result, prepared)['auto_approved'] == 5
        assert app.ez.publish(app.store)['posted_now'] == 3
        snap = app.store.snapshot()
        assert snap['pending'] == 1 and sum(i['state'] == 'resolved' for i in snap['items']) == 2
        assert app.ez.request('/v1/transactions/count.json')['totalCount'] == 3
        totals = app.ez.request('/v1/transactions/amounts.json?use_transaction_timezone=true&query=thisMonth_1790784000_1793462399')['thisMonth']['amounts']
        assert len(totals) == 1 and int(totals[0]['incomeAmount']) == 50000 and int(totals[0]['expenseAmount']) == 7500
        monthly = app.ez.month_totals('2026-10')
        assert (monthly['income'], monthly['expense'], monthly['net']) == (50000, 7500, 42500)
        assert app.ez.month_totals('2026-09')['net'] == 0
        # Calendar uses monthly items + account/category maps, unlike overview totals.
        calendar = app.ez.request('/v1/transactions/list/by_month.json?year=2026&month=10&type=0&trim_account=true&trim_category=true&trim_tag=true')
        assert len(calendar['items']) == 3
        accounts = app.ez.request('/v1/accounts/list.json?visible_only=false')
        assert any(a['name'] == '招商银行流水' for a in accounts)
        assert app.ez.publish(app.store)['posted_now'] == 0
        print('Joint native PASS: expense/refund/salary posted once; two bank copies resolved; unknown transfer pending; October overview/calendar and new bank account verified; repeat safe')
    finally:
        app.stop()


if __name__ == '__main__':
    p = argparse.ArgumentParser(); p.add_argument('--runtime', required=True); args = p.parse_args()
    root = tempfile.mkdtemp(prefix='ledgerlens-native-')
    run(args.runtime, root)
    run_bank(args.runtime)
    run_joint(args.runtime)
    print('Synthetic evidence retained:', root)
