"""begin_reply_wait / subscriptions / rules: long poll on the VPS instead of the model re-reading chats.
Fake Telegram and clock, no network."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
import unittest

from telethon.tl import types

from deploy.subscription_watchdog import silence
from reply_wait import (CLAIM_SECONDS, MAX_ACTIVE, POLL_SECONDS, Context, Rule, WaitRejected, WaitStore,
                        create_wait_app, parse_after, result_payload, rule_for, run_watch, validate_rules)

BASE = 'https://tg.example.com'
SUPPLY, TAMARA, PROJECT = -1001647341166, 6908831108, -1005763750009


class File:
    def __init__(self, name):
        self.name = name


class Msg:
    def __init__(self, chat, id, text='', out=False, sender_id=7, topic=0, reply_to=None, file=None):
        self.chat, self.id, self.message, self.out, self.sender_id = chat, id, text, out, sender_id
        self.topic, self.reply_to_msg_id = topic, reply_to
        self.file = File(file) if file else None


def rich_msg(chat, id, *paragraphs, part=None):
    """As Telegram stores rich messages: the plain text is empty."""
    message = Msg(chat, id)
    message.rich_message = types.RichMessage(
        blocks=[types.PageBlockParagraph(types.TextConcat([types.TextBold(types.TextPlain(p)), types.TextPlain('.')]))
                for p in paragraphs], photos=[], documents=[], part=part)
    return message


class World:
    """Chats whose messages appear at given clock times."""

    def __init__(self, clock):
        self.clock, self.timeline, self.fetches, self.history_calls = clock, [], 0, []

    def add(self, at, message):
        self.timeline.append((at, message))

    def visible(self, chat):
        return [m for at, m in self.timeline if m.chat == chat and at <= self.clock()]

    async def get_messages(self, chat, limit, min_id, reverse):
        self.history_calls.append((chat, min_id))
        return sorted([m for m in self.visible(chat) if m.id > min_id], key=lambda m: m.id)[:limit]

    async def fetch(self, client, chats):
        self.fetches += 1
        return {c: max([m.id for m in self.visible(c)], default=0) for c in chats}

    def telegram(self):
        world = self

        @asynccontextmanager
        async def telegram():
            yield world
        return telegram


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)


def record(m):
    return {'id': m.id, 'chat_id': m.chat, 'text': m.message, 'sender_name': 'Test', 'outgoing': m.out}


def make(clock=None, rules_dir=None):
    clock = clock or Clock()
    world = World(clock)
    ctx = Context(world.telegram(), record, lambda m: m.topic, rules_dir, clock.sleep, clock, world.fetch)
    return clock, world, ctx


def spec(after, rules=None, rules_id=None, **extra):
    return {'after': {str(c): i for c, i in after.items()}, 'topic_id': 0, 'sender_id': 0,
            'include_outgoing': False, 'rules': rules, 'rules_id': rules_id, **extra}


# Boris's sample (правила.json) in the connector's format.
SAMPLE = validate_rules({
    'default': {'mode': 'filter',
                'include_strong': ['#мвд', 'мвд', 'сколково', '140826115536', 'проф-с'],
                'include': ['табель', 'план-факт', 'решетк', 'упд'],
                'exclude': ['шарья', 'вмз', 'брестская', 'векстрой', 'омк', 'тендер'],
                'wake_empty_with_file': True},
    'chats': {str(PROJECT): {'mode': 'all'},
              str(SUPPLY): {'wake_reply_to': [29012, 29041]}}})


class RuleTests(unittest.TestCase):
    def decide(self, chat, message):
        return rule_for(SAMPLE, chat).decide(message)[0]

    def test_sample_rules(self):
        self.assertFalse(self.decide(SUPPLY, Msg(SUPPLY, 1, 'RE: Тендер ВМЗ')))
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 2, 'Сколково МВД [ID 140826115536]. Счёт')))
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 3, 'ок, принял', reply_to=29041)))
        self.assertFalse(self.decide(SUPPLY, Msg(SUPPLY, 4, 'ок, принял', reply_to=1)))
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 5, '', file='scan.pdf')))
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 6, 'Решётки привезли')))            # ё = е
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 7, 'Проф‑С: счёт')))            # any dash
        self.assertFalse(self.decide(SUPPLY, Msg(SUPPLY, 8, 'УПД для Векстрой')))             # stop beats include
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 9, 'УПД МВД для Векстрой')))          # strong beats stop
        self.assertTrue(self.decide(SUPPLY, Msg(SUPPLY, 10, '', file='Табель_декабрь.xlsx')))
        self.assertTrue(self.decide(PROJECT, Msg(PROJECT, 11, 'RE: Тендер ВМЗ')))            # mode all
        self.assertTrue(self.decide(TAMARA, Msg(TAMARA, 12, 'Табель за неделю')))           # default rule

    def test_regex_senders_and_no_rules(self):
        rule = Rule(validate_rules({'default': {'mode': 'filter', 'include': [r're:\bсч[её]т\s*№\s*\d+'],
                                                'wake_senders': [99]}})['default'])
        self.assertTrue(rule.decide(Msg(1, 1, 'Счет № 15'))[0])
        self.assertFalse(rule.decide(Msg(1, 2, 'счетчик'))[0])
        self.assertTrue(rule.decide(Msg(1, 3, 'что угодно', sender_id=99))[0])
        self.assertTrue(rule_for(None, 1).decide(Msg(1, 4, 'что угодно'))[0])

    def test_rich_messages_are_filtered_by_their_text(self):
        rule = Rule(validate_rules({'default': {'mode': 'filter', 'include': ['агенту мвд', 'табель'],
                                                'include_strong': ['срочно'], 'exclude': ['тендер']}})['default'])
        self.assertEqual(rule.decide(rich_msg(1, 1, 'Агенту МВД', 'проверьте'))[1], 'include: агенту мвд')
        self.assertEqual(rule.decide(rich_msg(1, 2, 'Табель', 'Тендер'))[1], 'stop: тендер')
        self.assertEqual(rule.decide(rich_msg(1, 3, 'Срочно', 'Тендер'))[1], 'strong: срочно')
        self.assertEqual(rule.decide(rich_msg(1, 4, 'прочее'))[1], 'no trigger')
        with_file = rich_msg(1, 5, 'прочее')
        with_file.file = File('scan.pdf')
        self.assertFalse(rule.decide(with_file)[0])          # it does have text

    def test_validation(self):
        for bad in [{'default': {'mode': 'some'}}, {'default': {'trigger': []}}, {'chats': {'abc': {}}},
                    {'default': {'include': ['re:(']}}, {'default': {'include': 'мвд'}}, {'extra': 1},
                    {'default': {'wake_reply_to': ['1']}}]:
            with self.assertRaises(ValueError, msg=bad):
                validate_rules(bad)
        self.assertEqual(validate_rules({'chats': {-5: {'mode': 'all'}}})['chats'], {'-5': {'mode': 'all'}})

    def test_parse_after(self):
        self.assertEqual(parse_after('-100:5,7:9'), {-100: 5, 7: 9})
        self.assertEqual(parse_after('{"-100": 5}'), {-100: 5})
        self.assertEqual(parse_after(''), {})


class WatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_wait_on_several_chats_skips_and_wakes(self):
        clock, world, ctx = make()
        world.add(1003, Msg(SUPPLY, 101, 'RE: Тендер ВМЗ'))
        world.add(1003, Msg(SUPPLY, 102, 'свой', out=True))
        world.add(1006, Msg(TAMARA, 51, 'Табель за неделю'))
        world.add(1009, Msg(SUPPLY, 103, 'Сколково МВД. Счёт'))
        out = await run_watch(ctx, spec({SUPPLY: 100, TAMARA: 50, PROJECT: 10}, SAMPLE), clock() + 600)
        self.assertEqual(out['status'], 'message')
        self.assertEqual(list(out['by_chat']), [TAMARA])
        self.assertEqual([s['id'] for s in out['skipped']], [101])
        self.assertEqual(out['skipped'][0]['reason'], 'stop: вмз')
        self.assertEqual(out['cursors'], {SUPPLY: 102, TAMARA: 51, PROJECT: 10})
        payload = result_payload(spec({SUPPLY: 100, TAMARA: 50, PROJECT: 10}), out)
        self.assertEqual(payload['last_message_ids'], {str(SUPPLY): 102, str(TAMARA): 51, str(PROJECT): 10})
        self.assertEqual([m['id'] for m in payload['messages']], [51])
        self.assertNotIn('last_message_id', payload)
        self.assertIn('set_wait_rules', payload['next'])
        # history is read only for chats whose newest id moved
        self.assertNotIn(PROJECT, [c for c, _ in world.history_calls])

    async def test_word_in_the_cut_part_of_a_long_rich_message_wakes(self):
        clock, world, ctx = make()
        requests = []

        async def call(self, request):
            requests.append(request)
            return type('Messages', (), {'messages': [rich_msg(42, 11, 'начало', 'Агенту МВД')]})()
        World.__call__ = call
        self.addCleanup(delattr, World, '__call__')
        world.add(1003, rich_msg(42, 11, 'начало', part=True))
        rules = validate_rules({'default': {'mode': 'filter', 'include': ['агенту мвд']}})
        out = await run_watch(ctx, spec({42: 10}, rules), clock() + 60)
        self.assertEqual((out['status'], len(requests)), ('message', 1))

    async def test_single_chat_keeps_old_shape_and_timeout(self):
        clock, world, ctx = make()
        out = await run_watch(ctx, spec({42: 10}), clock() + 10)
        payload = result_payload(spec({42: 10}), out)
        self.assertEqual((payload['status'], payload['chat_id'], payload['last_message_id']), ('timeout', 42, 10))
        world.add(clock() + 3, Msg(42, 11, 'привет'))
        out = await run_watch(ctx, spec({42: 10}), clock() + 600)
        self.assertEqual(result_payload(spec({42: 10}), out)['last_message_id'], 11)

    async def test_waits_share_one_poll_per_tick(self):
        clock, world, ctx = make()
        world.add(1030, Msg(1, 5, 'x'))
        world.add(1030, Msg(2, 5, 'y'))
        a = asyncio.ensure_future(run_watch(ctx, spec({1: 0, 2: 0}), clock() + 600))
        b = asyncio.ensure_future(run_watch(ctx, spec({2: 0, 3: 0}), clock() + 600))
        c = asyncio.ensure_future(run_watch(ctx, spec({1: 0}), clock() + 600))
        await asyncio.gather(a, b, c)
        self.assertLessEqual(world.fetches, 30 // POLL_SECONDS + 3)   # ~one request per tick, not per wait

    async def test_rate_limit_is_waited_out(self):
        clock, world, ctx = make()
        world.add(1000, Msg(42, 11, 'x'))
        calls = []

        async def limited(client, chats):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError('Telegram rate limit: retry after 5 seconds')
            return await world.fetch(client, chats)
        ctx.poller.fetch = limited
        out = await run_watch(ctx, spec({42: 10}), clock() + 60)
        self.assertEqual(out['status'], 'message')
        self.assertGreaterEqual(clock() - 1000.0, 5)


class StoreTests(unittest.TestCase):
    def test_limits_replace_and_unopened_urls(self):
        clock = Clock()
        store = WaitStore(BASE, clock)
        for _ in range(30):
            store.create(spec({1: 0}), 60)
        self.assertEqual(len(store.waits), 30)
        first, _, _ = store.create(spec({2: 0}), 60, replace_key='mvd')
        second, _, _ = store.create(spec({2: 0}), 60, replace_key='mvd')
        self.assertNotIn(first, store.waits)
        self.assertIn(second, store.waits)
        while len(store.waits) < MAX_ACTIVE:
            store.create(spec({1: 0}), 60)
        with self.assertRaises(ValueError):
            store.create(spec({1: 0}), 60)
        clock.now += CLAIM_SECONDS + 1                    # nobody opened these URLs
        self.assertEqual(store.listing(), [])

    def test_one_shot_secret_and_cancel_all(self):
        clock = Clock()
        store = WaitStore(BASE, clock)
        wait_id, url, _ = store.create(spec({42: 10}), 5)
        secret = url.rsplit('/', 1)[1]
        with self.assertRaises(WaitRejected):
            store.claim(wait_id, 'x' * 43)
        self.assertEqual(store.claim(wait_id, secret)['spec']['after'], {'42': 10})
        with self.assertRaises(WaitRejected) as again:
            store.claim(wait_id, secret)
        self.assertEqual(again.exception.status, 409)
        self.assertNotIn(secret, json.dumps(store.waits))
        store.create(spec({1: 0}), 5)
        self.assertEqual(len(store.cancel('all')), 2)
        with self.assertRaises(ValueError):
            store.create(spec({1: 0}), 0)
        with self.assertRaises(ValueError):
            WaitStore(None).create(spec({1: 0}), 5)


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, app, path, query=b'', disconnect=None):
        sent = []
        first = [True]

        async def receive():
            if first[0]:
                first[0] = False
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            if disconnect:
                await disconnect.wait()
            else:
                await asyncio.Event().wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            sent.append(message)
        await app({'type': 'http', 'method': 'GET', 'path': path, 'query_string': query}, receive, send)
        body = b''.join(m.get('body', b'') for m in sent[1:])
        return sent[0]['status'], (json.loads(body) if body.strip() else None), sent

    async def test_long_poll_with_keepalive_then_url_is_spent(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        _, url, _ = store.create(spec({42: 10}), 10)
        world.add(1040, Msg(42, 15, 'ответ'))
        app = create_wait_app(store, ctx)
        status, payload, sent = await self.call(app, url[len(BASE):])
        self.assertEqual((status, payload['status'], payload['last_message_id']), (200, 'message', 15))
        self.assertTrue(any(m.get('body') == b' ' for m in sent))
        self.assertEqual(store.waits, {})                                   # slot freed at once
        status, _, _ = await self.call(app, url[len(BASE):])
        self.assertEqual(status, 404)

    async def test_client_disconnect_frees_the_slot(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        _, url, _ = store.create(spec({42: 10}), 300)
        gone = asyncio.Event()
        task = asyncio.ensure_future(self.call(create_wait_app(store, ctx), url[len(BASE):], disconnect=gone))
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(len(store.running), 1)
        gone.set()
        await task
        self.assertEqual((store.waits, store.running), ({}, {}))
        self.assertEqual(sum(ctx.poller.active.values()), 0)

    async def test_cancel_answers_the_connected_client(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        wait_id, url, _ = store.create(spec({42: 10}), 300)
        task = asyncio.ensure_future(self.call(create_wait_app(store, ctx), url[len(BASE):]))
        for _ in range(5):
            await asyncio.sleep(0)
        store.cancel(wait_id)
        status, payload, _ = await task
        self.assertEqual(payload['status'], 'cancelled')

    async def test_subscription_is_reusable_keeps_cursors_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'subs.json'
            clock, world, ctx = make()
            store = WaitStore(BASE, clock, path)
            sub_id, url, _ = store.subscribe(spec({1: 10, 2: 20}), 24)
            app = create_wait_app(store, ctx)
            world.add(1003, Msg(2, 21, 'первое'))
            status, payload, _ = await self.call(app, url[len(BASE):], b'minutes=5')
            self.assertEqual((payload['status'], payload['last_message_ids']), ('message', {'1': 10, '2': 21}))
            restarted = WaitStore(BASE, clock, path)                   # service restart
            self.assertEqual(restarted.waits[sub_id]['spec']['after'], {'1': 10, '2': 21})
            app = create_wait_app(restarted, ctx)
            world.add(clock() + 3, Msg(1, 11, 'второе'))
            status, payload, _ = await self.call(app, url[len(BASE):], b'minutes=5')
            self.assertEqual([m['id'] for m in payload['messages']], [11])
            status, payload, _ = await self.call(app, url[len(BASE):], b'minutes=1')
            self.assertEqual(payload['status'], 'timeout')
            status, payload, _ = await self.call(app, url[len(BASE):], b'minutes=1&after=1:10')   # re-read
            self.assertEqual([m['id'] for m in payload['messages']], [11])
            history = restarted.listing()[0]['recent_connections']
            self.assertEqual([h['result'] for h in history],
                             ['answer sent: message', 'answer sent: message', 'answer sent: timeout', 'answer sent: message'])
            restarted.cancel(sub_id)
            self.assertEqual(json.loads(path.read_text()), {})
            status, _, _ = await self.call(app, url[len(BASE):])
            self.assertEqual(status, 404)

    async def test_subscription_records_when_it_was_last_heard(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'subs.json'
            clock, world, ctx = make()
            store = WaitStore(BASE, clock, path)
            with self.assertRaises(ValueError):
                store.subscribe(spec({1: 0}), 24, alert_after_minutes=2)
            sub_id, url, _ = store.subscribe(spec({1: 0}), 24, 'mvd-sub', alert_after_minutes=15)
            saved = json.loads(path.read_text())[sub_id]
            self.assertEqual((saved['alert_after_minutes'], saved['seen'], saved['connected']), (15, 1000.0, False))
            gone = asyncio.Event()
            task = asyncio.ensure_future(self.call(create_wait_app(store, ctx), url[len(BASE):], b'minutes=5',
                                                   disconnect=gone))
            for _ in range(5):
                await asyncio.sleep(0)
            saved = json.loads(path.read_text())[sub_id]
            self.assertTrue(saved['connected'])
            self.assertEqual(saved['connected_until'], saved['seen'] + 300)
            gone.set()
            await task
            saved = json.loads(path.read_text())[sub_id]
            self.assertFalse(saved['connected'])
            self.assertEqual(store.listing()[0]['alert_after_minutes'], 15)
            self.assertEqual(store.listing()[0]['recent_connections'][-1]['result'], 'client disconnected')
            WaitStore(BASE, clock, path)          # a restart clears a stale "connected"
            self.assertFalse(json.loads(path.read_text())[sub_id]['connected'])

    async def test_replaced_connection_does_not_mark_the_new_one_as_gone(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        sub_id, url, _ = store.subscribe(spec({1: 10}), 24, alert_after_minutes=15)
        app, sub = create_wait_app(store, ctx), store.waits[sub_id]
        first = asyncio.ensure_future(self.call(app, url[len(BASE):], b'minutes=300'))
        await asyncio.sleep(0.01)
        first_start = sub['seen']
        gone = asyncio.Event()
        second = asyncio.ensure_future(self.call(app, url[len(BASE):], b'minutes=300', disconnect=gone))
        self.assertEqual((await first)[1]['status'], 'replaced')
        self.assertTrue(sub['connected'])
        self.assertEqual(silence(sub, sub['seen'] + 3600), 0)
        self.assertTrue(store.listing()[0]['client_connected'])
        self.assertEqual((sub['history'][0]['start'], sub['history'][0]['result']),
                         (first_start, 'answer sent: replaced'))
        gone.set()
        await second
        self.assertFalse(sub['connected'])
        self.assertEqual([h['result'] for h in sub['history']], ['answer sent: replaced', 'client disconnected'])

    async def test_replaced_while_headers_are_being_sent(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        sub_id, url, _ = store.subscribe(spec({1: 10}), 24)
        app, sub = create_wait_app(store, ctx), store.waits[sub_id]
        hold, sent = asyncio.Event(), []

        async def slow_send(message):
            sent.append(message)
            await hold.wait()
        first = asyncio.ensure_future(app({'type': 'http', 'method': 'GET', 'path': url[len(BASE):],
                                           'query_string': b'minutes=300'}, asyncio.Event().wait, slow_send))
        await asyncio.sleep(0.01)
        gone = asyncio.Event()
        second = asyncio.ensure_future(self.call(app, url[len(BASE):], b'minutes=300', disconnect=gone))
        await asyncio.sleep(0.01)
        running = store.running[sub_id]
        hold.set()
        await asyncio.wait_for(first, 2)
        self.assertEqual(json.loads(sent[-1]['body'])['status'], 'replaced')
        self.assertIs(store.running[sub_id], running)
        self.assertTrue(sub['connected'])
        gone.set()
        await second
        self.assertFalse(sub['connected'])

    async def test_client_gone_before_the_headers_is_not_connected(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        sub_id, url, _ = store.subscribe(spec({1: 10}), 24)

        async def broken_send(message):
            raise OSError('gone')
        with self.assertRaises(OSError):
            await create_wait_app(store, ctx)({'type': 'http', 'method': 'GET', 'path': url[len(BASE):]},
                                              asyncio.Event().wait, broken_send)
        self.assertFalse(store.waits[sub_id]['connected'])

    async def test_restart_counts_silence_from_the_restart_only_for_connected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, clock = Path(tmp) / 'subs.json', Clock()
            store = WaitStore(BASE, clock, path)
            on, url, _ = store.subscribe(spec({1: 0}), 24, 'on', alert_after_minutes=15)
            off, _, _ = store.subscribe(spec({1: 0}), 24, 'off', alert_after_minutes=15)
            store.claim(on, url.rsplit('/', 1)[1])
            store.connected_until(on, clock() + 3600)
            clock.now += 1800
            WaitStore(BASE, clock, path)

            def quiet(after):
                saved = json.loads(path.read_text())
                return [silence(saved[key], clock() + after) for key in (on, off)]
            self.assertEqual(quiet(0), [0, 1800])
            self.assertEqual(quiet(900), [900, 2700])

    async def test_subscription_in_use_is_renewed_and_an_unused_one_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, day = Path(tmp) / 'subs.json', 86400
            clock, world, ctx = make()
            store = WaitStore(BASE, clock, path)
            sub_id, url, _ = store.subscribe(spec({1: 0}), 168)
            del store.waits[sub_id]['ttl']                     # saved by an older version
            for _ in range(3):
                clock.now += 6 * day
                app = create_wait_app(store, ctx)
                status, payload, _ = await self.call(app, url[len(BASE):], b'minutes=1')
                self.assertEqual((status, payload['status']), (200, 'timeout'))
                self.assertEqual(store.waits[sub_id]['deadline'], clock() + 7 * day)     # from its end
            store.claim(sub_id, url.rsplit('/', 1)[1])
            clock.now += 3600
            store = WaitStore(BASE, clock, path)               # it was listening until the restart
            self.assertEqual(store.waits[sub_id]['deadline'], clock() + 7 * day)
            clock.now += 3600
            store = WaitStore(BASE, clock, path)               # nobody was
            self.assertEqual(store.waits[sub_id]['deadline'], clock() + 7 * day - 3600)
            app = create_wait_app(store, ctx)
            clock.now += 7 * day - 3600 + 1
            status, payload, _ = await self.call(app, url[len(BASE):])
            self.assertEqual((status, payload['code']), (410, 410))
            clock.now += 60
            status, payload, _ = await self.call(app, url[len(BASE):])
            self.assertEqual((status, payload['code']), (404, 404))
            self.assertEqual(json.loads(path.read_text()), {})

    async def test_short_subscription_survives_a_connection_as_long_as_its_life(self):
        clock, world, ctx = make()
        store = WaitStore(BASE, clock)
        _, url, _ = store.subscribe(spec({1: 0}), 1)
        app = create_wait_app(store, ctx)
        for _ in range(3):
            status, _, _ = await self.call(app, url[len(BASE):], b'minutes=360')
            self.assertEqual(status, 200)

    def test_cancelled_and_replaced_subscriptions_leave_a_mark_for_a_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, clock = Path(tmp) / 'subs.json', Clock()
            store = WaitStore(BASE, clock, path)
            first, _, _ = store.subscribe(spec({1: 0}), 24, 'mvd', 15)
            second, _, _ = store.subscribe(spec({1: 0}), 24, 'mvd', 15)
            WaitStore(BASE, clock, path).cancel(second)
            saved = json.loads(path.read_text())
            self.assertEqual({k: (v['kind'], v['reason']) for k, v in saved.items()},
                             {first: ('ended', 'replaced'), second: ('ended', 'cancelled')})
            clock.now += 86401
            store = WaitStore(BASE, clock, path)
            self.assertEqual((store.listing(), store.ended), ([], {}))

    async def test_saved_rules_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock, world, ctx = make(rules_dir=tmp)
            ctx.save_rules('mvd', SAMPLE)
            store = WaitStore(BASE, clock)
            _, url, _ = store.create(spec({SUPPLY: 100}, rules_id='mvd'), 10)
            world.add(1003, Msg(SUPPLY, 101, 'RE: Тендер ВМЗ'))
            world.add(1006, Msg(SUPPLY, 102, 'ок', reply_to=29041))
            status, payload, _ = await self.call(create_wait_app(store, ctx), url[len(BASE):])
            self.assertEqual([m['id'] for m in payload['messages']], [102])
            self.assertEqual([s['id'] for s in payload['skipped']], [101])
            with self.assertRaises(ValueError):
                ctx.rules_path('../etc')

    async def test_bad_path(self):
        clock, world, ctx = make()
        status, payload, _ = await self.call(create_wait_app(WaitStore(BASE), ctx), '/wait/nope')
        self.assertEqual(status, 404)


if __name__ == '__main__':
    unittest.main()
