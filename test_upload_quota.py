"""A sent file gives its upload space back; retries and several chats keep working. No network."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import attachments
from attachments import RETENTION, SENT_GRACE, UploadStore, register_attachment_tools
import server


class Registry:
    def __init__(self):
        self.tools = {}

    def tool(self, **_):
        return lambda function: self.tools.setdefault(function.__name__, function)


class QuotaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.private = Path(self.tmp.name)
        for item in (patch.object(server, 'PRIVATE', self.private), patch.object(attachments, 'MAX_RESERVED', 100)):
            item.start()
            self.addCleanup(item.stop)
        self.sent, self.fail, self.during = [], False, None
        self.start()

    def start(self):
        """Register the tools as a fresh process would."""
        async def send_file(entity, path, **kwargs):
            if self.during:
                self.during()
            if self.fail:
                raise ConnectionError('lost')
            self.sent.append((entity, Path(path).read_bytes()))
            return SimpleNamespace(id=len(self.sent), date=datetime.now(timezone.utc))

        @asynccontextmanager
        async def telegram():
            yield SimpleNamespace(send_file=send_file)

        async def checked(client, chat_id, expected):
            return chat_id, {'chat_id': chat_id}

        async def flag(*_):
            return {}
        patcher = patch.object(attachments, 'flag_unread', flag)
        patcher.start()
        self.addCleanup(patcher.stop)
        registry = Registry()
        self.store = register_attachment_tools(registry, self.private, telegram, checked, server.mutate_once,
                                               None, None)
        self.send = registry.tools['send_file']

    def stage(self, letter, size=40):
        data = letter.encode() * size
        uid = self.store.begin(letter + '.bin', size, hashlib.sha256(data).hexdigest(), 'application/zip')['upload_id']
        (self.store.location(uid) / 'data').write_bytes(data)
        return uid

    def stored(self, uid):
        return (self.store.location(uid) / 'data').exists()

    async def test_sent_files_make_room_oldest_first(self):
        uids = []
        for n, letter in enumerate('abcdefgh'):
            uids.append(self.stage(letter))
            await self.send(5, 'x', uids[-1], f'request-{n}')
        self.assertEqual([self.stored(u) for u in uids], [False] * 6 + [True] * 2)

    async def test_retry_after_the_bytes_are_gone_returns_the_receipt(self):
        uid = self.stage('a')
        first = await self.send(5, 'x', uid, 'request-1')
        with patch('attachments.time.time', return_value=time.time() + SENT_GRACE + 5):
            self.store.sweep()
        self.assertFalse(self.stored(uid))
        again = await self.send(5, 'x', uid, 'request-1')
        self.assertTrue(again['duplicate_prevented'])
        self.assertEqual((again['message_id'], len(self.sent)), (first['message_id'], 1))
        with self.assertRaisesRegex(ValueError, 'already sent'):
            await self.send(6, 'y', uid, 'request-2')
        rows = sqlite3.connect(self.private / 'sent-receipts.sqlite3').execute('SELECT request_id FROM sends').fetchall()
        self.assertEqual(rows, [('request-1',)])     # the refused send did not burn its request_id

    async def test_one_upload_to_several_chats(self):
        uid = self.stage('a')
        for chat in (5, 6, 7):
            await self.send(chat, 'x', uid, f'request-{chat}')
            self.store.sweep()
        self.assertEqual([chat for chat, _ in self.sent], [5, 6, 7])
        self.assertTrue(self.stored(uid))

    async def test_file_being_sent_again_is_not_evicted(self):
        uid = self.stage('a')
        await self.send(5, 'x', uid, 'request-1')
        self.stage('b')

        def begin_meanwhile():
            with self.assertRaisesRegex(ValueError, 'quota'):
                self.stage('c')
        self.during = begin_meanwhile
        await self.send(6, 'x', uid, 'request-2')
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(attachments.SENDING)

    async def test_unsent_and_uncertain_uploads_stay_and_the_error_explains(self):
        uncertain, unsent = self.stage('a'), self.stage('b')
        self.fail = True
        with self.assertRaises(ConnectionError):
            await self.send(5, 'x', uncertain, 'request-1')
        with self.assertRaises(ValueError) as caught:
            self.stage('c')
        _, meta = self.store.metadata(uncertain)
        when = datetime.fromtimestamp(meta['created_at'] + RETENTION, timezone.utc)
        self.assertIn('2 uploads that were not sent', str(caught.exception))
        self.assertIn(f'{when:%Y-%m-%d %H:%M} UTC', str(caught.exception))
        self.assertTrue(self.stored(uncertain) and self.stored(unsent))

    async def test_start_frees_only_files_the_receipts_prove(self):
        old, unsent = self.stage('a', 20), self.stage('b', 20)
        twins = [self.stage('c', 20), self.stage('c', 20)]
        await self.send(5, 'x', old, 'request-1')
        await self.send(5, 'x', twins[0], 'request-2')
        for uid in (old, twins[0]):                  # as 1.35.1 left them
            folder, meta = self.store.metadata(uid)
            del meta['sent_at']
            self.store.save(folder, meta)
        with patch('attachments.time.time', return_value=time.time() + SENT_GRACE + 5):
            self.start()
        self.assertEqual([self.stored(u) for u in (old, unsent, *twins)], [False, True, True, True])
        self.assertTrue((await self.send(5, 'x', old, 'request-1'))['duplicate_prevented'])


if __name__ == '__main__':
    unittest.main()
