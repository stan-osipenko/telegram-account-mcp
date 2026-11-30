"""Single-asterisk/underscore emphasis is doubled for Telethon markdown. No network."""
import unittest

from md_compat import normalize_markdown as n


class NormalizeMarkdownTests(unittest.TestCase):
    def test_single_emphasis_is_doubled(self):
        self.assertEqual(n('Итого *важно* и _срочно_'), 'Итого **важно** и __срочно__')
        self.assertEqual(n('*Сумма:* 100'), '**Сумма:** 100')

    def test_leaves_valid_and_literal_text_alone(self):
        for text in ('**уже** __так__', 'snake_case_name', '2*3*4', 'a * b * c', 'file_v2_final.pdf',
                     '`*code*` и ```\n_x_\n```', '[сайт](https://ex.com/a_b_c)', 'https://ex.com/_x_',
                     '* пункт списка', ''):
            self.assertEqual(n(text), text)

    def test_mixed(self):
        self.assertEqual(n('*Да* — см. `a_b_` и https://x.io/_q_'), '**Да** — см. `a_b_` и https://x.io/_q_')


if __name__ == '__main__':
    unittest.main()
