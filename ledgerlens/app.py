"""Loopback-only UI, durable review queue, and on-demand native ledger."""
import base64
import hashlib
import json
import mimetypes
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from evalkit.common import canonical, digest, load, save_new, now
from evalkit.sources import parse
from evalkit.ai import send
from evalkit.api_config import load_api_config
from .store import Store, suppressed
from .ez import Ez, local_open
from .taxonomy import EXPENSE_CATEGORIES, INCOME_CATEGORIES, normalize, suggest
from .archive import Archive
from .combined_review import prepare as prepare_review, validate as validate_review, context, plans, CHUNK_SIZE

PROJECT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).with_name('static')
# A socket timeout alone does not bound a slowly streaming HTTP response.
AI_BATCH_TIMEOUT_SECONDS = 300


class App:
    def __init__(self, root, runtime, port=18083, ez_port=18084):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.port = port
        self.secret = secrets.token_urlsafe(32)
        self.cookie = secrets.token_urlsafe(32)
        self.store = Store(self.root / 'review.db')
        self.archive = Archive(self.root, self.store)
        self.store.recover_interrupted()
        self.ez = Ez(runtime, self.root / 'ez', ez_port)
        self.lock = threading.RLock()
        self.job = {'state': 'idle', 'message': ''}
        self._ai_timer = None
        self.server = None
        self.window = None

    def start(self):
        self.ez.start()
        try:
            self.ez.suppress_existing(self.store)
            self.server = ThreadingHTTPServer(('127.0.0.1', self.port), handler(self))
        except Exception:
            self.ez.stop()
            raise
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f'http://127.0.0.1:{self.port}/#key={self.secret}'

    def stop(self):
        self.cancel_ai()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.ez.stop()

    def _finish_ai(self, state, message):
        """Caller holds lock; invalidate this job before any late result can apply."""
        if self._ai_timer:
            self._ai_timer.cancel()
            self._ai_timer = None
        self.job = {**self.job, 'state': state, 'message': message}

    def _expire_ai(self):
        # Also called before mutations/results: safety does not depend on timer scheduling.
        if self.job['state'] == 'running' and time.monotonic() >= self.job['deadline']:
            self._finish_ai('error', 'AI 检查超时，已解除锁定；本批迟到结果不会采用。'
                            f'此前已自动确认 {self.job["auto_approved"]} 笔，尚未自动入账。可重试或人工审核。')

    def _ai_active(self, job_id):
        self._expire_ai()
        return self.job['state'] == 'running' and self.job.get('id') == job_id

    def _watch_ai(self, job_id):
        with self.lock:
            if self.job.get('id') == job_id:
                self._expire_ai()

    def cancel_ai(self, job_id=None):
        with self.lock:
            self._expire_ai()
            if job_id is not None and job_id != self.job.get('id'):
                raise ValueError('检查任务已变化，请刷新后再操作。')
            if self.job['state'] == 'running':
                self._finish_ai('cancelled', '已取消本地检查，恢复人工操作；迟到结果不会采用。'
                                f'此前已自动确认 {self.job["auto_approved"]} 笔，尚未自动入账。'
                                '服务商可能仍在处理已发送请求并计费。')
            return {'state': self.job['state']}

    def upload(self, files):
        if not isinstance(files, list) or not 1 <= len(files) <= 3:
            raise ValueError('每次请选择 1–3 个账单文件。')
        prepared, platforms = [], set()
        for f in files:
            platform = f['platform']
            if platform not in ('wechat', 'alipay', 'cmb') or platform in platforms:
                raise ValueError('每个平台一次上传一个文件。')
            platforms.add(platform)
            suffix = {'wechat': '.xlsx', 'alipay': '.csv', 'cmb': '.pdf'}[platform]
            if not f['name'].lower().endswith(suffix):
                raise ValueError('微信请选择 XLSX；支付宝请选择 CSV；招商银行请选择 PDF。')
            raw = base64.b64decode(f['content'], validate=True)
            if len(raw) > 15 * 1024 * 1024:
                raise ValueError('单个文件不能超过 15 MB。')
            prepared.append(({'platform': platform, 'filename': platform + suffix,
                              'original_name': Path(f['name']).name, 'sha256': hashlib.sha256(raw).hexdigest()}, raw))
        folder = self.root / 'originals' / secrets.token_hex(12)
        folder.mkdir(parents=True, exist_ok=False)
        save_new(folder / 'upload.json', {'saved_at': now(), 'files': [m for m, _ in prepared]})
        try:
            # Persist ALL supplied originals before parsing either of them.
            for manifest, raw in prepared:
                with (folder / manifest['filename']).open('xb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            records, sources = [], []
            for manifest, _ in prepared:
                rows, source = parse(folder / manifest['filename'], manifest['platform'], experiment_scope=False)
                records.extend(rows)
                source['original_name'] = manifest['original_name']
                sources.append(source)
            dates = [r['datetime'][:10] for r in records]
            payload = {'schema_version': 1, 'parser_version': 'sources-v2-cmb-open-dates', 'sources': sources,
                       'records': records, 'scope': {'start': min(dates) if dates else None,
                       'end': max(dates) if dates else None, 'bank_cross_source': 'human_review_required' if 'cmb' in platforms else 'not_tested'}}
            data = {'dataset_id': digest(payload), **payload}
            save_new(folder / 'dataset.json', data)
            result = self.store.ingest(data)
        except Exception:
            save_new(folder / 'outcome.json', {'status': 'failed'})
            raise
        # Do not report a committed import as failed if only its receipt cannot be saved.
        try:
            save_new(folder / 'outcome.json', {'status': 'imported', **result})
        except OSError:
            pass
        return result

    def run_ai(self, batch=None):
        with self.lock:
            self._expire_ai()
            if self.job['state'] == 'running':
                raise ValueError('已有检查正在进行，请稍候。')
            with self.store.db() as db:
                rows = list(db.execute('SELECT id,data FROM batches WHERE id=?', (batch,))) if batch else list(db.execute('SELECT id,data FROM batches'))
            if batch and not rows:
                raise ValueError('未知账单批次')
            items = self.store.snapshot(include_suppressed=True)['items']
            data = context(items)
            proposals = plans(items)
            pending = sorted((i['id'] for i in items if i['state'] == 'pending'
                              and i['approval_source'] != 'human' and not suppressed(i['raw'])),
                             key=lambda sid: (proposals[sid]['kind'] in ('refund', 'duplicate'), sid))
            # Every chunk sees ALL imported records, including prior confirmed rows.
            # Chunking bounds output tokens, not the cross-platform context.
            batches = [pending[n:n + CHUNK_SIZE] for n in range(0, len(pending), CHUNK_SIZE)]
            if not batches:
                self.job = {'state': 'done', 'message': '没有需要 AI 审核的记录；人工编辑、暂缓和已确认记录保持不变。'}
                return
            job_id = secrets.token_hex(12)
            started = time.monotonic()
            self.job = {'id': job_id, 'state': 'running', 'started': started,
                        'deadline': started + AI_BATCH_TIMEOUT_SECONDS,
                        'batch_index': 0, 'batch_count': len(batches), 'auto_approved': 0,
                        'message': '正在准备 AI 审核；可取消后转人工处理。'}
            self._ai_timer = threading.Timer(AI_BATCH_TIMEOUT_SECONDS, self._watch_ai, args=(job_id,))
            self._ai_timer.daemon = True
            self._ai_timer.start()

        def worker():
            try:
                config = load_api_config(PROJECT / 'api.local.json')
                total, failed = 0, 0
                for index, targets in enumerate(batches, 1):
                    with self.lock:
                        if not self._ai_active(job_id):
                            return
                    items = self.store.snapshot(include_suppressed=True)['items']
                    eligible = {i['id'] for i in items if i['state'] == 'pending' and i['approval_source'] != 'human' and not suppressed(i['raw'])}
                    targets = [sid for sid in targets if sid in eligible]
                    if not targets:
                        continue
                    prepared = prepare_review(data, items, config, targets)
                    folder = self.root / 'ai' / secrets.token_hex(12)
                    with self.lock:
                        if not self._ai_active(job_id):
                            return
                        self.job.update(batch_index=index, deadline=time.monotonic() + AI_BATCH_TIMEOUT_SECONDS,
                                        message=f'联合审核全部已导入平台：第 {index}/{len(batches)} 组；可取消后转人工处理。')
                        self._ai_timer.cancel()
                        self._ai_timer = threading.Timer(AI_BATCH_TIMEOUT_SECONDS, self._watch_ai, args=(job_id,))
                        self._ai_timer.daemon = True
                        self._ai_timer.start()
                    result = send(prepared, config, folder, authorized=True, validator=validate_review)
                    with self.lock:
                        if not self._ai_active(job_id):
                            return
                        summary = self.store.apply_combined_review(result, prepared)
                        total += summary['auto_approved']
                        self.job['auto_approved'] = total
                    failed += result['status'] not in ('completed_not_a_pass', 'completed_with_gaps') or result.get('model_identity') != 'matches'
                with self.lock:
                    if not self._ai_active(job_id):
                        return
                    remaining = self.store.snapshot()['pending']
                    self._finish_ai('error' if failed else 'done',
                                    f'本次联合处理自动确认 {total} 笔，仍有 {remaining} 笔待处理。'
                                       + (f'{failed} 组接口或格式校验失败，对应记录可重试检查，不代表都有疑点。' if failed else '')
                                       + '确认记录无需逐笔再点确认，点击“入账已确认记录”即可进入看板。')
            except Exception:
                with self.lock:
                    if self._ai_active(job_id):
                        self._finish_ai('error', 'AI 检查未完成，已解除锁定。可重试或人工审核；'
                                        f'此前已自动确认 {self.job["auto_approved"]} 笔，尚未自动入账。请检查 API 配置或网络。')
        self.ai_thread = threading.Thread(target=worker, daemon=True)
        self.ai_thread.start()

    def snapshot(self):
        with self.lock:
            self._expire_ai()
            # Keep record counts and terminal job state consistent; otherwise the
            # UI could stop polling on "done" while still showing pending rows.
            result = self.store.snapshot()
            result['job'] = {k: v for k, v in self.job.items() if k not in ('started', 'deadline')}
            if self.job['state'] == 'running':
                result['job']['elapsed_seconds'] = max(0, int(time.monotonic() - self.job['started']))
                result['job']['remaining_seconds'] = max(0, int(self.job['deadline'] - time.monotonic()))
        if result.get('combined_review'):
            report = result['combined_review']
            result['combined_review'] = {'status': report.get('status'),
                                        'auto_approved': report.get('auto_approved', 0)}
        result['taxonomy'] = {'expense': list(EXPENSE_CATEGORIES),
                              'income': list(INCOME_CATEGORIES)}
        # Normalize only the display/choice, not the stored evidence.
        for item in result['items']:
            item['display_category'] = normalize(item['kind'], item['category'])
            item['suggested_category'] = suggest(item['raw'])
        # The full API evidence stays on disk, not copied into every UI response.
        for b in result['batches']:
            ai = b['ai']
            b['ai'] = {'status': ai.get('status'), 'historical': ai.get('historical', False),
                       'gaps': ai.get('review', {}).get('coverage_gaps', []),
                       'auto_approved': ai.get('auto_approved', 0),
                       'findings': len(ai.get('review', {}).get('findings', [])) + sum(d['decision'] == 'human' for d in ai.get('review', {}).get('decisions', []))}
        return result


def handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # Do not log bill contents, session URLs or tokens.

        def respond(self, value, code=200, content_type='application/json; charset=utf-8', cookie=False):
            body = canonical(value).encode('utf-8') if not isinstance(value, bytes) else value
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Frame-Options', 'SAMEORIGIN')
            if cookie:
                self.send_header('Set-Cookie', f'll_session={app.cookie}; HttpOnly; SameSite=Strict; Path=/')
            self.end_headers()
            self.wfile.write(body)

        def authenticated(self):
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get('Cookie', ''))
                return secrets.compare_digest(cookies['ll_session'].value, app.cookie)
            except (KeyError, ValueError):
                return False

        def valid_host(self):
            return self.headers.get('Host') == f'127.0.0.1:{app.port}'

        def do_GET(self):
            if not self.valid_host():
                return self.respond({'error': 'Invalid host'}, 403)
            path = urlsplit(self.path).path
            assets = {'/': ('index.html', 'text/html; charset=utf-8'),
                      '/favicon.ico': ('icon.ico', 'image/x-icon'),
                      '/ll/icon.png': ('icon.png', 'image/png'),
                      '/ll/ui.js': ('ui.js', 'text/javascript; charset=utf-8'),
                      '/ll/month.js': ('month.js', 'text/javascript; charset=utf-8'),
                      '/ll/ui.css': ('ui.css', 'text/css; charset=utf-8')}
            if path in assets:
                file, mime = assets[path]
                return self.respond((STATIC / file).read_bytes(), content_type=mime)
            if not self.authenticated():
                return self.respond({'error': '请通过桌面入口打开 LedgerLens。'}, 401)
            if path == '/ll/state':
                return self.respond(app.snapshot())
            if path == '/ll/month':
                month = parse_qs(urlsplit(self.path).query).get('month', [''])[0]
                try:
                    note = app.store.month_note(month)
                except ValueError as exc:
                    return self.respond({'error': str(exc)}, 400)
                try:
                    totals = app.ez.month_totals(month)
                    error = None
                except Exception:
                    totals, error = None, '账本统计暂不可用；总结仍可编辑保存。'
                return self.respond({'note': note, 'totals': totals, 'totals_error': error,
                                     'simple': app.store.summary(month)})
            if path == '/ll/archives':
                with app.lock:
                    app._expire_ai()
                    return self.respond(app.archive.catalog())
            if path == '/ll/ez-session':
                return self.respond(app.ez.frontend_session())
            # Only read-only native UI/API paths, fixed loopback destination.
            if path.startswith(('/desktop', '/mobile', '/api/', '/js/', '/css/', '/img/', '/fonts/', '/assets/')) or path in ('/favicon.ico', '/manifest.json', '/service-worker.js'):
                try:
                    headers = {k: self.headers[k] for k in ('Authorization', 'X-Timezone-Offset', 'X-Timezone-Name') if self.headers.get(k)}
                    headers['Accept-Encoding'] = 'identity'
                    with local_open(urllib.request.Request(app.ez.base + self.path, headers=headers), timeout=30) as r:
                        return self.respond(r.read(), content_type=r.headers.get('Content-Type', 'application/octet-stream'))
                except urllib.error.HTTPError as exc:
                    return self.respond(exc.read(), exc.code, exc.headers.get('Content-Type', 'application/json'))
                except Exception:
                    return self.respond({'error': '账本服务暂不可用'}, 502)
            self.respond({'error': 'Not found'}, 404)

        def do_POST(self):
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 62 * 1024 * 1024:
                    return self.respond({'error': '请求大小无效'}, 400)
                self.connection.settimeout(15)
                raw_body = self.rfile.read(size)
            except (ValueError, TimeoutError):
                return self.respond({'error': '请求读取失败'}, 400)
            if not self.valid_host() or self.headers.get('Origin') not in (None, f'http://127.0.0.1:{app.port}'):
                return self.respond({'error': 'Forbidden origin'}, 403)
            # The native UI refreshes its token on every startup. Allow token
            # maintenance, but keep every native ledger write blocked.
            if self.path in ('/api/v1/tokens/refresh.json', '/api/v1/tokens/revoke.json'):
                if not self.authenticated() or not self.headers.get('Authorization', '').startswith('Bearer '):
                    return self.respond({'error': 'Unauthorized'}, 401)
                try:
                    if not 0 < size <= 4096:
                        return self.respond({'error': 'Invalid size'}, 400)
                    request = urllib.request.Request(app.ez.base + self.path,
                        b'' if self.path.endswith('/refresh.json') else raw_body,
                        {'Content-Type': 'application/json', 'Authorization': self.headers['Authorization'],
                         'X-Timezone-Offset': '480', 'X-Timezone-Name': 'Asia/Shanghai'})
                    with local_open(request, timeout=15) as response:
                        return self.respond(response.read())
                except urllib.error.HTTPError as exc:
                    return self.respond(exc.read(), exc.code)
                except Exception as exc:
                    return self.respond({'error': '令牌维护失败，请重新打开看板。', 'error_type': type(exc).__name__}, 502)
            if self.headers.get('X-LedgerLens') != '1':
                return self.respond({'error': '请在审核入口操作；看板仅供查看。'}, 403)
            try:
                payload = json.loads(raw_body)
                if self.path == '/ll/session':
                    if not secrets.compare_digest(str(payload.get('key', '')), app.secret):
                        return self.respond({'error': '请从桌面入口重新打开。'}, 403)
                    return self.respond({'ok': True}, cookie=True)
                if not self.authenticated():
                    return self.respond({'error': '请通过桌面入口打开。'}, 401)
                with app.lock:
                    app._expire_ai()
                    if app.job['state'] == 'running' and self.path in ('/ll/decision', '/ll/publish', '/ll/upload'):
                        raise ValueError('AI 检查正在进行，完成后再确认或入账。')
                    if self.path == '/ll/upload':
                        result = app.upload(payload['files'])
                        if payload.get('ai'):
                            app.run_ai(result['batch_id'])
                    elif self.path == '/ll/decision':
                        app.store.decide(payload['id'], payload)
                        result = {'saved': True}
                    elif self.path == '/ll/month-note':
                        result = app.store.save_month_note(payload.get('month'), payload.get('text'), payload.get('revision'))
                    elif self.path == '/ll/publish':
                        result = app.ez.publish(app.store)
                    elif self.path == '/ll/ai':
                        app.run_ai(payload.get('batch_id'))
                        result = {'started': True}
                    elif self.path == '/ll/ai/cancel':
                        if not payload.get('job_id'):
                            raise ValueError('缺少检查任务编号，请刷新后再操作。')
                        result = app.cancel_ai(payload['job_id'])
                    elif self.path == '/ll/archive/open':
                        folder = app.archive.folder(payload.get('id'))
                        os.startfile(str(folder))
                        result = {'opened': True}
                    else:
                        return self.respond({'error': 'Not found'}, 404)
                self.respond(result)
            except ValueError as exc:
                self.respond({'error': str(exc)}, 400)
            except Exception:
                self.respond({'error': '操作未完成。进度已保留；如写入结果待核对，请勿重复提交。'}, 500)
    return Handler
