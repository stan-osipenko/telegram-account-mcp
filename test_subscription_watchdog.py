"""deploy/subscription_watchdog.py: alert once when nobody listens to a subscription, note when back."""
import importlib.util
from pathlib import Path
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


if __name__ == '__main__':
    unittest.main()
