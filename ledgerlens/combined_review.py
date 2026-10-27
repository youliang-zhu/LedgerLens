"""Joint evidence plans across all uploads. No amount-only merges or AI-made amounts."""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from evalkit.ai import make_request
from evalkit.common import canonical, digest
from .auto_review import EXPENSE_TYPES

VERSION = 'combined-review-v2'
CHUNK_SIZE = 50


def day(r):
    return datetime.strptime(r['datetime'][:10], '%Y-%m-%d').date()


def normalized(value):
    return re.sub(r'[\s（）()·\-]', '', value or '').casefold()


def refund(r):
    return r['direction'] == '收入' and '退款' in r['type']


def card(r):
    if '招商银行' not in r.get('method', ''):
        return None
    numbers = re.findall(r'\d+', r['method'])
    return numbers[-1][-4:] if numbers and len(numbers[-1]) >= 4 else None


def merchant_evidence(bank, wallet):
    a, b = normalized(bank['counterparty']), normalized(wallet['counterparty'])
    if a and a != '/' and a == b:
        return '对方名称一致'
    # Closed vocabulary produces only relationship evidence, never sends names.
    text = normalized(wallet.get('description', '') + wallet['counterparty'])
    for brand in ('美团', '京东', '拼多多', '麦当劳', 'icloud'):
        if brand in a and brand in text:
            return '支付平台／商户品牌一致'
    channels = {'微信转账': ('转账',), '群收款': ('群收款',),
                '微信红包': ('微信红包（单发）', '微信红包（群红包）')}
    if bank['counterparty'] in channels and wallet['platform'] == 'wechat' and wallet['type'] in channels[bank['counterparty']]:
        return '支付渠道类型一致'
    return None


def bank_candidates(bank, records):
    if bank['type'] not in ('快捷支付', '银联快捷支付') or bank['status'] != '已记账' or not card(bank):
        return []
    return [r for r in records if r['platform'] in ('wechat', 'alipay')
            and card(r) == card(bank) and r['amount_cents'] == bank['amount_cents']
            and r['direction'] == bank['direction'] and 0 <= (day(bank) - day(r)).days <= 3
            and not any(s in r['status'] for s in ('失败', '关闭', '未支付', '撤销'))]


def refund_expected(r):
    if r['status'] == '已全额退款':
        return r['amount_cents']
    match = re.fullmatch(r'已退款\([¥￥](\d+)\.(\d{2})\)', r['status'])
    return int(match[1]) * 100 + int(match[2]) if match else None


def plans(items):
    records = [i['raw'] for i in items if i['raw']['amount_cents'] >= 100]
    by_id = {r['source_id']: r for r in records}
    result = {sid: {'kind': 'unknown', 'target': '', 'category': '', 'evidence': [],
                    'blockers': []} for sid in by_id}
    # Prefer the wallet as the accounting record; bank remains supporting evidence.
    candidates, strong = {}, {}
    for b in records:
        if b['platform'] != 'cmb':
            continue
        candidates[b['source_id']] = bank_candidates(b, records)
        strong[b['source_id']] = [w for w in candidates[b['source_id']] if merchant_evidence(b, w)]
    reverse = Counter(w['source_id'] for ws in strong.values() for w in ws)
    links = {bid: ws[0]['source_id'] for bid, ws in strong.items()
             if len(ws) == 1 and reverse[ws[0]['source_id']] == 1}
    # Refund links require either an original order identifier or a unique
    # refunded-status + counterparty + expected amount + chronological match.
    refunds = defaultdict(list)
    refund_links = {}
    for r in records:
        if not refund(r) or r['status'] not in ('已全额退款', '退款成功', '交易成功', '已退款'):
            continue
        matches = []
        for o in records:
            if (o['platform'] != r['platform'] or o['direction'] != '支出'
                    or o['datetime'] > r['datetime'] or o['amount_cents'] < r['amount_cents']):
                continue
            oid = o.get('transaction_id', '')
            order = len(oid) >= 10 and oid in r.get('transaction_id', '')
            expected = refund_expected(o)
            state_match = (expected == r['amount_cents'] and 0 <= (day(r) - day(o)).days <= 7
                           and normalized(r['counterparty']) not in ('', '/')
                           and normalized(o['counterparty']) == normalized(r['counterparty']))
            if order or state_match:
                matches.append(o)
        if len(matches) == 1:
            refund_links[r['source_id']] = matches[0]['source_id']
            refunds[matches[0]['source_id']].append(r)

    for r in records:
        sid = r['source_id']; p = result[sid]
        if r['platform'] == 'cmb':
            if sid in links:
                target = by_id[links[sid]]
                p.update(kind='duplicate', target=target['source_id'])
                p['evidence'] = ['同卡尾号、同金额、同方向、记账滞后不超过 3 天',
                                 merchant_evidence(r, target), '双向唯一匹配；保留支付平台流水']
            elif r['type'] in ('代发工资', '一网通支付鼓励金') and r['direction'] == '收入' and r['status'] == '已记账':
                p.update(kind='income', category='工资' if r['type'] == '代发工资' else '其他收入')
                p['evidence'] = ['银行摘要明确为工资／支付奖励，方向为收入，状态已记账']
            else:
                p['blockers'] = ['银行流水缺少唯一对应支付记录或实际用途；需补充对应账单／用途']
            continue
        ordinary = r['type'] in EXPENSE_TYPES and r['direction'] == '支出'
        # Exact, short source memo; do not infer purposes from arbitrary narrative.
        rent = (r['type'] == '转账' and r['direction'] == '支出'
                and r.get('description', '').strip() in ('转账备注:房租', '转账备注：房租')
                and r['status'] == '对方已收钱')
        if refund(r):
            target = refund_links.get(sid)
            if target and by_id[target]['type'] in EXPENSE_TYPES:
                p.update(kind='refund', target=target)
                p['evidence'] = ['原消费退款状态／订单关联、对方、金额及先后时间共同匹配']
            else:
                p['blockers'].append('退款缺少唯一原消费或原交易用途未明；需原消费记录／退款订单详情')
            if r['status'] not in ('已全额退款', '退款成功', '交易成功', '已退款'):
                p['blockers'].append('退款入账状态不明确；需退款完成凭证')
        elif ordinary or rent:
            p.update(kind='expense', category='住房物业' if rent else
                     r['type'] if r['platform'] == 'alipay' else '其他支出')
            if rent:
                p['evidence'].append('原始转账备注明确为房租且对方已收钱')
            elif r['status'] in ('支付成功', '交易成功'):
                p['evidence'].append('平台明确标注成功的商户消费')
            elif refund_expected(r) is not None:
                expected = refund_expected(r)
                linked_total = sum(x['amount_cents'] for x in refunds[sid])
                if expected < 100:
                    p['evidence'].append('原消费保留全额；小于 1 元退款按用户规则屏蔽')
                elif linked_total == expected:
                    p['evidence'].append('原消费保留全额，退款另行关联抵扣')
                else:
                    p['blockers'].append('退款状态与已找到的退款金额不完整；需退款明细')
            else:
                p['blockers'].append('交易状态不明确；需交易详情')
        else:
            p['blockers'].append('转账、红包、群收款、扫码或亲属卡的用途未明；需说明消费／自有转账／收入')
        if not r.get('counterparty') or r['counterparty'] == '/':
            p['blockers'].append('缺少交易对方')

    # Do not let one ambiguous match contaminate unrelated purchases at a merchant.
    for r in records:
        sid = r['source_id']; p = result[sid]
        if r['platform'] == 'cmb':
            continue
        for b, ws in candidates.items():
            if any(w['source_id'] == sid for w in ws) and b not in links:
                p['blockers'].append('银行候选匹配不唯一或商户证据不足；需交易详情')
        for o in records:
            if o['source_id'] == sid or o['platform'] == 'cmb' or o['amount_cents'] != r['amount_cents']:
                continue
            if r['direction'] != o['direction'] or refund(r) or refund(o):
                continue
            order = r.get('merchant_id') not in ('', '/', None) and r.get('merchant_id') == o.get('merchant_id')
            seconds = abs((datetime.fromisoformat(r['datetime']) - datetime.fromisoformat(o['datetime'])).total_seconds())
            close = (normalized(r['counterparty']) == normalized(o['counterparty'])
                     and seconds <= (120 if r['platform'] != o['platform'] else 0))
            if order or close:
                p['blockers'].append('疑似支付平台间重复或同秒重复；需订单详情')
        if p['kind'] == 'refund':
            original = by_id[p['target']]
            if sum(x['amount_cents'] for x in refunds[p['target']]) > original['amount_cents']:
                p['blockers'].append('累计退款超过原消费')
        p['blockers'] = list(dict.fromkeys(p['blockers']))
    # Dependency cannot be silently repurposed when a human classified the original.
    indexed = {i['id']: i for i in items}
    for sid, p in result.items():
        if p['kind'] == 'refund':
            target = indexed[p['target']]
            if (target['approval_source'] == 'human' and target['kind'] != 'expense') or result[p['target']]['blockers']:
                p['blockers'].append('原消费用途／状态需先确认')
    return result


def context(items):
    records = sorted((i['raw'] for i in items if i['raw']['amount_cents'] >= 100), key=lambda r: r['source_id'])
    data = {'schema_version': 1, 'records': records, 'sources': [], 'scope': 'all_imported_sources'}
    return {'dataset_id': digest(data), **data}


def prepare(data, items, config, target_ids):
    candidate = {'dataset_id': data['dataset_id'], 'candidate_id': VERSION, 'phase': 'initial', 'entries': []}
    prepared = make_request(data, candidate, None, config)
    payload = json.loads(prepared['body']['input'])
    local = plans(items)
    indexed = {i['id']: i for i in items}
    for r in payload['records']:
        r['proposal'] = local[r['source_id']]
        r['review_state'] = indexed[r['source_id']]['state']
        r['confirmed_kind'] = indexed[r['source_id']]['kind'] if r['review_state'] in ('approved', 'posted', 'resolved') else None
        r['time_precision'] = 'date' if r['platform'] == 'cmb' else 'second'
    for key in ('entries', 'truth', 'rules', 'computed_totals', 'reported_totals'):
        payload.pop(key, None)
    payload.update(policy=VERSION, target_ids=target_ids,
                   scope_limits=['All imported sources supplied jointly; no claim to cover unuploaded transactions'],
                   task='Review only target_ids using all records as cross-platform context. JSON required.')
    prompt = (Path(__file__).resolve().parent.parent / 'prompts' / 'combined-review-v2.txt').read_text(encoding='utf-8')
    prepared['body'].update(instructions=prompt, input=canonical(payload))
    prepared.update(prompt_version=VERSION, prompt_hash=digest(prompt), body_hash=digest(prepared['body']),
                    comparison_config_hash=digest({'model': config['model'], 'protocol': config['protocol'],
                       'endpoint': config['endpoint'], 'max_output_tokens': prepared['body']['max_output_tokens'], 'prompt': prompt}))
    return prepared


def validate(value, prepared):
    if not isinstance(value, dict) or set(value) != {'decisions', 'coverage_gaps'}:
        raise ValueError('Invalid combined review schema')
    targets = set(json.loads(prepared['body']['input'])['target_ids'])
    if not isinstance(value['decisions'], list) or not isinstance(value['coverage_gaps'], list):
        raise ValueError('Expected lists')
    seen = set()
    for d in value['decisions']:
        if not isinstance(d, dict) or set(d) != {'source_id', 'decision', 'kind', 'target', 'reason'}:
            raise ValueError('Invalid combined decision')
        if not isinstance(d['source_id'], str) or d['source_id'] not in targets or d['source_id'] in seen:
            raise ValueError('Unknown or repeated decision')
        if d['decision'] not in ('approve', 'human') or d['kind'] not in ('expense', 'income', 'refund', 'duplicate', 'unknown'):
            raise ValueError('Invalid decision enum')
        if not isinstance(d['target'], str) or not isinstance(d['reason'], str) or not 1 <= len(d['reason'].strip()) <= 1000:
            raise ValueError('Invalid target/reason')
        seen.add(d['source_id'])
    for gap in value['coverage_gaps']:
        if not isinstance(gap, dict) or set(gap) != {'source_ids', 'reason'}:
            raise ValueError('Coverage gaps must identify affected records')
        if (not isinstance(gap['source_ids'], list) or not gap['source_ids']
                or any(not isinstance(s, str) or s not in targets for s in gap['source_ids'])
                or not isinstance(gap['reason'], str) or not gap['reason'].strip()):
            raise ValueError('Invalid scoped gap')
    return 'completed_with_gaps' if targets != seen or value['coverage_gaps'] else 'completed_not_a_pass'
