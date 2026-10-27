"""CMB text-PDF statement adapter. No OCR guesses, merging or expense inference."""
import re
from bisect import bisect_right
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .common import digest, file_hash

HEADERS = ('记账日期', '货币', '交易金额', '联机余额', '交易摘要', '对手信息')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')


def money(text):
    text = text.replace('−', '-').replace('，', ',').strip()
    if not re.fullmatch(r'[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}', text):
        raise ValueError('招商银行金额或余额格式无法精确识别')
    return int(Decimal(text.replace(',', '')) * 100)


def page_rows(page, page_number, page_count):
    words = page.extract_words(x_tolerance=2, y_tolerance=2)
    if not words:
        raise ValueError('招商银行 PDF 没有可提取文字，不接受扫描件或 OCR 猜测')
    footer = [w for w in words if re.fullmatch(r'\d+/\d+', w['text']) and w['top'] > page.height * .9]
    if len(footer) != 1 or footer[0]['text'] != f'{page_number}/{page_count}':
        raise ValueError('招商银行页码不连续或缺页')
    headers = []
    for name in HEADERS:
        matches = [w for w in words if w['text'] == name]
        if len(matches) != 1:
            raise ValueError('招商银行表头不匹配，请使用交易流水 PDF 原件')
        headers.append(matches[0])
    if max(w['top'] for w in headers) - min(w['top'] for w in headers) > 3:
        raise ValueError('招商银行列标题不在同一行')
    xs = [w['x0'] - 1 for w in headers]
    if xs != sorted(xs):
        raise ValueError('招商银行列顺序异常')
    english_end = [w['bottom'] for w in words if w['text'] == 'Amount' and headers[0]['top'] < w['top'] < headers[0]['top'] + 40]
    if len(english_end) != 1:
        raise ValueError('招商银行双语表头格式不匹配')
    top = english_end[0] + 1
    bottom = min([w['top'] for w in words if w['top'] > top and
                  (w['text'].startswith('温馨提示') or re.fullmatch(r'[—-]{10,}', w['text']))] + [footer[0]['top']])
    body = [w for w in words if top <= w['top'] < bottom]
    date_words = [w for w in body if xs[0] <= w['x0'] < xs[1]]
    if not date_words or any(not DATE.fullmatch(w['text']) for w in date_words):
        raise ValueError('招商银行日期列存在无法识别的记录，拒绝跳行')
    date_words.sort(key=lambda w: w['top'])
    centers = [(w['top'] + w['bottom']) / 2 for w in date_words]
    if any(b - a < 12 for a, b in zip(centers, centers[1:])):
        raise ValueError('招商银行行边界无法可靠识别')
    boundaries = [(a + b) / 2 for a, b in zip(centers, centers[1:])]
    cells = [[[] for _ in HEADERS] for _ in date_words]
    for word in body:
        col = bisect_right(xs, word['x0']) - 1
        if col < 0:
            raise ValueError('招商银行表格出现未归属字段')
        idx = bisect_right(boundaries, (word['top'] + word['bottom']) / 2)
        cells[idx][col].append(word)
    rows = []
    for i, columns in enumerate(cells):
        # Joining wrapped text without spaces makes re-exports layout independent.
        values = [''.join(w['text'] for w in sorted(c, key=lambda w: (round(w['top'], 1), w['x0']))) for c in columns]
        if any(not v for v in values) or not DATE.fullmatch(values[0]):
            raise ValueError('招商银行流水缺少字段或存在无法识别的续行')
        datetime.strptime(values[0], '%Y-%m-%d')
        if values[1] != 'CNY':
            raise ValueError('暂只支持招商银行人民币 CNY 流水，未进行汇率换算')
        rows.append({'date': values[0], 'currency': values[1], 'signed_cents': money(values[2]),
                     'balance_cents': money(values[3]), 'summary': values[4], 'counterparty': values[5],
                     'page': page_number, 'row_on_page': i + 1})
    return rows


def parse(path):
    import pdfplumber
    try:
        with pdfplumber.open(path) as pdf:
            if not 1 <= len(pdf.pages) <= 200:
                raise ValueError('招商银行 PDF 页数超出支持范围')
            first = pdf.pages[0].extract_text() or ''
            if '招商银行交易流水' not in first or 'Transaction Statement of China Merchants Bank' not in first:
                raise ValueError('不是支持的招商银行交易流水 PDF')
            period = re.search(r'(\d{4}-\d{2}-\d{2})\s*--\s*(\d{4}-\d{2}-\d{2})', first)
            account = re.search(r'账号[：:]\s*([\d*]+)', first)
            holder = re.search(r'户\s*名[：:]\s*(.*?)\s*账号[：:]', first)
            if not period or not account or not holder:
                raise ValueError('招商银行账期或账户标识缺失')
            start, end = period.groups()
            datetime.strptime(start, '%Y-%m-%d'); datetime.strptime(end, '%Y-%m-%d')
            if start > end:
                raise ValueError('招商银行账期无效')
            rows = [r for n, page in enumerate(pdf.pages, 1) for r in page_rows(page, n, len(pdf.pages))]
            pages = len(pdf.pages)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('招商银行 PDF 读取失败；请使用未加密、未扫描的银行导出原件') from exc
    for i, r in enumerate(rows):
        if not start <= r['date'] <= end:
            raise ValueError('招商银行流水日期超出声明账期')
        if i and (r['date'] < rows[i-1]['date'] or rows[i-1]['balance_cents'] + r['signed_cents'] != r['balance_cents']):
            raise ValueError('招商银行流水顺序或逐笔余额不连续，未导入；请检查缺页、漏行或格式变化')
    account_key = digest(['cmb', account[1], holder[1]])
    evidence = [{k: v for k, v in r.items() if k not in ('page', 'row_on_page')} for r in rows]
    statement_key = digest([account_key, evidence])
    records = []
    for n, r in enumerate(rows, 1):
        # No fabricated bank order ID: identity covers a full statement + row.
        # Partially overlapping statements have different IDs and require review.
        sid = 'C-' + digest([statement_key, n])[:20]
        records.append({'source_id': sid, 'platform': 'cmb', 'source_row': n, 'source_page': r['page'],
            'sheet': None, 'datetime': r['date'] + ' 00:00:00', 'time_precision': 'date',
            'amount_cents': abs(r['signed_cents']), 'direction': '收入' if r['signed_cents'] > 0 else '支出' if r['signed_cents'] < 0 else '不计收支',
            'counterparty': r['counterparty'], 'type': r['summary'], 'description': r['summary'],
            'status': '已记账', 'method': '招商银行 ' + account[1],
            'transaction_id': sid, 'merchant_id': '', 'identity_kind': 'statement_row_not_bank_order',
            'bank_record_fingerprint': digest([account_key, evidence[n-1]]),
            'raw': {'记账日期': r['date'], '货币': r['currency'], '交易金额（分，有符号）': r['signed_cents'],
                    '联机余额（分）': r['balance_cents'], '交易摘要': r['summary'], '对手信息': r['counterparty'],
                    '账号（原表显示）': account[1], '页内行号': r['row_on_page']}})
    return records, {'platform': 'cmb', 'filename': Path(path).name, 'sha256': file_hash(path),
        'count': len(records), 'pages': pages, 'encoding': 'pdf-text', 'sheet': None,
        'parser_version': 'cmb-text-v1', 'statement_start': start, 'statement_end': end,
        'balance_check': 'passed', 'opening_balance_inferred_cents': rows[0]['balance_cents'] - rows[0]['signed_cents'],
        'closing_balance_cents': rows[-1]['balance_cents'], 'signed_total_cents': sum(r['signed_cents'] for r in rows),
        'limitations': ['仅记账日期，无交易时分秒及银行订单号', '相同完整明细重导去重；部分重叠 PDF 仅提示人工，不自动合并',
                        '余额连续性不是银行真实性认证，也不能证明首尾无遗漏']}
