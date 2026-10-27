"""Fail-closed desktop review policy; AI never supplies amounts or source edits."""
import json
from datetime import datetime
from pathlib import Path

from evalkit.ai import make_request
from evalkit.common import canonical, digest

VERSION = 'desktop-review-v1'
EXPENSE_TYPES = {'商户消费', '餐饮美食', '日用百货', '交通出行', '服饰装扮', '数码电器',
                 '生活服务', '住房物业', '医疗健康', '文化休闲', '教育培训', '运动户外',
                 '美容美发', '爱车养车', '酒店旅游'}
RISK_WORDS = ('转账', '红包', '提现', '充值', '还款', '收款', '代付', '退款', '退货',
              '报销', '分摊', '借款', '贷款', '理财', '基金', '证券', '手续费')


def possible_duplicate(a, b):
    if a['source_id'] == b['source_id'] or a['amount_cents'] != b['amount_cents']:
        return False
    if 'cmb' in (a['platform'], b['platform']):
        # Bank booking dates can lag wallet payment dates. This is a question,
        # never proof of a duplicate, and does not assume merchant names match.
        days = abs((datetime.strptime(a['datetime'][:10], '%Y-%m-%d') - datetime.strptime(b['datetime'][:10], '%Y-%m-%d')).days)
        return days <= 3
    return a['datetime'][:10] == b['datetime'][:10] and (a['platform'] != b['platform'] or a.get('counterparty') == b.get('counterparty'))


def blockers(record, all_records):
    if type(record.get('amount_cents')) is not int or record['amount_cents'] < 100:
        return ['小于 1 元或金额无效，不自动审核']
    reasons = []
    if record['platform'] == 'cmb':
        reasons.append('银行记账日期不含时分秒／订单号，须核对与微信支付宝的重复扣款、转账及退款')
    if record['direction'] != '支出' or record['type'] not in EXPENSE_TYPES:
        reasons.append('不是类型明确的日常商户消费，需核对实际用途')
    if record['status'] not in ('支付成功', '交易成功'):
        reasons.append('交易状态需要人工核对')
    if not record.get('counterparty') or record['counterparty'] == '/':
        reasons.append('缺少交易对方')
    if any(w in ' '.join(str(record.get(k, '')) for k in ('type', 'description', 'counterparty', 'method', 'status')) for w in RISK_WORDS):
        reasons.append('涉及转账、退款或其他用途歧义')
    for other in all_records:
        if other['source_id'] == record['source_id'] or other['amount_cents'] < 100:
            continue
        same_party = other.get('counterparty') == record.get('counterparty')
        cross_platform = other['platform'] != record['platform']
        merchant_id = record.get('merchant_id')
        same_order = merchant_id not in (None, '', '/') and merchant_id == other.get('merchant_id')
        if same_order or possible_duplicate(record, other):
            reasons.append('存在疑似重复流水，不能自动合并或确认')
        is_refund = '退款' in other['type'] or '退款' in other['status']
        tid = record.get('transaction_id', '')
        if is_refund and (same_party or (len(tid) >= 10 and tid in other.get('transaction_id', ''))):
            reasons.append('存在潜在关联退款，需要人工核对')
    return list(dict.fromkeys(reasons))


def prepare_review(data, items, config):
    candidate = {'dataset_id': data['dataset_id'], 'candidate_id': 'LedgerLens-review', 'phase': 'initial',
                 'entries': [{'entry_id': r['source_id'], 'source_ids': [r['source_id']],
                              'kind': 'pending', 'amount_cents': r['amount_cents'], 'refund_allocations': []}
                             for r in data['records']]}
    prepared = make_request(data, candidate, None, config)  # Reuse tested privacy sanitizer.
    payload = json.loads(prepared['body']['input'])
    payload['records'] = [r for r in payload['records'] if r['amount_cents'] >= 100]
    sent_ids = {r['source_id'] for r in payload['records']}
    payload['identifier_relationships'] = [r for r in payload['identifier_relationships']
        if r['source_id'] in sent_ids and r['contains_transaction_id_of'] in sent_ids]
    all_records = [i['raw'] for i in items]
    by_id = {i['id']: i for i in items}
    raw_by_id = {r['source_id']: r for r in data['records']}
    for r in payload['records']:
        item = by_id[r['source_id']]
        r['rule_blockers'] = blockers(raw_by_id[r['source_id']], all_records)
        r['proposed_kind'] = item['kind']
        if raw_by_id[r['source_id']].get('time_precision') == 'date':
            r['time_precision'] = 'date_only_midnight_placeholder'
    # Desktop policy is not the historical experimental rules/period.
    for key in ('entries', 'truth', 'rules', 'computed_totals', 'reported_totals'):
        payload.pop(key, None)
    payload['scope_limits'] = ['Only uploaded sources are covered; bank booking dates are not exact payment times; no automatic bank-wallet merging']
    payload['policy'] = VERSION
    payload['task'] = 'Return explicit per-record JSON decisions; absence of findings is not approval.'
    prompt = (Path(__file__).resolve().parent.parent / 'prompts' / 'desktop-review-v1.txt').read_text(encoding='utf-8')
    prepared['body'].update(instructions=prompt, input=canonical(payload))
    # Retain JSON mode for the already-configured Responses-compatible provider;
    # validate every key/type/reference locally rather than trusting JSON alone.
    prepared.update(prompt_version=VERSION, prompt_hash=digest(prompt), body_hash=digest(prepared['body']),
                    comparison_config_hash=digest({'model': config['model'], 'protocol': config['protocol'],
                        'endpoint': config['endpoint'], 'max_output_tokens': prepared['body']['max_output_tokens'], 'prompt': prompt}))
    return prepared


def validate_review(value, prepared):
    if not isinstance(value, dict) or set(value) != {'decisions', 'coverage_gaps'}:
        raise ValueError('Invalid desktop review schema')
    if not isinstance(value['decisions'], list) or not isinstance(value['coverage_gaps'], list):
        raise ValueError('Review fields must be lists')
    if any(not isinstance(g, str) or not g.strip() for g in value['coverage_gaps']):
        raise ValueError('Invalid coverage gap')
    ids = {r['source_id'] for r in json.loads(prepared['body']['input'])['records']}
    seen = set()
    for d in value['decisions']:
        if not isinstance(d, dict) or set(d) != {'source_id', 'decision', 'kind', 'reason'}:
            raise ValueError('Invalid decision schema')
        if not isinstance(d['source_id'], str) or d['source_id'] not in ids or d['source_id'] in seen:
            raise ValueError('Unknown or repeated source')
        seen.add(d['source_id'])
        if d['decision'] not in ('approve', 'human') or d['kind'] not in ('expense', 'income', 'refund', 'transfer', 'excluded', 'duplicate', 'unknown'):
            raise ValueError('Invalid decision enum')
        if not isinstance(d['reason'], str) or not 1 <= len(d['reason'].strip()) <= 1000:
            raise ValueError('Decision requires concise evidence')
    return 'completed_with_gaps' if seen != ids or value['coverage_gaps'] else 'completed_not_a_pass'
