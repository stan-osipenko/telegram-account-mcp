"""One-shot download_url: an attachment goes to the assistant's disk by curl. No network."""
from contextlib import asynccontextmanager
import hashlib
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from downloads import MAX_TRIES, PREFIX, TOKEN_TTL, register_download_tool, safe_name

BASE = 'https://tg.example.com'
DATA = b'PK\x03\x04' + bytes(range(256)) * 2500


async def call(app, path, method='GET'):
    sent = []
    async def send(message):
        sent.append(message)
    await app({'type': 'http', 'method': method, 'path': path}, None, send)
    return sent[0]['status'], b''.join(m.get('body', b'') for m in sent[1:]), dict(sent[0]['headers'])


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.private = Path(tmp.name)
        self.message = SimpleNamespace(chat_id=-5, edit_date=None, photo=None, document=SimpleNamespace(id=9),
            file=SimpleNamespace(name='План $(rm -rf ~)".XLSX', mime_type='application/x', size=len(DATA)))
        message = self.message
        class Client:
            async def get_messages(self, chat_id, ids):
                return message
            async def download_media(self, message, file):
                Path(file).write_bytes(DATA)
        @asynccontextmanager
        async def telegram():
            yield Client()
        self.telegram = telegram
        self.tool, self.app = self.register(BASE)

    def register(self, base):
        mcp = SimpleNamespace(tool=lambda **_: lambda f: f)
        return register_download_tool(mcp, self.private, self.telegram, None, base)

    async def begin(self):
        with patch('admin_tools.require_message_chat'):
            return await self.tool(-5, 7)

    async def test_file_arrives_whole_and_retries_are_limited(self):
        result = await self.begin()
        path = result['download_url'].removeprefix(BASE)
        self.assertTrue(path.startswith(PREFIX))
        self.assertNotIn('base64', result)
        for _ in range(MAX_TRIES):
            status, body, headers = await call(self.app, path)
            self.assertEqual((status, hashlib.sha256(body).hexdigest()), (200, result['sha256']))
            self.assertEqual(int(headers[b'content-length']), result['size'])
        self.assertEqual((await call(self.app, path))[0], 410)

    async def test_expired_foreign_and_wrong_requests(self):
        path = (await self.begin())['download_url'].removeprefix(BASE)
        other = (await self.begin())['download_url'].removeprefix(BASE)
        mixed = path.rsplit('/', 1)[0] + '/' + other.rsplit('/', 1)[1]
        self.assertEqual((await call(self.app, mixed))[0], 403)
        self.assertEqual((await call(self.app, PREFIX + '../../etc/passwd'))[0], 404)
        self.assertEqual((await call(self.app, path, 'PUT'))[0], 405)
        with patch('downloads.time.time', return_value=time.time() + TOKEN_TTL + 1):
            self.assertEqual((await call(self.app, path))[0], 410)
        for cached in (self.private / 'attachments').iterdir():
            cached.unlink()
        self.assertEqual((await call(self.app, path))[0], 410)

    async def test_sender_filename_never_reaches_the_command(self):
        result = await self.begin()
        self.assertIn('-o "attachment_7.xlsx"', result['download_command'])
        self.assertNotIn('rm -rf', result['download_command'])
        self.assertEqual(safe_name(7, None), 'attachment_7')
        self.assertEqual(safe_name(7, 'a.`id`'), 'attachment_7')

    async def test_limits_and_no_public_address(self):
        self.message.file.size = 33 * 1024 * 1024
        with self.assertRaises(ValueError):
            await self.begin()
        self.tool, _ = self.register(None)
        with self.assertRaises(ValueError):
            await self.begin()


if __name__ == '__main__':
    unittest.main()
