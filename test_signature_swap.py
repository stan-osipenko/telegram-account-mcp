import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import signature_swap as ss

ANIMATED = '5256064385662626574'
STATIC = '5256105419780174668'


class FakeClient:
    """Records edit_message calls; optionally raises a named Telegram error once."""
    def __init__(self, raise_name=None):
        self.edits = []
        self.raise_name = raise_name

    async def edit_message(self, chat_id, message_id, text, parse_mode=None):
        if self.raise_name:
            name, self.raise_name = self.raise_name, None
            raise type(name, (Exception,), {})()
        self.edits.append((chat_id, message_id, text, parse_mode))


class SwapText(unittest.TestCase):
    def test_only_emoji_id_changes(self):
        html = f"Готово <tg-emoji emoji-id=\"{ANIMATED}\">🏗</tg-emoji> — Альтер"
        out = ss.swap_text(html, ANIMATED, STATIC)
        self.assertIn(f'emoji-id="{STATIC}"', out)
        self.assertNotIn(ANIMATED, out)
        self.assertEqual(out.replace(STATIC, ANIMATED), html)  # visible text identical

    def test_has_animated(self):
        self.assertTrue(ss.has_animated(f'<tg-emoji emoji-id="{ANIMATED}">x</tg-emoji>', ANIMATED))
        self.assertFalse(ss.has_animated('нет значка', ANIMATED))
        self.assertFalse(ss.has_animated(f'<tg-emoji emoji-id="{STATIC}">x</tg-emoji>', ANIMATED))


class Queue(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_dedup_by_message(self):
        ss.schedule(self.dir, 10, 5, 100.0, 'a')
        ss.schedule(self.dir, 10, 5, 200.0, 'b')  # same (chat,msg) replaces
        ss.schedule(self.dir, 10, 6, 300.0, 'c')
        entries = ss._read(ss.queue_path(self.dir))
        self.assertEqual(len(entries), 2)
        self.assertEqual(next(e for e in entries if e['message_id'] == 5)['html'], 'b')

    def test_not_due_stays(self):
        ss.schedule(self.dir, 10, 5, 1000.0, 'later')
        client = FakeClient()
        done = asyncio.run(ss.run_due(client, self.dir, now=500.0))
        self.assertEqual(done, [])
        self.assertEqual(client.edits, [])
        self.assertEqual(len(ss._read(ss.queue_path(self.dir))), 1)

    def test_due_edits_and_clears(self):
        html = f'<tg-emoji emoji-id="{STATIC}">x</tg-emoji>'
        ss.schedule(self.dir, 10, 5, 100.0, html)
        client = FakeClient()
        done = asyncio.run(ss.run_due(client, self.dir, now=500.0))
        self.assertEqual(done, [(10, 5)])
        self.assertEqual(client.edits, [(10, 5, html, 'html')])
        self.assertEqual(ss._read(ss.queue_path(self.dir)), [])

    def test_terminal_error_drops(self):
        ss.schedule(self.dir, 10, 5, 100.0, 'x')
        client = FakeClient(raise_name='MessageNotModified')
        done = asyncio.run(ss.run_due(client, self.dir, now=500.0))
        self.assertEqual(done, [(10, 5)])
        self.assertEqual(ss._read(ss.queue_path(self.dir)), [])


if __name__ == '__main__':
    unittest.main()
