import unittest

import exchange_rules as er

R = er.load_rules()


def tags(text):
    import re
    return [{'type': 'MessageEntityHashtag', 'offset': er.utf16_len(text[:m.start()]), 'length': er.utf16_len(m.group())}
            for m in re.finditer(r'#\w+', text)]


def hit(text, entities=None, vastrik=87.55):
    return er.evaluate(text, tags(text) if entities is None else entities, R, vastrik)


class RulesTest(unittest.TestCase):
    def test_struck_euro_is_skipped(self):
        text = '#предлагаю 1200 евро на Wise/IBAN\n#ищу рубли Тинькофф/СБП Курс гугл+1'
        self.assertEqual(hit(text)['rule'], 'Евро IBAN')
        strike = [{'type': 'MessageEntityStrike', 'offset': 0, 'length': er.utf16_len(text)}]
        self.assertIsNone(hit(text, tags(text) + strike))

    def test_both_hashtags_struck(self):
        text = '#предлагаю 250 евро на Revolut, можно частями, долго пишу описание\n#ищу рубли на СБП по курсу гугла'
        ent = tags(text)
        strike = [{'type': 'MessageEntityStrike', 'offset': e['offset'], 'length': e['length']} for e in ent]
        self.assertIsNone(hit(text, ent + strike))

    def test_crypto_rate_not_given(self):
        self.assertEqual(hit('#предлагаю 1390 USDT eth\n#ищу рубли СБП, сбербанк')['label'], 'курс не указан')

    def test_vastrik_rate_skipped(self):
        self.assertIsNone(hit('#ищу рубли по сбп\n#предлагаю 1000 usdt bybit\nВастрик курс'))

    def test_kind_of_rate(self):
        self.assertEqual(hit('#предлагаю 1000 usdt\n#ищу рубли сбп')['kind'], 'none')
        self.assertEqual(hit('#предлагаю 1000 usdt\n#ищу рубли сбп\nкурс гугл')['kind'], 'google')
        self.assertEqual(hit('#предлагаю 1000 usdt\n#ищу рубли сбп по 85')['kind'], 'rate')
        self.assertEqual(hit('#предлагаю 1000 usdt\n#ищу рубли сбп по 85', vastrik=None)['kind'], '')
        self.assertEqual(hit('#предлагаю 300 евро iban\n#ищу рубли')['kind'], '')

    def test_any_crypto(self):
        for coin in ('0.5 ETH', 'эфир', 'битки', '0.01 BTC', 'XMR', 'stablecoins', 'usdc', 'TRX'):
            self.assertEqual(hit(f'#предлагаю {coin}\n#ищу рубли сбп')['rule'], 'Крипта', coin)
            self.assertIsNone(hit(f'#ищу {coin}\n#предлагаю рубли сбп'), coin)

    def test_georgia_skipped(self):
        self.assertIsNone(hit('#ищу рубли\n#предлагаю USD, EUR на Bank of Georgia'))

    def test_google_crypto(self):
        self.assertEqual(hit('#предлагаю 500 USDT trc20\n#ищу рубли тбанк\nкурс гугл +1')['label'], '🔥 ГУГЛ')
        self.assertEqual(hit('#предлагаю 500 USDT\n#ищу рубли\nкурс гугл/вастрик')['label'], 'гугл или вастрик')

    def test_crypto_explicit_rate(self):
        self.assertIn('-2.55', hit('#предлагаю 500 USDT\n#ищу рубли сбп по 85')['label'])
        self.assertIsNone(hit('#предлагаю 500 USDT\n#ищу рубли сбп по 90'))

    def test_wrong_direction(self):
        self.assertIsNone(hit('#ищу 5000 USDT\n#предлагаю RUB(Тбанк)\nГугл курс'))
        self.assertIsNone(hit('#предлагаю 60к руб сбп\n#ищу евро ибан / револют'))

    def test_euro_without_platform_and_usd_wise(self):
        self.assertEqual(hit('#Предлагаю 300 евро\n#Ищу рубли')['label'], 'площадка не указана')
        self.assertIn('USD', hit('#предлагаю 500$ на wise\n#ищу рубли')['label'])

    def test_dinars_and_cash(self):
        self.assertEqual(hit('#предлагаю 20000 RSD prenesi\n#ищу рубли сбп')['rule'], 'Динары/кэш')
        self.assertEqual(hit('#предлагаю наличные евро в Нови Саде\n#ищу рубли')['label'], 'наличные евро')
        self.assertIsNone(hit('#предлагаю наличные евро в Будве\n#ищу рубли'))

    def test_closed_word_and_rate_expression(self):
        self.assertIsNone(hit('#предлагаю 600 евро по iban\n#ищу рубли на Тинькофф\nПоменялась.'))
        self.assertIsNone(hit('#предлагаю рубли по сбп (также евро в ЕС)\n#ищу евро в Грузии по 101 руб за евро'))

    def test_belarus_rubles_skipped(self):
        self.assertIsNone(hit('#предлагаю 100 usdt erc\n#ищу беларусские рубли'))


if __name__ == '__main__':
    unittest.main()
