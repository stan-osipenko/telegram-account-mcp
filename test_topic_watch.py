import unittest
from datetime import datetime, timezone

import topic_watch as tw


class FormatTest(unittest.TestCase):
    def test_format_has_link_rule_and_rate_for_crypto(self):
        hit = {'rule': 'Крипта Гугл', 'label': '🔥 ГУГЛ', 'offer': '500 USDT', 'want': 'рубли сбп'}
        m = {'id': 77, 'name': 'Иван', 'username': 'ivan', 'date': datetime(2026, 12, 14, 9, 5, tzinfo=timezone.utc)}
        chat = {'name': 'Вастрик.Бартер', 'topics': {'23135': 'Обмен крипты'}}
        text = tw.format_hit(hit, m, -1001704983416, chat, 23135, {'vastrik': 87.55, 'google': 83.25})
        self.assertIn('https://t.me/c/1704983416/23135/77', text)
        self.assertIn('14.12 12:05 МСК', text)
        self.assertIn('Вастрик 87.55', text)
        self.assertIn('Иван (@ivan)', text)

    def test_no_rate_line_for_euro(self):
        hit = {'rule': 'Евро IBAN', 'label': '', 'offer': '300 евро iban', 'want': 'рубли'}
        m = {'id': 1, 'name': 'A', 'username': None, 'date': None}
        chat = {'name': 'C', 'topics': {'1': 'T'}}
        self.assertNotIn('Вастрик', tw.format_hit(hit, m, -1001, chat, 1, {'vastrik': 1, 'google': 1}))


if __name__ == '__main__':
    unittest.main()
