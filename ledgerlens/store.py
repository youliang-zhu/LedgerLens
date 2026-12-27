"""Durable source evidence and explicit human decisions; amounts are integer cents."""
import json
import re
import sqlite3
from contextlib import contextmanager
from contextlib import closing
from datetime import datetime
from pathlib import Path

from evalkit.common import canonical, digest, now
from .auto_review import VERSION, blockers, validate_review, possible_duplicate
from . import combined_review as joint
from .taxonomy import INCOME_CATEGORIES, EXPENSE_CATEGORIES, normalize, suggest as suggest_category

KINDS = {'expense', 'income', 'refund', 'transfer', 'excluded', 'duplicate', 'rebate'}


def valid_month(month):
    if not isinstance(month, str) or not re.fullmatch(r'(19\d{2}|20\d{2}|2100)-(0[1-9]|1[0-2])', month):
        raise ValueError('月份格式应为 YYYY-MM（1900–2100 年）')
    return month


def suppressed(record):
    """User policy: ignore sub-yuan flows, including refunds; retain evidence."""
    return abs(record['amount_cents']) < 100


def suggestion(r):
    kind = 'expense' if r['direction'] == '支出' else 'income' if r['direction'] == '收入' else 'excluded'
    hints = []
    if r['platform'] == 'cmb':
        hints.append('银行扣款可能与微信／支付宝重复。先确认是否为同笔交易，再标为重复并关联保留记录；不能仅凭金额相同合并。')
        hints.append('原表只有记账日期，00:00:00 仅是兼容存储占位，不是实际交易时间；系统来源编号不是银行订单号。')
        if r['direction'] == '收入':
            hints.append('银行入账可能为收入、退款或自有转账，请核对后选择类型。')
    if '退款' in r['type']:
        kind = 'refund'
        hints.append('退款：请选择原消费，不能仅凭金额相同关联。')
    elif '退款' in r['status']:
        hints.append('原消费带退款状态：保留原金额，退款应另行关联，避免抵扣两次。')
    if any(x in r['type'] + r['description'] for x in ('转账', '红包', '提现', '充值', '还款', '收款', '代付')):
        hints.append('请确认实际用途：他人转账可能是消费或收入，只有自有账户转移才选自有转账。')
    if r['direction'] not in ('收入', '支出'):
        hints.append('来源标记不计收支，不代表一定无需统计；请确认用途。')
    if r['status'] not in ('支付成功', '交易成功', '已收钱', '已到账'):
        hints.append('请核对交易状态：' + r['status'])
    return kind, hints


def identity(r):
    return digest({k: r.get(k) for k in ('platform', 'transaction_id', 'datetime', 'amount_cents',
                  'direction', 'counterparty', 'type', 'status', 'method', 'description')})


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS items (
                    id TEXT PRIMARY KEY, raw TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    kind TEXT NOT NULL, category TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
                    hints TEXT NOT NULL, ez_id TEXT, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    n INTEGER PRIMARY KEY, item_id TEXT, action TEXT NOT NULL,
                    payload TEXT NOT NULL, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, ai TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS combined_reviews (
                    request_hash TEXT PRIMARY KEY, dataset_id TEXT NOT NULL,
                    ai TEXT NOT NULL, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS monthly_notes (
                    month TEXT PRIMARY KEY, text TEXT NOT NULL,
                    revision INTEGER NOT NULL, updated TEXT NOT NULL);
            ''')
            columns = {r['name'] for r in db.execute('PRAGMA table_info(items)')}
            for column in ('approval_source', 'review_reason', 'review_policy'):
                if column not in columns:
                    db.execute(f"ALTER TABLE items ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE items SET approval_source='human' WHERE approval_source='' AND id IN (SELECT item_id FROM events WHERE action IN ('confirm','edit','defer'))")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def event(self, db, sid, action, payload):
        db.execute('INSERT INTO events(item_id,action,payload,created) VALUES(?,?,?,?)',
                   (sid, action, canonical(payload), now()))

    def month_note(self, month):
        valid_month(month)
        with self.db() as db:
            row = db.execute('SELECT * FROM monthly_notes WHERE month=?', (month,)).fetchone()
        return dict(row) if row else {'month': month, 'text': '', 'revision': 0, 'updated': None}

    def save_month_note(self, month, text, revision):
        valid_month(month)
        if not isinstance(text, str) or len(text) > 5000:
            raise ValueError('本月总结最多 5000 字')
        if type(revision) is not int or revision < 0:
            raise ValueError('总结版本无效，请重新读取')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT revision FROM monthly_notes WHERE month=?', (month,)).fetchone()
            if revision != (old['revision'] if old else 0):
                raise ValueError('其他窗口已更新本月总结；当前文字已保留，请复制后重新读取，避免覆盖')
            result = {'month': month, 'text': text, 'revision': revision + 1, 'updated': now()}
            db.execute('INSERT INTO monthly_notes VALUES(?,?,?,?) ON CONFLICT(month) DO UPDATE SET text=excluded.text,revision=excluded.revision,updated=excluded.updated',
                       (month, text, result['revision'], result['updated']))
        return result

    def backup(self):
        import secrets
        folder = self.path.parent / 'backups'
        folder.mkdir(exist_ok=True)
        path = folder / ('review-' + secrets.token_hex(12) + '.db')
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        return path

    def ingest(self, data, historical_review=None):
        records = data['records']
        if len({r['source_id'] for r in records}) != len(records):
            raise ValueError('同一批次存在重复来源编号，未导入。')
        added = 0
        with self.db() as db:
            for r in records:
                old = db.execute('SELECT fingerprint FROM items WHERE id=?', (r['source_id'],)).fetchone()
                if old and old['fingerprint'] != identity(r):
                    raise ValueError('同一交易编号的内容发生变化，整批未导入。请保留两份账单核对：' + r['source_id'])
            for r in records:
                kind, hints = suggestion(r)
                if db.execute('SELECT 1 FROM items WHERE id=?', (r['source_id'],)).fetchone():
                    continue
                # Similarity only raises a question. It never merges records.
                for prior in db.execute('SELECT id,raw FROM items'):
                    other = json.loads(prior['raw'])
                    if possible_duplicate(r, other):
                        hints.append('同金额且日期接近的另一条记录，请核对是否重复（不是自动合并依据）：' + prior['id'])
                hints.append('可运行 AI 审核：明确的普通消费自动确认，不确定的留给人工。')
                category = suggest_category(r) if kind == 'expense' else (
                    '其他收入' if kind == 'income' else '其他')
                db.execute('INSERT INTO items(id,raw,fingerprint,kind,category,hints,updated) VALUES(?,?,?,?,?,?,?)',
                           (r['source_id'], canonical(r), identity(r), kind, category, canonical(hints), now()))
                self.event(db, r['source_id'], 'source_added', {'dataset': data['dataset_id']})
                added += 1
            db.execute('INSERT OR IGNORE INTO batches VALUES(?,?,?)',
                       (data['dataset_id'], canonical(data), canonical({'status': 'not_run'})))
            self._recheck_auto(db)
        if historical_review:
            self.apply_ai(data['dataset_id'], historical_review, historical=True)
        return {'added': added, 'skipped': len(records) - added, 'batch_id': data['dataset_id']}

    def _recheck_auto(self, db):
        rows = list(db.execute('SELECT * FROM items'))
        records = [json.loads(r['raw']) for r in rows]
        combined = joint.plans([{**dict(r), 'raw': record} for r, record in zip(rows, records)])
        for item, record in zip(rows, records):
            if item['approval_source'] != 'ai' or item['state'] != 'approved':
                continue
            if item['review_policy'] == joint.VERSION:
                proposal = combined.get(item['id'])
                reasons = list(proposal['blockers']) if proposal else ['来源已屏蔽']
                if proposal and (proposal['kind'], proposal['target']) != (item['kind'], item['target']):
                    reasons.append('联合关联证据已变化')
            else:
                reasons = blockers(record, records)
            if reasons:
                reason = '新增或更新证据触发复核：' + '；'.join(reasons)
                db.execute("UPDATE items SET state='pending',review_reason=?,updated=? WHERE id=?", (reason, now(), item['id']))
                self.event(db, item['id'], 'auto_reopened', {'reason': reason})

    def recheck_auto(self):
        with self.db() as db:
            self._recheck_auto(db)

    def apply_auto_review(self, batch_id, result, prepared):
        """Only fresh, explicit API decisions plus local gates can approve rows."""
        if (prepared.get('prompt_version') != VERSION or prepared.get('dataset_id') != batch_id
                or result.get('dataset_id') != batch_id or result.get('historical')
                or prepared.get('body_hash') != digest(prepared.get('body'))
                or result.get('body_hash') != prepared['body_hash']):
            raise ValueError('自动审核证据不匹配')
        review = result.get('review')
        valid = result.get('status') == 'completed_not_a_pass' and result.get('model_identity') == 'matches'
        if review is not None:
            status = validate_review(review, prepared)
            valid = valid and status == 'completed_not_a_pass'
        else:
            valid = False
        decisions = {d['source_id']: d for d in (review or {}).get('decisions', [])}
        approved = 0
        with self.db() as db:
            batch = db.execute('SELECT data FROM batches WHERE id=?', (batch_id,)).fetchone()
            if not batch:
                raise ValueError('未知批次')
            ids = {r['source_id'] for r in json.loads(batch['data'])['records'] if not suppressed(r)}
            sent_ids = {r['source_id'] for r in json.loads(prepared['body']['input'])['records']}
            if sent_ids != ids:
                raise ValueError('自动审核来源覆盖不匹配')
            rows = list(db.execute('SELECT * FROM items'))
            records = [json.loads(r['raw']) for r in rows]
            for item, record in zip(rows, records):
                if item['id'] not in ids or item['state'] not in ('pending', 'approved') or item['approval_source'] == 'human':
                    continue
                if item['state'] == 'approved' and item['approval_source'] != 'ai':
                    continue
                d = decisions.get(item['id'])
                reasons = blockers(record, records)
                if item['kind'] != 'expense' or not item['category'] or len(item['category']) > 40 or item['target']:
                    reasons.append('当前记账类型或分类需要人工确认')
                if not valid:
                    reasons.append('AI 检查失败、覆盖不完整或模型身份未核实；未自动通过')
                elif not d or d['decision'] != 'approve' or d['kind'] != item['kind']:
                    reasons.append('AI 要求人工核对或判断与现有类型不同')
                reason = '；'.join(reasons) if reasons else '规则校验与 AI 逐笔审核通过（不保证零误判）'
                if d:
                    reason += '\nAI 依据：' + d['reason']
                state = 'pending' if reasons else 'approved'
                db.execute('UPDATE items SET state=?,approval_source=?,review_reason=?,updated=? WHERE id=?',
                           (state, 'ai' if state == 'approved' else item['approval_source'], reason, now(), item['id']))
                self.event(db, item['id'], 'auto_approved' if state == 'approved' else 'auto_needs_human',
                           {'policy': VERSION, 'batch': batch_id, 'body_hash': prepared['body_hash'], 'reason': reason})
                approved += state == 'approved' and item['state'] != 'approved'
            db.execute('UPDATE batches SET ai=? WHERE id=?',
                       (canonical({**result, 'historical': False, 'auto_approved': approved}), batch_id))
        return {'auto_approved': approved}

    def apply_combined_review(self, result, prepared):
        if (prepared.get('prompt_version') != joint.VERSION or result.get('historical')
                or prepared.get('body_hash') != digest(prepared.get('body'))
                or result.get('body_hash') != prepared['body_hash']
                or result.get('dataset_id') != prepared.get('dataset_id')):
            raise ValueError('联合审核证据不匹配')
        payload = json.loads(prepared['body']['input'])
        targets = set(payload['target_ids'])
        review = result.get('review')
        if review is not None:
            joint.validate(review, prepared)
        valid = bool(review is not None and result.get('model_identity') == 'matches'
                     and result.get('status') in ('completed_not_a_pass', 'completed_with_gaps'))
        decisions = {d['source_id']: d for d in (review or {}).get('decisions', [])}
        gaps = {sid for g in (review or {}).get('coverage_gaps', []) for sid in g['source_ids']}
        approved = 0
        with self.db() as db:
            # Serialize with imports/human edits, including other local processes.
            db.execute('BEGIN IMMEDIATE')
            items = [{**dict(r), 'raw': json.loads(r['raw'])} for r in db.execute('SELECT * FROM items')]
            if joint.context(items)['dataset_id'] != prepared['dataset_id']:
                raise ValueError('账单来源已变化，请重新联合审核；旧结果未采用')
            indexed = {i['id']: i for i in items}
            proposed = joint.plans(items)
            if not targets <= set(proposed):
                raise ValueError('联合审核引用了未知或小额来源')
            # Refund originals first; duplicates do not imply that the original's purpose is known.
            for sid in sorted(targets, key=lambda x: proposed[x]['kind'] in ('refund', 'duplicate')):
                item = indexed[sid]
                if item['state'] != 'pending' or item['approval_source'] == 'human':
                    continue
                p, d = proposed[sid], decisions.get(sid)
                reasons = list(p['blockers'])
                if not valid:
                    reasons.append('AI 接口或校验失败，尚未完成检查；可重试')
                elif sid in gaps or not d:
                    reasons.append('AI 未完成本笔检查或指出本笔证据缺失')
                elif d['decision'] != 'approve' or (d['kind'], d['target']) != (p['kind'], p['target']):
                    reasons.append('AI 对本笔要求人工确认或与本地证据不一致')
                if p['kind'] == 'unknown':
                    reasons.append('用途未知')
                category = p['category'] or item['category']
                if p['kind'] == 'refund':
                    original = indexed[p['target']]
                    allocated = db.execute("SELECT COALESCE(SUM(json_extract(raw,'$.amount_cents')),0) FROM items WHERE target=? AND kind='refund' AND state IN ('approved','posted','sending','uncertain')", (p['target'],)).fetchone()[0]
                    if original['kind'] != 'expense' or original['state'] not in ('approved', 'posted'):
                        reasons.append('原消费尚未确认，不能先抵扣退款')
                    elif allocated + item['raw']['amount_cents'] > original['raw']['amount_cents']:
                        reasons.append('累计退款超过原消费')
                    category = original['category']
                reason = '；'.join(dict.fromkeys(reasons)) if reasons else '联合规则与 AI 通过：' + '；'.join(p['evidence'])
                if d:
                    reason += '\nAI 依据：' + d['reason']
                state = 'pending' if reasons else 'approved'
                if state == 'approved':
                    db.execute("UPDATE items SET kind=?,category=?,target=?,note=?,state='approved',approval_source='ai',review_reason=?,review_policy=?,updated=? WHERE id=?",
                               (p['kind'], category, p['target'], '；'.join(p['evidence']), reason, joint.VERSION, now(), sid))
                    indexed[sid].update(state=state, kind=p['kind'], category=category, target=p['target'])
                    approved += 1
                else:
                    db.execute('UPDATE items SET review_reason=?,review_policy=?,updated=? WHERE id=?',
                               (reason, joint.VERSION if valid and (d or sid in gaps) else '', now(), sid))
                self.event(db, sid, 'auto_approved' if state == 'approved' else 'auto_needs_human',
                           {'policy': joint.VERSION, 'body_hash': prepared['body_hash'], 'reason': reason})
            db.execute('INSERT OR REPLACE INTO combined_reviews VALUES(?,?,?,?)',
                       (prepared['body_hash'], prepared['dataset_id'], canonical({**result, 'auto_approved': approved}), now()))
        return {'auto_approved': approved}

    def apply_ai(self, batch_id, result, historical=False):
        with self.db() as db:
            row = db.execute('SELECT data FROM batches WHERE id=?', (batch_id,)).fetchone()
            if not row:
                raise ValueError('未知批次')
            ids = {r['source_id'] for r in json.loads(row['data'])['records']}
            if historical and result.get('dataset_id') != batch_id:
                raise ValueError('AI 报告与账单不匹配')
            if not historical and result.get('status', '').startswith('completed'):
                if result.get('dataset_id') != batch_id:
                    raise ValueError('AI 报告与账单不匹配')
            findings = result.get('review', {}).get('findings', [])
            if any(not set(f['source_ids']) <= ids for f in findings):
                raise ValueError('AI 引用了未知来源')
            db.execute('UPDATE batches SET ai=? WHERE id=?', (canonical({**result, 'historical': historical}), batch_id))
            for f in findings:
                for sid in f['source_ids']:
                    row = db.execute('SELECT hints FROM items WHERE id=?', (sid,)).fetchone()
                    hints = json.loads(row['hints'])
                    hint = ('历史实验 AI 提醒：' if historical else 'AI 提醒：') + f['evidence'] + '\n建议：' + f['suggestion']
                    if hint not in hints:
                        hints.append(hint)
                        db.execute('UPDATE items SET hints=? WHERE id=?', (canonical(hints), sid))

    def snapshot(self, include_suppressed=False):
        with self.db() as db:
            items = [{**dict(r), 'raw': json.loads(r['raw']), 'hints': json.loads(r['hints'])}
                     for r in db.execute('SELECT * FROM items ORDER BY json_extract(raw,\'$.datetime\') DESC,id')]
            batches = [{'id': r['id'], 'ai': json.loads(r['ai'])} for r in db.execute('SELECT id,ai FROM batches')]
            latest = db.execute('SELECT ai FROM combined_reviews ORDER BY created DESC,rowid DESC LIMIT 1').fetchone()
        visible = [r for r in items if not suppressed(r['raw'])]
        pending = sum(r['state'] in ('pending', 'deferred') for r in visible)
        unsynced = sum(r['state'] in ('approved', 'sending', 'uncertain') for r in visible)
        return {'items': items if include_suppressed else visible,
                'auto_approved': sum(r['approval_source'] == 'ai' and r['state'] in ('approved', 'posted', 'resolved') for r in visible),
                'awaiting_ai': sum(r['state'] == 'pending' and r['approval_source'] != 'human' and r['review_policy'] != joint.VERSION for r in visible),
                'combined_review': json.loads(latest['ai']) if latest else None,
                'suppressed': len(items) - len(visible),
                'pending': pending, 'unsynced': unsynced, 'batches': batches,
                'incomplete': bool(pending or unsynced),
                'posted': sum(r['state'] == 'posted' for r in visible)}

    def summary(self, month):
        """Simple monthly view from posted LedgerLens rows.

        Personal consumption excludes work advances (工作垫付), which are
        receivables until reimbursed.  Refunds and rebates reduce the category
        they belong to instead of inflating income.
        """
        valid_month(month)
        with self.db() as db:
            rows = list(db.execute("SELECT kind,category,raw FROM items WHERE state='posted'"))
        expense = income = 0
        by_category = {name: 0 for name in EXPENSE_CATEGORIES}
        income_by_category = {name: 0 for name in INCOME_CATEGORIES}
        for row in rows:
            raw = json.loads(row['raw'])
            if raw['datetime'][:7] != month:
                continue
            amount = raw['amount_cents']
            kind = row['kind']
            category = normalize(kind, row['category'])
            if kind == 'expense':
                expense += amount
                by_category[category] += amount
            elif kind in ('refund', 'rebate'):
                expense -= amount
                by_category[category] -= amount
            elif kind == 'income':
                income += amount
                income_by_category[category] += amount
        personal = expense - by_category['工作垫付']
        return {
            'month': month,
            'expense': expense,
            'personal_expense': personal,
            'reimbursable': by_category['工作垫付'],
            'income': income,
            'net': income - expense,
            'by_category': by_category,
            'income_by_category': income_by_category,
        }

    def decide(self, sid, payload):
        action = payload.get('action')
        if action not in ('confirm', 'defer', 'edit'):
            raise ValueError('未知操作')
        with self.db() as db:
            item = db.execute('SELECT * FROM items WHERE id=?', (sid,)).fetchone()
            if not item:
                raise ValueError('记录不存在')
            if suppressed(json.loads(item['raw'])):
                raise ValueError('小于 1 元的流水已屏蔽，不参与审核和统计。')
            if item['state'] in ('posted', 'resolved', 'sending', 'uncertain'):
                raise ValueError('已入账或写入结果待核对的记录不能直接重审。')
            kind = payload.get('kind', item['kind'])
            category = payload.get('category', item['category']).strip()
            target = payload.get('target', '').strip()
            note = payload.get('note', '').strip()
            if kind not in KINDS or len(category) > 40 or len(note) > 500:
                raise ValueError('类型、分类或说明无效')
            if kind in ('expense', 'income', 'rebate') and not category:
                raise ValueError('请填写分类')
            state = 'deferred' if action == 'defer' else 'pending' if action == 'edit' else 'approved'
            if state == 'approved':
                r = json.loads(item['raw'])
                if kind in ('refund', 'duplicate'):
                    other = db.execute('SELECT * FROM items WHERE id=?', (target,)).fetchone()
                    if not other or target == sid or other['state'] not in ('approved', 'posted', 'resolved'):
                        raise ValueError('请先确认关联的原消费／保留记录。')
                    original = json.loads(other['raw'])
                    if suppressed(original):
                        raise ValueError('不能关联已屏蔽的小额流水。')
                    if kind == 'refund':
                        if other['kind'] != 'expense' or original['datetime'] > r['datetime']:
                            raise ValueError('退款必须关联之前发生的支出。')
                        allocated = db.execute("SELECT COALESCE(SUM(json_extract(raw,'$.amount_cents')),0) FROM items WHERE target=? AND kind='refund' AND state IN ('approved','posted','sending','uncertain') AND id!=?", (target, sid)).fetchone()[0]
                        if allocated + r['amount_cents'] > original['amount_cents']:
                            raise ValueError('累计退款超过原消费金额。请重新核对。')
                        category = other['category']
                    elif (other['kind'] not in ('expense', 'income', 'transfer')
                          and not (r['platform'] == 'cmb' and r['direction'] == '收入' and other['kind'] == 'refund')) or original['amount_cents'] != r['amount_cents']:
                        raise ValueError('重复记录须关联同金额的有效保留记录；银行退款入账也可关联已确认的退款。')
                elif target:
                    raise ValueError('仅退款和重复记录需要关联对象')
                if kind == 'rebate' and not note:
                    raise ValueError('请注明返现／AA 返款／押金退回的来源')
                if kind in ('excluded', 'transfer', 'duplicate') and not note:
                    raise ValueError('请简短注明不计收支／自有转账／重复的依据。')
            # Do not invalidate already-confirmed dependent refunds or duplicates.
            dependents = db.execute("SELECT 1 FROM items WHERE target=? AND state IN ('approved','posted','sending','uncertain') LIMIT 1", (sid,)).fetchone()
            if dependents and (state != 'approved' or kind != item['kind'] or category != item['category']):
                raise ValueError('已有已确认的关联记录，请先处理关联记录。')
            db.execute("UPDATE items SET kind=?,category=?,target=?,note=?,state=?,updated=?,approval_source='human' WHERE id=?",
                       (kind, category, target, note, state, now(), sid))
            self.event(db, sid, action, {'kind': kind, 'category': category, 'target': target, 'note': note, 'state': state})

    def set_state(self, sid, state, ez_id=None):
        with self.db() as db:
            db.execute('UPDATE items SET state=?,ez_id=COALESCE(?,ez_id),updated=? WHERE id=?', (state, ez_id, now(), sid))
            self.event(db, sid, state, {'ez_id': ez_id})

    def recover_interrupted(self):
        with self.db() as db:
            db.execute("UPDATE items SET state='uncertain' WHERE state='sending'")
