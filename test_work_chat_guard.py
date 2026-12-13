import unittest

import work_chat_guard as g

CFG = {
    'work_chats': [111, 222],
    'required_signature': 'Альтер нейроассистент',
    'dedup_seconds': 600,
    'file_caption_exempt_chars': 80,
}
OFF = {'work_chats': None, 'required_signature': None, 'dedup_seconds': 0}
SIGNED = 'Добрый день, коллеги. Альтер нейроассистент'


class SignatureCheck(unittest.TestCase):
    def setUp(self):
        g.reset()

    def test_inert_without_config(self):
        self.assertIsNone(g.check(OFF, 111, 'что угодно без подписи', 'req-00000001'))

    def test_inert_for_non_work_chat(self):
        self.assertIsNone(g.check(CFG, 999, 'без подписи', 'req-00000002'))

    def test_work_chat_requires_marker(self):
        with self.assertRaises(ValueError):
            g.check(CFG, 111, 'сообщение без подписи', 'req-00000003')

    def test_marker_present_passes(self):
        self.assertIsNone(g.check(CFG, 111, SIGNED, 'req-00000004'))

    def test_marker_case_insensitive(self):
        self.assertIsNone(g.check(CFG, 111, 'привет. альтер НЕЙРОАССИСТЕНТ', 'req-00000005'))

    def test_reply_exempt_from_marker(self):
        self.assertIsNone(g.check(CFG, 111, 'короткий ответ без подписи', 'req-00000006',
                                  has_reply=True))

    def test_file_short_caption_exempt(self):
        self.assertIsNone(g.check(CFG, 111, '', 'req-00000007', is_file=True, caption='акт.pdf'))

    def test_file_empty_caption_exempt(self):
        self.assertIsNone(g.check(CFG, 111, '', 'req-00000008', is_file=True, caption=''))

    def test_file_long_caption_requires_marker(self):
        long_caption = 'Это длинная сопроводительная подпись к файлу ' * 3  # > 80 chars
        with self.assertRaises(ValueError):
            g.check(CFG, 111, '', 'req-00000009', is_file=True, caption=long_caption)


class DedupCheck(unittest.TestCase):
    def setUp(self):
        g.reset()

    def test_duplicate_different_request_rejected(self):
        g.record(CFG, 111, SIGNED, 'req-aaaaaaaa', now=1000.0)
        with self.assertRaises(ValueError):
            g.check(CFG, 111, SIGNED, 'req-bbbbbbbb', now=1100.0)

    def test_same_request_id_is_not_a_duplicate(self):
        g.record(CFG, 111, SIGNED, 'req-aaaaaaaa', now=1000.0)
        self.assertIsNone(g.check(CFG, 111, SIGNED, 'req-aaaaaaaa', now=1100.0))

    def test_duplicate_expires_after_window(self):
        g.record(CFG, 111, SIGNED, 'req-aaaaaaaa', now=1000.0)
        self.assertIsNone(g.check(CFG, 111, SIGNED, 'req-cccccccc', now=1000.0 + 601))

    def test_whitespace_insensitive_duplicate(self):
        g.record(CFG, 111, SIGNED, 'req-aaaaaaaa', now=1000.0)
        with self.assertRaises(ValueError):
            g.check(CFG, 111, '  Добрый   день,\nколлеги.   Альтер нейроассистент ',
                    'req-bbbbbbbb', now=1050.0)

    def test_different_text_not_duplicate(self):
        g.record(CFG, 111, SIGNED, 'req-aaaaaaaa', now=1000.0)
        self.assertIsNone(g.check(CFG, 111, 'Другое сообщение. Альтер нейроассистент',
                                  'req-bbbbbbbb', now=1050.0))

    def test_dedup_off_when_window_zero(self):
        cfg = {**CFG, 'dedup_seconds': 0}
        g.record(cfg, 111, SIGNED, 'req-aaaaaaaa', now=1000.0)
        self.assertIsNone(g.check(cfg, 111, SIGNED, 'req-bbbbbbbb', now=1050.0))


if __name__ == '__main__':
    unittest.main()
