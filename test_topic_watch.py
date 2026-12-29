import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import topic_watch as tw


class FormatTest(unittest.TestCase):
    def test_format_has_link_rule_and_rate_for_crypto(self):
        hit = {'rule': 'Крипта', 'label': '🔥 ГУГЛ', 'offer': '500 USDT', 'want': 'рубли сбп'}
        m = {'id': 77, 'name': 'Иван', 'username': 'ivan', 'date': datetime(2026, 1, 5, 9, 5, tzinfo=timezone.utc)}
        chat = {'name': 'Вастрик.Бартер', 'topics': {'23135': 'Обмен крипты'}}
        text = tw.format_hit(hit, m, -1001704983416, chat, 23135, {'vastrik': 87.55, 'google': 83.25})
        self.assertIn('https://t.me/c/1704983416/23135/77', text)
        self.assertIn('05.01 12:05 МСК', text)
        self.assertIn('Вастрик 87.55', text)
        self.assertIn('Иван (@ivan)', text)

    def test_no_rate_line_for_euro(self):
        hit = {'rule': 'Евро IBAN', 'label': '', 'offer': '300 евро iban', 'want': 'рубли'}
        m = {'id': 1, 'name': 'A', 'username': None, 'date': None}
        chat = {'name': 'C', 'topics': {'1': 'T'}}
        self.assertNotIn('Вастрик', tw.format_hit(hit, m, -1001, chat, 1, {'vastrik': 1, 'google': 1}))


class FakeClient:
    def __init__(self):
        self.ads, self.dialogs, self.sent = {}, {}, []

    async def get_messages(self, chat, ids=None, limit=None):
        return self.ads.get(ids) if ids else self.dialogs.get(chat, [])

    async def send_message(self, peer, text, **_):
        self.sent.append((peer, text))


class AutoDmTest(unittest.IsolatedAsyncioTestCase):
    CHAT = -1001

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = {'owner_id': 1, 'bot_token': 'x', 'control_file': '/nonexistent',
               'chats': {str(self.CHAT): {'name': 'C', 'topics': {'5': 'T'}}},
               'auto_dm': {'google': 'G {link}', 'rate': 'R {link}', 'none': 'N {link}', 'per_day': 2, 'quiet': [0, 0]}}
        (Path(tmp.name) / tw.CONFIG_NAME).write_text(json.dumps(cfg))
        self.client, self.pushed = FakeClient(), []

        @asynccontextmanager
        async def telegram():
            yield self.client
        self.w = tw.Watcher(self.client, Path(tmp.name), telegram)
        self.addCleanup(self.w.db.close)
        self.w.rate = {'vastrik': 88.0, 'google': 82.0}

        async def push(text):
            self.pushed.append(text)
        self.w.push = push
        patch = mock.patch.object(tw, 'message_topic_id', lambda msg, forum: 5)
        patch.start()
        self.addCleanup(patch.stop)

    async def ad(self, msg_id, user, text, age=0, dm=True):
        async def peer():
            return user
        msg = SimpleNamespace(id=msg_id, sender_id=user, sender=SimpleNamespace(first_name='A', last_name=None, username=None),
                              message=text, raw_text=text, text=text, rich_message=None, entities=[], get_input_sender=peer,
                              date=datetime.now(timezone.utc) - timedelta(minutes=age))
        self.client.ads[msg_id] = msg
        await self.w.consider(self.CHAT, msg, dm=dm)
        await self.w.send_dms()

    async def test_text_depends_on_rate(self):
        await self.ad(10, 100, '#предлагаю 1000 usdt\n#ищу рубли')
        await self.ad(11, 101, '#предлагаю 1000 usdt\n#ищу рубли\nкурс гугл')
        self.assertEqual(self.client.sent, [(100, 'N https://t.me/c/1/5/10'), (101, 'G https://t.me/c/1/5/11')])
        self.assertIn('Написал от Вас', self.pushed[1])

    async def test_not_written_to(self):
        await self.ad(10, 100, '#предлагаю 1000 usdt\n#ищу рубли\nВастрик курс')
        await self.ad(11, 101, '#предлагаю 300 евро iban\n#ищу рубли')
        await self.ad(12, 102, '#предлагаю 1000 usdt\n#ищу рубли', age=60)
        await self.ad(13, 103, '#предлагаю 1000 usdt\n#ищу рубли', dm=False)
        self.assertEqual(self.client.sent, [])

    async def test_once_per_person_and_daily_limit(self):
        for i, user in enumerate((100, 100, 101, 102)):
            await self.ad(10 + i, user, '#предлагаю 1000 usdt\n#ищу рубли')
        self.assertEqual([p for p, _ in self.client.sent], [100, 101])

    async def test_stops_after_an_answer(self):
        await self.ad(10, 100, '#предлагаю 1000 usdt\n#ищу рубли')
        self.client.dialogs[100] = [SimpleNamespace(out=False, date=datetime.now(timezone.utc) + timedelta(seconds=5))]
        await self.ad(11, 101, '#предлагаю 1000 usdt\n#ищу рубли')
        self.assertEqual(len(self.client.sent), 1)

    async def test_closed_meanwhile_and_pause(self):
        self.w.set_meta('paused', True)
        await self.ad(10, 100, '#предлагаю 1000 usdt\n#ищу рубли')
        self.w.set_meta('paused', False)
        self.w.dm_queue.append((self.CHAT, 5, 99, 'A'))
        await self.w.send_dms()
        self.assertEqual(self.client.sent, [])

    async def test_failure_is_reported_and_not_repeated(self):
        async def broken(*_, **__):
            raise RuntimeError
        self.client.send_message = broken
        await self.ad(10, 100, '#предлагаю 1000 usdt\n#ищу рубли')
        self.assertIn('Не смог написать', self.pushed[-1])
        self.assertEqual(self.w.db.execute('select count(*) from dm').fetchone()[0], 1)

    def test_quiet_hours(self):
        self.assertEqual([tw.quiet_now([23, 7], h) for h in (22, 23, 3, 7)], [False, True, True, False])
        self.assertFalse(tw.quiet_now([0, 0], 5))


if __name__ == '__main__':
    unittest.main()
