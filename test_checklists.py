"""Isolated checklist tests: fake Telegram client, temporary receipts, no network or sends."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS
import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from telethon import errors, functions, types

import checklists
from checklists import checklist_record, register_checklist_tools, clean_items

CHAT = -100500
NOW = datetime.now(timezone.utc)


def media(title, items, done=()):
    todo = types.TodoList(title=types.TextWithEntities(text=title, entities=[]),
                          list=[types.TodoItem(id=i + 1, title=types.TextWithEntities(text=t, entities=[]))
                                for i, t in enumerate(items)],
                          others_can_complete=True)
    return types.MessageMediaToDo(todo=todo, completions=[
        types.TodoCompletion(id=i, completed_by=types.PeerUser(7), date=NOW) for i in done])


class Fake:
    def __init__(self, premium=True):
        self.premium, self.stored, self.calls = premium, {}, []
        self.entity = types.Chat(id=500, title='Баня', photo=types.ChatPhotoEmpty(), participants_count=3,
                                 date=NOW, version=1)
    async def get_input_entity(self, entity): return types.InputPeerChat(500)
    async def get_messages(self, entity, ids): return self.stored.get(ids)
    def _get_response_message(self, request, result, entity): return result
    async def __call__(self, request):
        self.calls.append(type(request).__name__)
        if isinstance(request, functions.messages.SendMediaRequest):
            if not self.premium:
                raise errors.PremiumAccountRequiredError(request=request)
            todo = request.media.todo
            m = NS(id=10, date=NOW, media=types.MessageMediaToDo(todo=todo, completions=[]))
            self.stored[10] = m
            return m
        if isinstance(request, functions.messages.AppendTodoListRequest):
            m = self.stored[request.msg_id]
            m.media.todo.list.extend(request.list)
            return None
        if isinstance(request, functions.messages.ToggleTodoCompletedRequest):
            m = self.stored[request.msg_id]
            done = {c.id for c in m.media.completions} | set(request.completed)
            done -= set(request.incompleted)
            m.media.completions = [types.TodoCompletion(id=i, completed_by=types.PeerUser(1), date=NOW) for i in sorted(done)]
            return None
        raise AssertionError(type(request).__name__)


class Mcp:
    def __init__(self): self.tools = {}
    def tool(self, **_):
        def wrap(fn):
            self.tools[fn.__name__] = fn
            return fn
        return wrap


def setup(fake):
    receipts = {}

    @asynccontextmanager
    async def telegram():
        yield fake

    async def checked_entity(client, chat_id, expected_chat):
        assert chat_id == CHAT and expected_chat == 'Баня'
        return fake.entity, {'chat_id': CHAT, 'name': 'Баня'}

    async def mutate_once(request_id, payload, op):
        if request_id in receipts:
            return {**receipts[request_id], 'duplicate_prevented': True}
        receipts[request_id] = await op()
        return receipts[request_id]

    mcp = Mcp()
    register_checklist_tools(mcp, telegram, checked_entity, mutate_once, None, None)
    return mcp.tools


def run(coro): return asyncio.run(coro)


class ChecklistTests(unittest.TestCase):
    def test_record_reads_completions(self):
        rec = checklist_record(NS(media=media('Оплата', ['Рома — 1000', 'Кот — 1600'], done=[2])))
        self.assertEqual(rec['title'], 'Оплата')
        self.assertEqual([i['completed'] for i in rec['items']], [False, True])
        self.assertEqual(rec['items'][1]['completed_by'], 7)
        self.assertEqual(rec['completed_count'], 1)
        self.assertIsNone(checklist_record(NS(media=None)))

    def test_send_verifies_and_dedupes(self):
        fake = Fake()
        tools = setup(fake)
        r = run(tools['send_checklist'](CHAT, 'Баня', 'Оплата', ['Лёха — 1200', 'Рома — 1000'], 'req-check-1'))
        self.assertTrue(r['sent'])
        self.assertEqual(r['checklist']['total'], 2)
        self.assertTrue(r['checklist']['others_can_complete'])
        again = run(tools['send_checklist'](CHAT, 'Баня', 'Оплата', ['Лёха — 1200', 'Рома — 1000'], 'req-check-1'))
        self.assertTrue(again['duplicate_prevented'])
        self.assertEqual(fake.calls.count('SendMediaRequest'), 1)

    def test_premium_required_is_clear(self):
        tools = setup(Fake(premium=False))
        with self.assertRaisesRegex(ValueError, 'Premium'):
            run(tools['send_checklist'](CHAT, 'Баня', 'Оплата', ['a'], 'req-check-2'))

    def test_append_and_toggle(self):
        fake = Fake()
        tools = setup(fake)
        run(tools['send_checklist'](CHAT, 'Баня', 'Оплата', ['a', 'b'], 'req-check-3'))
        r = run(tools['append_checklist_items'](CHAT, 'Баня', 10, ['c'], 'req-check-4'))
        self.assertEqual([i['id'] for i in r['checklist']['items']], [1, 2, 3])
        r = run(tools['set_checklist_items'](CHAT, 'Баня', 10, 'req-check-5', completed=[1, 3]))
        self.assertEqual([i['completed'] for i in r['checklist']['items']], [True, False, True])
        with self.assertRaisesRegex(ValueError, 'Unknown item ids'):
            run(tools['set_checklist_items'](CHAT, 'Баня', 10, 'req-check-6', completed=[9]))

    def test_item_validation(self):
        with self.assertRaises(ValueError):
            clean_items([])
        with self.assertRaises(ValueError):
            clean_items(['x'] * 31)
        with self.assertRaises(ValueError):
            clean_items(['  '])


if __name__ == '__main__':
    unittest.main()
