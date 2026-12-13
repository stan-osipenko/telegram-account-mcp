import asyncio
import json
import sys
import tempfile
import types as _t
import unittest
from pathlib import Path

import signature_swap as ss


def _install_fake_telethon():
    """signature_swap._apply does `from telethon import functions, types, errors` only in the
    reaction branch. telethon isn't installed in the test env, so provide a minimal stand-in that
    records the SendReactionRequest built, letting the reaction path be tested without Telegram."""
    tl = _t.ModuleType('telethon')
    functions = _t.ModuleType('telethon.functions')
    messages = _t.SimpleNamespace(SendReactionRequest=lambda **kw: ('SendReaction', kw))
    functions.messages = messages
    types_mod = _t.SimpleNamespace(
        ReactionCustomEmoji=lambda document_id: ('custom', document_id),
        ReactionEmoji=lambda emoticon: ('emoji', emoticon))
    class DocumentInvalidError(Exception):
        pass
    class ReactionInvalidError(Exception):
        pass
    errors = _t.SimpleNamespace(DocumentInvalidError=DocumentInvalidError,
                                ReactionInvalidError=ReactionInvalidError)
    tl.functions, tl.types, tl.errors = functions, types_mod, errors
    sys.modules['telethon'] = tl
    return tl


class ReactionFakeClient:
    """Records SendReactionRequest calls; raise_name makes the FIRST send raise that telethon error."""
    def __init__(self, raise_name=None):
        self.sent = []
        self.raise_name = raise_name

    async def get_input_entity(self, chat_id):
        return ('peer', chat_id)

    async def __call__(self, request):
        import telethon
        name, kw = request
        if self.raise_name and kw['reaction'][0][0] == 'custom':
            exc = getattr(telethon.errors, self.raise_name)
            self.raise_name = None
            raise exc()
        self.sent.append(kw)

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

    def test_edit_and_reaction_coexist(self):
        ss.schedule(self.dir, 10, 5, 100.0, 'html')
        ss.schedule_reaction(self.dir, 10, 5, 100.0, '999', '👌')  # same msg, different op → both kept
        self.assertEqual(len(ss._read(ss.queue_path(self.dir))), 2)


class Reaction(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        _install_fake_telethon()

    def tearDown(self):
        sys.modules.pop('telethon', None)

    def test_swaps_to_static_custom(self):
        ss.schedule_reaction(self.dir, -100, 7, 100.0, '5256105419780174668', '👌')
        client = ReactionFakeClient()
        done = asyncio.run(ss.run_due(client, self.dir, now=500.0))
        self.assertEqual(done, [(-100, 7)])
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0]['reaction'], [('custom', 5256105419780174668)])
        self.assertEqual(client.sent[0]['msg_id'], 7)
        self.assertEqual(ss._read(ss.queue_path(self.dir)), [])

    def test_fallback_when_custom_refused(self):
        ss.schedule_reaction(self.dir, -100, 7, 100.0, '5256105419780174668', '👌')
        client = ReactionFakeClient(raise_name='ReactionInvalidError')
        done = asyncio.run(ss.run_due(client, self.dir, now=500.0))
        self.assertEqual(done, [(-100, 7)])
        self.assertEqual(client.sent[-1]['reaction'], [('emoji', '👌')])

    def test_no_fallback_refused_drops(self):
        ss.schedule_reaction(self.dir, -100, 7, 100.0, '5256105419780174668', None)
        client = ReactionFakeClient(raise_name='ReactionInvalidError')
        done = asyncio.run(ss.run_due(client, self.dir, now=500.0))
        self.assertEqual(done, [(-100, 7)])  # terminal (ReactionInvalid) → dropped, no infinite retry
        self.assertEqual(ss._read(ss.queue_path(self.dir)), [])


if __name__ == '__main__':
    unittest.main()
