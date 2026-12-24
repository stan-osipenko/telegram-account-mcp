"""One-shot download_url: an attachment goes to the assistant's disk by curl. No network."""
from contextlib import asynccontextmanager
import asyncio
import hashlib
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

import downloads
import video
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
        self.message.file.size = 201 * 1024 * 1024
        with self.assertRaises(ValueError):
            await self.begin()
        self.tool, _ = self.register(None)
        with self.assertRaises(ValueError):
            await self.begin()

    def big(self, parts):
        """Files above 1000 bytes count as big; `parts` are blocks, exceptions or events, in order."""
        outer, self.locked, self.offsets = self, False, []
        class Client:
            async def get_messages(self, chat_id, ids):
                return outer.message
            async def iter_download(self, message, offset, request_size):
                outer.assertFalse(outer.locked)
                outer.offsets.append(offset)
                while parts:
                    part = parts.pop(0)
                    if isinstance(part, Exception):
                        raise part
                    if isinstance(part, asyncio.Event):
                        await part.wait()
                    else:
                        yield part
        @asynccontextmanager
        async def telegram():
            self.locked = True
            try:
                yield Client()
            finally:
                self.locked = False
        self.telegram = telegram
        self.tool, self.app = self.register(BASE)
        limit = patch.object(downloads, 'SMALL_FILE', 1000)
        limit.start()
        self.addCleanup(limit.stop)

    async def test_big_file_is_fetched_without_the_lock_and_resumes_after_a_pause(self):
        pause = RuntimeError('flood')
        pause.seconds = 0
        self.big([DATA[:4096], pause, DATA[4096:]])
        with patch('downloads.asyncio.sleep'):
            result = await self.begin()
        self.assertEqual((result['status'], result['sha256']), ('ready', hashlib.sha256(DATA).hexdigest()))
        self.assertEqual(self.offsets, [0, 4096])

    async def test_slow_big_file_is_reported_and_then_joined(self):
        gate = asyncio.Event()
        self.big([DATA[:4096], gate, DATA[4096:]])
        with patch.object(downloads, 'BIG_WAIT', 0.05):
            first = await self.begin()
            self.assertEqual(first['status'], 'downloading')
            self.assertNotIn('download_url', first)
            gate.set()
            self.assertEqual((await self.begin())['status'], 'ready')
        self.assertEqual(self.offsets, [0])

    async def test_failed_big_file_leaves_nothing_and_can_be_repeated(self):
        parts = [DATA[:4096]]
        self.big(parts)
        with self.assertRaisesRegex(ValueError, 'Telegram sent 4096 of'):
            await self.begin()
        self.assertEqual(list((self.private / 'attachments').iterdir()), [])
        parts.append(DATA)
        self.assertEqual((await self.begin())['status'], 'ready')

    async def test_big_file_needs_free_disk_space(self):
        self.big([DATA])
        with patch('downloads.shutil.disk_usage', return_value=SimpleNamespace(free=len(DATA))):
            with self.assertRaisesRegex(ValueError, 'disk space'):
                await self.begin()

    def test_make_room_deletes_only_the_oldest_and_spares_running_downloads(self):
        now = time.time()
        for name, age in (('run.part', 60), ('old', 50), ('new', 10), ('dead.part', 9000)):
            (self.private / name).write_bytes(b'x' * 10)
            os.utime(self.private / name, (now - age, now - age))
        with patch.object(video, 'CACHE_LIMIT', 40):
            video.make_room(self.private, 20)
        self.assertEqual({p.name for p in self.private.iterdir()}, {'run.part', 'new'})


if __name__ == '__main__':
    unittest.main()
