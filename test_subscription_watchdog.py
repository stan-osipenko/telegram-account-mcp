"""deploy/subscription_watchdog.py: alert once when nobody listens to a subscription, note when back."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

spec = importlib.util.spec_from_file_location('subscription_watchdog',
                                              Path(__file__).with_name('deploy') / 'subscription_watchdog.py')
watchdog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watchdog)

NOW = 1_000_000.0
INST = [{'name': 'Boris_VPS_tg', 'subscriptions': 'subs', 'notify': [1, 2]}]


def sub(**extra):
    return {'kind': 'subscription', 'created': NOW - 7200, 'deadline': NOW + 86400, 'replace_key': 'mvd-sub',
            'alert_after_minutes': 15, 'seen': NOW - 60, 'connected': False, 'connected_until': 0, **extra}


class WatchdogTests(unittest.TestCase):
    def run_check(self, subs, state, now=NOW):
        return watchdog.check(INST, state, now, lambda path: subs)

    def test_alert_once_then_recovery_note(self):
        state = {}
        self.assertEqual(self.run_check({'a': sub(seen=NOW - 600)}, state), [])          # 10 min: fine
        out = self.run_check({'a': sub(seen=NOW - 1000)}, state)                           # 16 min
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], [1, 2])
        self.assertIn('«mvd-sub» (Boris_VPS_tg)', out[0][1])
        self.assertIn('16 мин', out[0][1])
        self.assertEqual(self.run_check({'a': sub(seen=NOW - 2000)}, state), [])          # no repeat
        back = sub(connected=True, connected_until=NOW + 3000, seen=NOW)
        out = self.run_check({'a': back}, state, NOW + 60)
        self.assertIn('снова слушается', out[0][1])
        self.assertEqual(state, {})

    def test_connected_but_crashed_counts_from_planned_end(self):
        stale = sub(connected=True, connected_until=NOW - 1000, seen=NOW - 4000)
        self.assertEqual(watchdog.silence(stale, NOW), 1000)
        live = sub(connected=True, connected_until=NOW + 10, seen=NOW - 4000)
        self.assertEqual(watchdog.silence(live, NOW), 0)

    def test_without_alert_or_expired_is_ignored(self):
        state = {'Boris_VPS_tg:old': NOW - 99, 'Gone_VPS:x': NOW}
        out = self.run_check({'a': sub(alert_after_minutes=0, seen=0),
                              'b': sub(deadline=NOW - 1, seen=0)}, state)
        self.assertEqual((out, state), ([], {'Boris_VPS_tg:old': NOW - 99}))

    def test_expired_or_lost_is_reported_once_but_not_a_cancelled_or_replaced_one(self):
        def after(subs, now=NOW, **facts):
            state, known = {}, {}
            watchdog.check(INST, state, NOW, lambda path: {'a': sub(ttl=604800, **facts)}, known)
            self.assertEqual(list(known), ['Boris_VPS_tg:a'])
            first = watchdog.check(INST, state, now, lambda path: subs, known)
            self.assertEqual(watchdog.check(INST, state, now + 120, lambda path: subs, known), [])
            return [text for _, text in first]
        old = sub(deadline=NOW + 100, ttl=604800)
        for subs in ({}, {'a': old}):                                       # removed, or not removed yet
            text, = after(subs, NOW + 200, deadline=NOW + 100)
            self.assertIn('«mvd-sub» (Boris_VPS_tg) истекла', text)
        text, = after({})
        self.assertIn('пропала', text)
        self.assertEqual(after({'a': {'kind': 'ended', 'reason': 'cancelled', 'at': NOW}}), [])
        self.assertEqual(after({'b': sub(seen=NOW + 100, deadline=NOW + 604800)}, NOW + 200, deadline=NOW + 100), [])

    def test_unreadable_file_is_not_a_lost_subscription(self):
        known = {}
        watchdog.check(INST, {}, NOW, lambda path: {'a': sub()}, known)

        def broken(path):
            raise ValueError
        self.assertEqual(watchdog.check(INST, {}, NOW, broken, known), [])
        self.assertEqual(len(known), 1)

    def test_warning_a_day_before_an_unused_subscription_expires(self):
        state, known = {'Boris_VPS_tg:a': NOW - 9999}, {}
        def run(**facts):
            subs = {'a': sub(ttl=604800, **facts)}
            return [text for _, text in watchdog.check(INST, state, NOW, lambda path: subs, known)]
        self.assertEqual(run(deadline=NOW + 90000), [])
        text, = run(deadline=NOW + 80000)
        self.assertIn('истечёт', text)
        self.assertEqual(run(deadline=NOW + 80000), [])
        live = {'connected': True, 'connected_until': NOW + 3000}
        self.assertIn('снова слушается', run(deadline=NOW + 80000, **live)[0])      # and no warning
        self.assertEqual(run(deadline=NOW + 80000, **live), [])

    def test_chat_target_waits_for_the_connector_and_people_get_it_once(self):
        chat, people, posted = {'chat_id': -5, 'topic_id': 12}, [], []
        down = lambda target, text, created: False
        left = watchdog.deliver([([1, chat], 'alert')], [], NOW, lambda who, text: people.append(who), down)
        self.assertEqual((people, [p['text'] for p in left]), ([1], ['alert']))
        left = watchdog.deliver([], left, NOW + 120, None, lambda *args: posted.append(args) or True)
        self.assertEqual((left, posted), ([], [(chat, 'alert', NOW)]))
        old = [{'target': chat, 'text': 'x', 'created': NOW - watchdog.RETRY_SECONDS - 1}]
        self.assertEqual(watchdog.deliver([], old, NOW, None, down), [])

    def test_chat_post_is_silent_in_the_topic_with_a_stable_request_id(self):
        calls = []
        def run(command, **options):
            calls.append((command, json.loads(options['input'])))
            return SimpleNamespace(returncode=0, stdout='')
        target = {'chat_id': -5, 'expected_chat': 'Agents', 'topic_id': 12, 'service': '/srv/x', 'signature': 'VPS'}
        for _ in range(2):
            self.assertTrue(watchdog.send_to_chat(target, 'alert', NOW, run))
        self.assertEqual(calls[0], calls[1])
        command, sent = calls[0]
        self.assertEqual(command, ['/srv/x/.venv/bin/python', 'rpc.py', 'send_message'])
        self.assertEqual((sent['topic_id'], sent['silent'], sent['text']), (12, True, 'alert\n\nVPS'))


if __name__ == '__main__':
    unittest.main()
