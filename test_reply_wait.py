"""begin_reply_wait / wait_for_reply: long poll on the VPS instead of the model re-reading a chat. No network."""
import asyncio
from contextlib import asynccontextmanager
import json
import unittest

from reply_wait import (POLL_SECONDS, WaitRejected, WaitStore, check_once, create_wait_app, matches, poll,
                        result_payload)

BASE = 'https://tg.example.com'


class Msg:
    def __init__(self, id, out=False, sender_id=7, topic=0):
        self.id, self.out, self.sender_id, self.topic = id, out, sender_id, topic


def record(m):
    return {'id': m.id, 'outgoing': m.out}


def topic_of(m):
    return m.topic


class FakeClient:
    def __init__(self, batches):
        self.batches = batches   # list of message lists returned on successive calls
        self.calls = []

    async def get_messages(self, chat_id, limit, min_id):
        self.calls.append((chat_id, min_id))
        batch = self.batches.pop(0) if self.batches else []
        return [m for m in batch if m.id > min_id]


def fake_telegram(client):
    @asynccontextmanager
    async def telegram():
        yield client
    return telegram


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


SPEC = {'chat_id': 42, 'topic_id': 0, 'sender_id': 0, 'include_outgoing': False, 'after_message_id': 10}


class MatchTests(unittest.TestCase):
    def test_filters(self):
        self.assertFalse(matches(Msg(10), SPEC, topic_of))           # not newer
        self.assertTrue(matches(Msg(11), SPEC, topic_of))
        self.assertFalse(matches(Msg(11, out=True), SPEC, topic_of))  # own message
        self.assertTrue(matches(Msg(11, out=True), {**SPEC, 'include_outgoing': True}, topic_of))
        self.assertFalse(matches(Msg(11, sender_id=8), {**SPEC, 'sender_id': 7}, topic_of))
        self.assertFalse(matches(Msg(11, topic=5), {**SPEC, 'topic_id': 4}, topic_of))
        self.assertTrue(matches(Msg(11, topic=4), {**SPEC, 'topic_id': 4}, topic_of))


class PollTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_new_incoming_oldest_first(self):
        client = FakeClient([[Msg(13), Msg(12, out=True), Msg(11)]])
        found = await check_once(fake_telegram(client), SPEC, record, topic_of)
        self.assertEqual([m['id'] for m in found], [11, 13])
        self.assertEqual(client.calls, [(42, 10)])

    async def test_polls_until_message(self):
        clock = Clock()
        client = FakeClient([[], [Msg(12, out=True)], [Msg(12, out=True), Msg(14)]])
        ticks = []

        async def tick():
            ticks.append(clock())
        out = await poll(fake_telegram(client), SPEC, record, topic_of, clock() + 600, tick, clock.sleep, clock)
        self.assertEqual(out['status'], 'message')
        self.assertEqual([m['id'] for m in out['messages']], [14])
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(clock() - 1000.0, 2 * POLL_SECONDS)

    async def test_timeout(self):
        clock = Clock()
        out = await poll(fake_telegram(FakeClient([])), SPEC, record, topic_of, clock() + 10, None, clock.sleep, clock)
        self.assertEqual(out, {'status': 'timeout', 'messages': []})
        payload = result_payload(SPEC, out)
        self.assertEqual(payload['last_message_id'], 10)

    async def test_rate_limit_is_waited_out(self):
        clock = Clock()

        class Limited(FakeClient):
            async def get_messages(self, chat_id, limit, min_id):
                if not self.calls:
                    self.calls.append('limited')
                    raise ValueError('Telegram rate limit: retry after 5 seconds')
                return await super().get_messages(chat_id, limit, min_id)
        out = await poll(fake_telegram(Limited([[Msg(11)]])), SPEC, record, topic_of, clock() + 60,
                         None, clock.sleep, clock)
        self.assertEqual(out['status'], 'message')
        self.assertGreaterEqual(clock() - 1000.0, 5)


class StoreTests(unittest.TestCase):
    def test_one_shot_secret(self):
        clock = Clock()
        store = WaitStore(BASE, clock)
        wait_id, url, deadline = store.create(SPEC, 5)
        self.assertTrue(url.startswith(f'{BASE}/wait/{wait_id}/'))
        secret = url.rsplit('/', 1)[1]
        with self.assertRaises(WaitRejected):
            store.claim(wait_id, 'x' * 43)
        self.assertEqual(store.claim(wait_id, secret)['chat_id'], 42)
        with self.assertRaises(WaitRejected) as again:
            store.claim(wait_id, secret)
        self.assertEqual(again.exception.status, 409)
        self.assertNotIn(secret, json.dumps(store.waits))

    def test_expiry_and_limits(self):
        clock = Clock()
        store = WaitStore(BASE, clock)
        wait_id, url, _ = store.create(SPEC, 1)
        clock.now += 61
        with self.assertRaises(WaitRejected) as expired:
            store.claim(wait_id, url.rsplit('/', 1)[1])
        self.assertEqual(expired.exception.status, 410)
        with self.assertRaises(ValueError):
            store.create(SPEC, 0)
        with self.assertRaises(ValueError):
            WaitStore(None).create(SPEC, 5)


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, app, path, method='GET'):
        sent = []

        async def receive():
            return {'type': 'http.disconnect'}

        async def send(message):
            sent.append(message)
        await app({'type': 'http', 'method': method, 'path': path}, receive, send)
        body = b''.join(m.get('body', b'') for m in sent[1:])
        return sent[0]['status'], json.loads(body), sent

    async def test_long_poll_returns_message_with_keepalive(self):
        clock = Clock()
        store = WaitStore(BASE, clock)
        _, url, _ = store.create(SPEC, 10)
        batches = [[]] * 10 + [[Msg(15)]]
        app = create_wait_app(store, fake_telegram(FakeClient(list(batches))), record, topic_of, clock.sleep, clock)
        status, payload, sent = await self.call(app, url[len(BASE):])
        self.assertEqual(status, 200)
        self.assertEqual(payload['status'], 'message')
        self.assertEqual(payload['last_message_id'], 15)
        self.assertTrue(any(m.get('body') == b' ' for m in sent))       # keep-alive went out
        status, payload, _ = await self.call(app, url[len(BASE):])      # second use refused
        self.assertEqual(status, 409)

    async def test_bad_path(self):
        app = create_wait_app(WaitStore(BASE), None, record, topic_of)
        status, payload, _ = await self.call(app, '/wait/nope')
        self.assertEqual(status, 404)


if __name__ == '__main__':
    unittest.main()
