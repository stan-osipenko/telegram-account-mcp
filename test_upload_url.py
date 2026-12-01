"""One-shot upload_url: curl -T straight into the private upload store. No network."""
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from attachments import TOKEN_TTL, UploadStore, create_upload_app, upload_base_url

BASE = 'https://tg.example.com'


async def call(app, method, path, chunks):
    events = [{'type': 'http.request', 'body': c, 'more_body': i < len(chunks) - 1}
              for i, c in enumerate(chunks or [b''])]
    sent = []
    async def receive():
        return events.pop(0) if events else {'type': 'http.disconnect'}
    async def send(message):
        sent.append(message)
    await app({'type': 'http', 'method': method, 'path': path}, receive, send)
    return sent[0]['status'], json.loads(sent[1]['body'])


class UploadUrlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = UploadStore(Path(self.tmp.name) / 'uploads', BASE)
        self.app = create_upload_app(self.store)

    def begin(self, data, name='card.png'):
        result = self.store.begin(name, len(data), hashlib.sha256(data).hexdigest(), 'image/png')
        return result, result['upload_url'].removeprefix(BASE)

    async def test_put_then_send_ready(self):
        data = b'\x89PNG' + b'x' * 300000
        result, path = self.begin(data)
        self.assertEqual(result['upload_url_expires_in_seconds'], TOKEN_TTL)
        self.assertIn("curl -sS --fail-with-body -T", result['upload_command'])
        status, body = await call(self.app, 'PUT', path, [data[:100000], data[100000:]])
        self.assertEqual((status, body['sha256_verified']), (200, True))
        stored, meta = self.store.verified(result['upload_id'])
        self.assertEqual(stored.read_bytes(), data)
        self.assertFalse((stored.parent / 'data.part').exists())

    async def test_reused_token_is_rejected(self):
        data = b'hello'
        _, path = self.begin(data)
        self.assertEqual((await call(self.app, 'PUT', path, [data]))[0], 200)
        self.assertEqual((await call(self.app, 'PUT', path, [data]))[0], 410)

    async def test_expired_token(self):
        data = b'hello'
        _, path = self.begin(data)
        with patch('attachments.time.time', return_value=time.time() + TOKEN_TTL + 1):
            self.assertEqual((await call(self.app, 'PUT', path, [data]))[0], 410)

    async def test_wrong_hash_burns_token(self):
        result, path = self.begin(b'hello')
        status, body = await call(self.app, 'PUT', path, [b'HELLO'])
        self.assertEqual(status, 400)
        self.assertIn('SHA-256', body['error'])
        with self.assertRaises(ValueError):
            self.store.verified(result['upload_id'])
        self.assertEqual((await call(self.app, 'PUT', path, [b'hello']))[0], 410)

    async def test_oversize_and_short_body(self):
        _, path = self.begin(b'hello')
        status, body = await call(self.app, 'PUT', path, [b'hello', b'!'])
        self.assertEqual(status, 413)
        _, path = self.begin(b'hello')
        self.assertEqual((await call(self.app, 'PUT', path, [b'hel']))[0], 400)

    async def test_foreign_upload_id_and_bad_token(self):
        first, first_path = self.begin(b'one')
        second, _ = self.begin(b'two')
        secret = first_path.rsplit('/', 1)[1]
        status, _ = await call(self.app, 'PUT', f"/upload/{second['upload_id']}/{secret}", [b'two'])
        self.assertEqual(status, 403)
        status, _ = await call(self.app, 'PUT', f"/upload/{first['upload_id']}/{'A' * 43}", [b'one'])
        self.assertEqual(status, 403)
        self.assertEqual((await call(self.app, 'PUT', '/upload/' + '0' * 32 + '/' + secret, [b'one']))[0], 403)
        self.assertEqual((await call(self.app, 'PUT', '/upload/../../etc', [b'x']))[0], 404)
        self.assertEqual((await call(self.app, 'GET', first_path, []))[0], 405)
        self.assertEqual((await call(self.app, 'PUT', first_path, [b'one']))[0], 200)

    async def test_append_and_put_do_not_mix(self):
        import base64
        _, path = self.begin(b'hello')
        upload_id = path.split('/')[2]
        self.store.append(upload_id, 0, base64.b64encode(b'he').decode())
        self.assertEqual((await call(self.app, 'PUT', path, [b'hello']))[0], 409)

    def test_no_url_without_public_address_and_base_resolution(self):
        plain = UploadStore(Path(self.tmp.name) / 'u2').begin('a.txt', 1, 'a' * 64, 'text/plain')
        self.assertNotIn('upload_url', plain)
        private = Path(self.tmp.name)
        self.assertEqual(upload_base_url(private, {'public_url': 'https://a.example/'}), 'https://a.example')
        self.assertEqual(upload_base_url(private, {'allowed_hosts': ['127.0.0.1:*', 'b.example']}), 'https://b.example')
        (private / 'public-host').write_text('c.example\n')
        self.assertEqual(upload_base_url(private, {}), 'https://c.example')
        self.assertIsNone(upload_base_url(Path(self.tmp.name) / 'none', {}))


if __name__ == '__main__':
    unittest.main()
