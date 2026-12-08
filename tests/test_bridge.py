import json
import random
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge  # noqa: E402

KEY = 'k' * 32
RELEASE = {'source': 'direct_download', 'source_id': 'abc123', 'title': 'Project Hail Mary',
           'format': 'epub', 'size': '5.3MB', 'language': 'en',
           'info_url': 'https://example.invalid/md5/abc123', 'extra': {'author': 'Andy Weir', 'year': '2021'}}


class FakeShelfmark:
    """Answers the four Shelfmark endpoints the bridge uses."""

    def __init__(self, incoming):
        self.incoming = incoming
        self.status = {}
        self.downloads = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith('/api/releases'):
                    return self.send({'releases': [RELEASE, {'source_id': 'bad id!', 'source': 'x'}]})
                if self.path == '/api/status':
                    return self.send(fake.status)
                self.send_error(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fake.downloads.append(body)
                self.send({'status': 'queued'})

            def do_DELETE(self):
                self.send({'status': 'cancelled'})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'


def multipart(nzb_bytes):
    boundary = 'XYZBOUNDARY'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="name"; filename="a.nzb"\r\n'
            'Content-Type: application/x-nzb\r\n\r\n').encode() + nzb_bytes + f'\r\n--{boundary}--\r\n'.encode()
    return body, f'multipart/form-data; boundary={boundary}'


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / 'apikey').write_text(KEY)
        self.incoming = self.tmp / 'incoming'
        self.incoming.mkdir()
        self.shelfmark = FakeShelfmark(self.incoming)
        cfg = bridge.Config({'SHELFMARK_URL': self.shelfmark.url, 'SHELFMARK_USER_ID': '7',
                             'INCOMING_DIR': str(self.incoming), 'COMPLETE_DIR': str(self.tmp / 'complete'),
                             'STATE_FILE': str(self.tmp / 'state.json'), 'API_KEY_FILE': str(self.tmp / 'apikey'),
                             'PUBLIC_URL': 'http://bridge.test', 'DOCK_DIR': str(self.tmp / 'dock')})
        self.bridge = bridge.Bridge(cfg, bridge.Store(cfg.state_file), bridge.Shelfmark(cfg))
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), bridge.make_handler(self.bridge))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        for server in (self.server, self.shelfmark.server):
            server.shutdown()
            server.server_close()

    def get(self, path, **params):
        params.setdefault('apikey', KEY)
        with urllib.request.urlopen(f'{self.base}{path}?{urllib.parse.urlencode(params)}') as r:
            return r.read()

    def sab(self, **params):
        return json.loads(self.get('/api', output='json', **params))

    def grab(self):
        self.get('/api', t='search', q='Project Hail Mary Andy Weir')
        body, ctype = multipart(self.get('/nzb/abc123'))
        req = urllib.request.Request(
            f'{self.base}/api?mode=addfile&output=json&cat=books&apikey={KEY}&nzbname=bookorbit-2-' + 'a' * 64 + '-Project',
            body, headers={'Content-Type': ctype}, method='POST')
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def test_caps_and_search(self):
        self.assertIn(b'<caps>', self.get('/api', t='caps'))
        rss = self.get('/api', t='search', q='Project Hail Mary').decode()
        self.assertIn('Andy Weir - Project Hail Mary (2021) [epub]', rss)
        self.assertIn('name="size" value="5557452"', rss)
        self.assertNotIn('bad id!', rss)

    def test_slow_search_is_cached(self):
        gate = threading.Event()
        real = self.bridge.shelfmark.search
        self.bridge.shelfmark.search = lambda text: (gate.wait(), real(text))[1]
        old_wait, bridge.SEARCH_WAIT = bridge.SEARCH_WAIT, 0.2
        try:
            self.assertNotIn('Project Hail Mary', self.get('/api', t='search', q='slow one').decode())
            gate.set()
            time.sleep(0.3)
            self.assertIn('Project Hail Mary', self.get('/api', t='search', q='slow one').decode())
        finally:
            bridge.SEARCH_WAIT = old_wait

    def test_wrong_key_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get('/api', t='caps', apikey='wrong')
        self.assertEqual(e.exception.code, 401)
        self.assertFalse(self.sab(mode='version', apikey='wrong')['status'])

    def test_sab_basics(self):
        self.assertEqual(self.sab(mode='version')['version'], '4.5.0')
        names = [c['name'] for c in self.sab(mode='get_config', section='categories')['config']['categories']]
        self.assertIn('books', names)

    def test_full_download(self):
        added = self.grab()
        self.assertTrue(added['status'])
        nzo = added['nzo_ids'][0]
        self.assertEqual(self.shelfmark.downloads[0]['on_behalf_of_user_id'], 7)
        self.assertEqual(self.sab(mode='queue')['queue']['slots'][0]['status'], 'Queued')

        self.shelfmark.status = {'downloading': {'abc123': {'progress': 40}}}
        self.bridge.poll()
        slot = self.sab(mode='queue')['queue']['slots'][0]
        self.assertEqual((slot['status'], slot['percentage']), ('Downloading', '40'))

        book = self.incoming / 'Andy Weir' / 'Project Hail Mary.epub'
        book.parent.mkdir()
        book.write_bytes(b'epub')
        self.shelfmark.status = {'complete': {'abc123': {'download_path': str(book)}}}
        self.bridge.poll()
        hist = self.sab(mode='history')['history']['slots'][0]
        self.assertEqual(hist['status'], 'Completed')
        self.assertTrue((Path(hist['storage']) / 'Project Hail Mary.epub').exists())
        self.assertFalse(book.exists())
        self.assertEqual(list(self.incoming.iterdir()), [])

        self.assertTrue(self.sab(mode='history', name='delete', value=nzo, del_files='1')['status'])
        self.assertFalse(Path(hist['storage']).exists())
        self.assertEqual(self.sab(mode='history')['history']['slots'], [])

    def test_shelfmark_own_download_goes_to_dock(self):
        book = self.incoming / 'Someone' / 'Other.epub'
        book.parent.mkdir()
        book.write_bytes(b'epub')
        self.shelfmark.status = {'complete': {'zzz': {'download_path': str(book)}}}
        self.bridge.poll()
        self.assertTrue((self.tmp / 'dock' / 'Someone' / 'Other.epub').exists())
        self.assertFalse(book.exists())

    def test_file_outside_incoming_fails(self):
        self.grab()
        outside = self.tmp / 'elsewhere.epub'
        outside.write_bytes(b'x')
        self.shelfmark.status = {'complete': {'abc123': {'download_path': str(outside)}}}
        self.bridge.poll()
        self.assertEqual(self.sab(mode='history')['history']['slots'][0]['status'], 'Failed')
        self.assertTrue(outside.exists())

    def test_error_reported(self):
        self.grab()
        self.shelfmark.status = {'error': {'abc123': {'status_message': 'no mirror'}}}
        self.bridge.poll()
        self.assertEqual(self.sab(mode='history')['history']['slots'][0]['fail_message'], 'no mirror')

    def test_state_survives_restart(self):
        self.grab()
        again = bridge.Store(self.bridge.cfg.state_file)
        self.assertEqual(len(again.jobs), 1)
        self.assertIn('abc123', again.releases)


class FuzzTest(unittest.TestCase):
    """Random and hostile input to the two parsers that read BookOrbit's uploads."""

    def test_random_bytes(self):
        rng = random.Random(1)
        for _ in range(3000):
            blob = bytes(rng.randrange(256) for _ in range(rng.randrange(400)))
            self.assertIsNone(bridge.sid_from_nzb(blob))
            bridge.nzb_from_form(blob, 'multipart/form-data; boundary=' + blob[:10].hex())

    def test_entity_expansion_refused(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE n [<!ENTITY a "aaaa">]><nzb><head><meta type="x-shelfmark-id">&a;</meta></head></nzb>'
        self.assertIsNone(bridge.sid_from_nzb(bomb))

    def test_bad_ids_refused(self):
        for sid in ('../../etc', 'a b', '', 'x' * 300):
            nzb = f'<nzb><head><meta type="x-shelfmark-id">{sid}</meta></head></nzb>'.encode()
            self.assertIsNone(bridge.sid_from_nzb(nzb))

    def test_safe_name(self):
        for name in ('../../x', '/etc/passwd', '..', 'a\x00b'):
            self.assertNotIn('/', bridge.safe_name(name))
            self.assertNotIn(bridge.safe_name(name), ('', '.', '..'))


if __name__ == '__main__':
    unittest.main()
