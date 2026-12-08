#!/usr/bin/env python3
"""shelfmark-bridge: lets BookOrbit search and download through Shelfmark.

BookOrbit sees two things on one port:
  * a Newznab indexer (/api?t=...): searches go to Shelfmark's release search,
    which covers Anna's Archive and Libgen;
  * a SABnzbd download client (/api?mode=...): a grab queues the release in
    Shelfmark for a dedicated Shelfmark user whose downloads land in
    INCOMING_DIR. Finished files are moved to COMPLETE_DIR/<job>/ and reported
    to BookOrbit as a completed SABnzbd job, so BookOrbit imports them once.

The "NZB" BookOrbit fetches is a stub that only carries the Shelfmark release
id. Standard library only.
"""
import email.parser
import email.policy
import hmac
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr

log = logging.getLogger('shelfmark-bridge')

SEARCH_TIMEOUT = 120       # one Shelfmark search, which can sit behind a Cloudflare challenge
SEARCH_WAIT = 8            # BookOrbit gives an indexer 20 s for all its queries together
SEARCH_CACHE = 30 * 60     # finished searches are reused this long
LOST_AFTER = 30 * 60       # a job Shelfmark no longer lists is failed after this
POLL_SECONDS = 10
MAX_BODY = 1024 * 1024
MAX_RELEASES = 5000        # cached search results, oldest dropped first
NZB_META = 'x-shelfmark-id'
ID_RE = re.compile(r'^[A-Za-z0-9._:-]{1,200}$')
SIZE_RE = re.compile(r'^\s*([\d.]+)\s*([KMGT]?)i?B\s*$', re.IGNORECASE)
QUEUED = {'queued', 'resolving', 'locating'}


class Config:
    def __init__(self, env=os.environ):
        self.shelfmark_url = env.get('SHELFMARK_URL', 'http://shelfmark:8084').rstrip('/')
        self.public_url = env.get('PUBLIC_URL', 'http://shelfmark-bridge:8085').rstrip('/')
        self.shelfmark_user_id = env.get('SHELFMARK_USER_ID', '')
        self.incoming = Path(env.get('INCOMING_DIR', '/data/media/books/bridge-incoming'))
        self.complete = Path(env.get('COMPLETE_DIR', '/data/media/books/bridge-complete'))
        dock = env.get('DOCK_DIR', '')
        self.dock = Path(dock) if dock else None
        self.state_file = Path(env.get('STATE_FILE', '/config/state.json'))
        self.api_key = Path(env.get('API_KEY_FILE', '/config/apikey')).read_text().strip()
        self.category = env.get('CATEGORY', 'books')
        self.port = int(env.get('PORT', '8085'))
        if len(self.api_key) < 16:
            raise SystemExit('API key must be at least 16 characters')


def size_bytes(text):
    m = SIZE_RE.match(text or '')
    if not m:
        return None
    return int(float(m.group(1)) * 1024 ** ' KMGT'.index(m.group(2).upper() or ' '))


def safe_name(name):
    return re.sub(r'[^A-Za-z0-9._ -]', '_', name).strip(' .')[:200] or 'job'


def prune_empty(folder, root):
    """Remove folder and its parents while they are empty, stopping at root."""
    root = root.resolve()
    folder = folder.resolve()
    while folder != root and inside(folder, root):
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def inside(path, root):
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


class Store:
    """Jobs and cached releases, saved to one JSON file after every change."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.jobs, self.releases = {}, {}
        if path.exists():
            data = json.loads(path.read_text())
            self.jobs, self.releases = data.get('jobs', {}), data.get('releases', {})

    def save(self):
        with self.lock:
            if len(self.releases) > MAX_RELEASES:
                keep = sorted(self.releases.items(), key=lambda kv: kv[1]['at'])[-MAX_RELEASES:]
                self.releases = dict(keep)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps({'jobs': self.jobs, 'releases': self.releases}))
            tmp.replace(self.path)


class Shelfmark:
    def __init__(self, cfg):
        self.cfg = cfg

    def call(self, method, path, params=None, body=None, timeout=30):
        url = self.cfg.shelfmark_url + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data, method=method, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b'null')

    def search(self, text):
        found = self.call('GET', '/api/releases', {
            'provider': 'manual', 'book_id': 'bridge', 'title': text,
            'manual_query': text, 'content_type': 'ebook'}, timeout=SEARCH_TIMEOUT)
        return found.get('releases') or []

    def download(self, release):
        payload = dict(release)
        if self.cfg.shelfmark_user_id:
            payload['on_behalf_of_user_id'] = int(self.cfg.shelfmark_user_id)
        return self.call('POST', '/api/releases/download', body=payload)

    def cancel(self, source_id):
        try:
            self.call('DELETE', f'/api/download/{urllib.parse.quote(source_id, safe="")}/cancel')
        except urllib.error.URLError as e:
            log.warning('cancel %s failed: %s', source_id, e)

    def status(self):
        return self.call('GET', '/api/status')


class Bridge:
    def __init__(self, cfg, store, shelfmark):
        self.cfg, self.store, self.shelfmark = cfg, store, shelfmark
        self.searches, self.search_lock = {}, threading.Lock()

    # ---- Newznab side ----

    def caps(self):
        return ('<?xml version="1.0" encoding="UTF-8"?><caps>'
                '<server title="Shelfmark bridge"/><limits max="100" default="50"/>'
                '<searching><search available="yes" supportedParams="q"/>'
                '<book-search available="yes" supportedParams="q,title,author"/></searching>'
                '<categories><category id="7000" name="Books">'
                '<subcat id="7020" name="Ebook"/></category></categories></caps>')

    def search(self, params):
        text = params.get('q') or ' '.join(filter(None, (params.get('title'), params.get('author'))))
        text = ' '.join(text.split())[:300]
        releases = self.lookup(text) if text else []
        now = time.time()
        items = []
        with self.store.lock:
            for r in releases:
                sid = str(r.get('source_id') or '')
                if not ID_RE.match(sid) or not r.get('source'):
                    continue
                self.store.releases[sid] = {'release': r, 'at': now}
                items.append(self.item(sid, r))
            self.store.save()
        return ('<?xml version="1.0" encoding="UTF-8"?>'
                '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
                '<channel><title>Shelfmark bridge</title>' + ''.join(items) + '</channel></rss>')

    def lookup(self, text):
        """Search Shelfmark, but answer within SEARCH_WAIT.

        A slow search keeps running in the background and is cached, so BookOrbit's next
        search for the same book (a retry, or its scheduled re-search) gets it at once.
        """
        now = time.time()
        with self.search_lock:
            for key in [k for k, e in self.searches.items() if e['done'].is_set() and now - e['at'] > SEARCH_CACHE]:
                del self.searches[key]
            entry = self.searches.get(text)
            if entry is None:
                entry = {'done': threading.Event(), 'releases': [], 'error': None, 'at': now}
                self.searches[text] = entry
                threading.Thread(target=self.run_search, args=(text, entry), daemon=True).start()
        if not entry['done'].wait(SEARCH_WAIT):
            log.info('search for %r still running; answering empty for now', text)
            return []
        if entry['error']:
            with self.search_lock:
                self.searches.pop(text, None)
            raise entry['error']
        return entry['releases']

    def run_search(self, text, entry):
        try:
            entry['releases'] = self.shelfmark.search(text)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            entry['error'] = e
        entry['at'] = time.time()
        entry['done'].set()

    def item(self, sid, r):
        extra = r.get('extra') or {}
        author = extra.get('author') or ''
        title = r.get('title') or sid
        year = extra.get('year')
        fmt = r.get('format') or ''
        label = ' - '.join(filter(None, (author, title))) + (f' ({year})' if year else '') + (f' [{fmt}]' if fmt else '')
        link = f'{self.cfg.public_url}/nzb/{urllib.parse.quote(sid)}?apikey={urllib.parse.quote(self.cfg.api_key)}'
        attrs = {'category': '7020', 'size': size_bytes(r.get('size')), 'author': author,
                 'booktitle': title, 'format': fmt, 'language': r.get('language'), 'files': 1}
        attr_xml = ''.join(f'<newznab:attr name={quoteattr(k)} value={quoteattr(str(v))}/>'
                           for k, v in attrs.items() if v not in (None, ''))
        info = r.get('info_url') or ''
        return (f'<item><title>{escape(label)}</title><guid>{escape(sid)}</guid>'
                f'<link>{escape(link)}</link>' + (f'<comments>{escape(info)}</comments>' if info else '')
                + f'<enclosure url={quoteattr(link)} length="{attrs["size"] or 0}" type="application/x-nzb"/>'
                + attr_xml + '</item>')

    def nzb(self, sid):
        with self.store.lock:
            if sid not in self.store.releases:
                return None
            title = self.store.releases[sid]['release'].get('title') or sid
        return ('<?xml version="1.0" encoding="UTF-8"?>'
                '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><head>'
                f'<meta type="name">{escape(title)}</meta><meta type="{NZB_META}">{escape(sid)}</meta>'
                '</head><file poster="shelfmark-bridge" date="0" subject="shelfmark">'
                '<groups><group>alt.binaries.shelfmark</group></groups>'
                '<segments><segment bytes="1" number="1">stub@shelfmark-bridge</segment></segments>'
                '</file></nzb>')

    # ---- SABnzbd side ----

    def sab(self, mode, params, body, content_type):
        if mode == 'version':
            return {'version': '4.5.0'}
        if mode == 'get_config':
            return {'config': {'categories': [{'name': '*'}, {'name': self.cfg.category}]}}
        if mode == 'addfile':
            return self.addfile(params, body, content_type)
        if mode in ('queue', 'history'):
            if params.get('name') == 'delete':
                return self.delete(params.get('value', ''), params.get('del_files') == '1')
            return {mode: {'slots': self.slots(mode)}}
        return {'status': False, 'error': f'unsupported mode {mode}'}

    def addfile(self, params, body, content_type):
        sid = sid_from_nzb(nzb_from_form(body, content_type))
        if not sid:
            return {'status': False, 'error': 'not a shelfmark-bridge NZB'}
        with self.store.lock:
            cached = self.store.releases.get(sid)
        if not cached:
            return {'status': False, 'error': 'unknown release; search again'}
        name = params.get('nzbname') or cached['release'].get('title') or sid
        nzo = 'SABnzbd_nzo_' + uuid.uuid4().hex[:12]
        job = {'nzo_id': nzo, 'name': name, 'cat': params.get('cat') or self.cfg.category, 'source_id': sid,
               'state': 'queued', 'progress': 0, 'bytes': size_bytes(cached['release'].get('size')) or 0,
               'storage': None, 'error': None, 'added': time.time(), 'seen': time.time()}
        try:
            self.shelfmark.download(cached['release'])
        except (urllib.error.URLError, ValueError) as e:
            job.update(state='failed', error=f'Shelfmark refused the download: {e}')
        with self.store.lock:
            self.store.jobs[nzo] = job
            self.store.save()
        return {'status': True, 'nzo_ids': [nzo]}

    def slots(self, location):
        with self.store.lock:
            jobs = list(self.store.jobs.values())
        out = []
        for j in jobs:
            done = j['state'] in ('completed', 'failed')
            if (location == 'history') != done:
                continue
            if location == 'queue':
                left = j['bytes'] * (100 - j['progress']) / 100
                out.append({'nzo_id': j['nzo_id'], 'filename': j['name'], 'cat': j['cat'],
                            'status': 'Downloading' if j['state'] == 'downloading' else 'Queued',
                            'percentage': str(int(j['progress'])), 'mb': f"{j['bytes'] / 1048576:.2f}",
                            'mbleft': f'{left / 1048576:.2f}'})
            else:
                out.append({'nzo_id': j['nzo_id'], 'name': j['name'], 'category': j['cat'],
                            'status': 'Completed' if j['state'] == 'completed' else 'Failed',
                            'storage': j['storage'] or '', 'fail_message': j['error'] or '',
                            'bytes': j['bytes']})
        return out

    def delete(self, nzo, del_files):
        with self.store.lock:
            job = self.store.jobs.pop(nzo, None)
            self.store.save()
        if job and job['state'] in ('queued', 'downloading'):
            self.shelfmark.cancel(job['source_id'])
        if job and del_files and job['storage']:
            folder = Path(job['storage'])
            if inside(folder, self.cfg.complete) and folder != self.cfg.complete.resolve():
                shutil.rmtree(folder, ignore_errors=True)
        return {'status': True}

    # ---- progress ----

    def poll(self):
        with self.store.lock:
            active = {j['source_id']: j for j in self.store.jobs.values() if j['state'] in ('queued', 'downloading')}
        if not active and not self.cfg.dock:
            return
        status = self.shelfmark.status()
        now = time.time()
        with self.store.lock:
            for state, tasks in (status or {}).items():
                for sid, task in (tasks or {}).items():
                    job = active.get(sid)
                    if job:
                        job['seen'] = now
                        self.advance(job, state, task)
                    elif state == 'complete':
                        self.forward(task.get('download_path'))
            for job in active.values():
                if job['state'] in ('queued', 'downloading') and now - job['seen'] > LOST_AFTER:
                    job.update(state='failed', error='Shelfmark no longer lists this download')
            self.store.save()

    def advance(self, job, state, task):
        if state in QUEUED:
            job['state'] = 'queued'
        elif state == 'downloading':
            job['state'] = 'downloading'
            job['progress'] = max(0, min(99, int(float(task.get('progress') or 0))))
        elif state == 'complete':
            self.finish(job, task.get('download_path'))
        elif state in ('error', 'cancelled'):
            job.update(state='failed', error=task.get('status_message') or f'Shelfmark reports {state}')

    def finish(self, job, download_path):
        src = Path(download_path or '')
        if not download_path or not src.exists() or not inside(src, self.cfg.incoming):
            job.update(state='failed', error=f'finished file not found in {self.cfg.incoming}')
            return
        dest = self.cfg.complete / safe_name(job['name'])
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest / src.name))
        prune_empty(src.parent, self.cfg.incoming)
        size = sum(f.stat().st_size for f in dest.rglob('*') if f.is_file())
        job.update(state='completed', progress=100, storage=str(dest), bytes=size or job['bytes'])
        log.info('completed %s -> %s', job['source_id'], dest)


    def forward(self, download_path):
        """Pass a download started in Shelfmark itself, not through BookOrbit, on to the dock."""
        src = Path(download_path or '')
        if not self.cfg.dock or not download_path or not src.exists() or not inside(src, self.cfg.incoming):
            return
        dest = self.cfg.dock / src.resolve().relative_to(self.cfg.incoming.resolve())
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        prune_empty(src.parent, self.cfg.incoming)
        log.info('forwarded %s to the dock', dest)


def nzb_from_form(body, content_type):
    if not content_type.lower().startswith('multipart/form-data'):
        return None
    head = f'Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n'.encode()
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + body)
    if not msg.is_multipart():
        return None
    for part in msg.iter_parts():
        if part.get_param('name', header='content-disposition') == 'name':
            return part.get_payload(decode=True)
    return None


def sid_from_nzb(data):
    if not data or len(data) > MAX_BODY or b'<!DOCTYPE' in data or b'<!ENTITY' in data:
        return None
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None
    for meta in root.iter():
        if meta.tag.rsplit('}', 1)[-1] == 'meta' and meta.get('type') == NZB_META:
            sid = (meta.text or '').strip()
            return sid if ID_RE.match(sid) else None
    return None


def make_handler(bridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'shelfmark-bridge'

        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def reply(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def authorized(self, params):
            return hmac.compare_digest(params.get('apikey', '').encode(), bridge.cfg.api_key.encode())

        def handle_any(self, body=b''):
            url = urllib.parse.urlsplit(self.path)
            params = dict(urllib.parse.parse_qsl(url.query))
            if url.path == '/health':
                return self.reply(200, 'ok', 'text/plain')
            if not self.authorized(params):
                if 'mode' in params:
                    return self.reply(200, json.dumps({'status': False, 'error': 'API Key Incorrect'}), 'application/json')
                return self.reply(401, '<error code="100" description="Incorrect user credentials"/>', 'application/xml')
            try:
                if url.path.startswith('/nzb/'):
                    nzb = bridge.nzb(urllib.parse.unquote(url.path[5:]))
                    return self.reply(200, nzb, 'application/x-nzb') if nzb else self.reply(404, 'unknown release', 'text/plain')
                if url.path.rstrip('/') != '/api':
                    return self.reply(404, 'not found', 'text/plain')
                if 'mode' in params:
                    result = bridge.sab(params['mode'], params, body, self.headers.get('Content-Type', ''))
                    return self.reply(200, json.dumps(result), 'application/json')
                t = params.get('t', '')
                if t == 'caps':
                    return self.reply(200, bridge.caps(), 'application/xml')
                if t in ('search', 'book'):
                    return self.reply(200, bridge.search(params), 'application/rss+xml')
                return self.reply(200, '<error code="202" description="No such function"/>', 'application/xml')
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                log.warning('%s failed: %s', url.path, e)
                return self.reply(200, f'<error code="900" description={quoteattr("Shelfmark: " + str(e)[:200])}/>', 'application/xml')

        def do_GET(self):
            self.handle_any()

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            if length > MAX_BODY:
                return self.reply(413, 'too large', 'text/plain')
            self.handle_any(self.rfile.read(length))

    return Handler


def main():
    logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO'), format='%(asctime)s %(levelname)s %(message)s')
    cfg = Config()
    cfg.complete.mkdir(parents=True, exist_ok=True)
    bridge = Bridge(cfg, Store(cfg.state_file), Shelfmark(cfg))

    def poller():
        while True:
            try:
                bridge.poll()
            except Exception as e:  # noqa: BLE001 - keep polling whatever Shelfmark does
                log.warning('poll failed: %s', e)
            time.sleep(POLL_SECONDS)

    threading.Thread(target=poller, daemon=True).start()
    log.info('listening on %s', cfg.port)
    ThreadingHTTPServer(('0.0.0.0', cfg.port), make_handler(bridge)).serve_forever()


if __name__ == '__main__':
    main()
