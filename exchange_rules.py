"""Exchange-announcement rules for topic_watch: pure functions, no Telegram, no I/O.

An announcement is text with #ищу / #предлагаю hashtags (typos and case tolerated). The block
after each tag up to the next tag is what the author wants / offers. Struck-through announcements
are closed deals. Keywords live in exchange_rules.json (overridable per instance in private/), so
the rules can be tuned without touching code.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent
RATE_EXPR = re.compile(r'\d+(?:[.,]\d+)?\s*(?:руб\w*|₽|р)\.?\s*(?:за|/)\s*\S+', re.I)
TAG = re.compile(r'#\s*(ищу|ищем|ищу_|пр\w{0,3}ла\w*|пред\w*)', re.I)


def load_rules(private: Path | None = None) -> dict:
    path = private / 'exchange-rules.json' if private else None
    if not (path and path.exists()):
        path = BASE / 'exchange_rules.json'
    raw = json.loads(path.read_text())
    out = {}
    for key, value in raw.items():
        if isinstance(value, dict) and 'any' in value:
            flags = 0 if value.get('case') else re.I
            out[key] = re.compile('|'.join(value['any']), flags)
        else:
            out[key] = value
    return out


def utf16_len(text: str) -> int:
    return len(text.encode('utf-16-le')) // 2


def struck(text: str, entities: list[dict]) -> bool:
    """Closed deal: strike covers >=60% of the text (UTF-16) or both hashtags are struck."""
    total = utf16_len(text)
    if not total:
        return False
    spans = sorted((e['offset'], e['offset'] + e['length']) for e in entities if 'Strike' in e['type'])
    covered, end = 0, 0
    for a, b in spans:
        a = max(a, end)
        if b > a:
            covered, end = covered + b - a, b
    if covered / total >= 0.6:
        return True
    tags = [e for e in entities if 'Hashtag' in e['type']]
    if len(tags) >= 2:
        def inside(e):
            return any(a <= e['offset'] and e['offset'] + e['length'] <= b for a, b in spans)
        return all(inside(e) for e in tags)
    return False


def blocks(text: str) -> tuple[str, str]:
    """Return (want, offer) text."""
    want, offer = [], []
    marks = list(TAG.finditer(text))
    for i, m in enumerate(marks):
        chunk = text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        (want if m.group(1).lower().startswith('ищ') else offer).append(chunk)
    return ' '.join(want), ' '.join(offer)


def rate_numbers(text: str) -> list[float]:
    out = []
    for m in re.finditer(r'(?:курс\w*|по|@|за)\s*(\d{2,3}(?:[.,]\d{1,2})?)(?!\s*(?:к\b|k\b|тыс|usdt|\$|€|eur|евр|%))', text, re.I):
        value = float(m.group(1).replace(',', '.'))
        if 60 <= value <= 150:
            out.append(value)
    return out


def evaluate(text: str, entities: list[dict], rules: dict, vastrik: float | None = None) -> dict | None:
    """Match an announcement. Returns {'rule', 'label', 'want', 'offer', 'kind'} or None."""
    if not text or not TAG.search(text) or struck(text, entities):
        return None
    if rules['closed'].search(text):
        return None
    want, offer = blocks(text)
    want_rub = RATE_EXPR.sub(' ', want)
    if not offer or not rules['rub'].search(want_rub) or rules['rub_exclude'].search(want_rub):
        return None
    R = rules
    # 1. Euro to a European account
    if R['eur'].search(offer):
        eu = R['eu_account'].search(offer) or R['eu_country'].search(offer)
        if eu:
            return _hit('Евро IBAN', '', want, offer)
        if not R['not_sepa'].search(offer) and not R['cash'].search(offer):
            return _hit('Евро IBAN', 'площадка не указана', want, offer)
    elif R['usd'].search(offer) and R['wise'].search(offer):
        return _hit('Евро IBAN', 'USD, не EUR — уточнить', want, offer)
    # 2. Dinars anywhere in Serbia, cash euro only in Novi Sad / Belgrade
    if R['rsd'].search(offer):
        return _hit('Динары/кэш', '', want, offer)
    if R['cash'].search(offer) and R['eur'].search(offer) and (R['city'].search(text) or R['city_case'].search(text)):
        return _hit('Динары/кэш', 'наличные евро', want, offer)
    # 3. Any crypto for rubles, unless the author wants the Vastrik (market) rate or a worse one.
    # 'kind' says how the rate is given: google, rate (a number) or none.
    if R['crypto'].search(offer):
        google, vas = R['google'].search(text), R['vastrik'].search(text)
        if vas and not google:
            return None
        if google:
            return _hit('Крипта', 'гугл или вастрик' if vas else '🔥 ГУГЛ', want, offer, 'google')
        numbers = rate_numbers(text)
        if numbers:
            rate = min(numbers)
            if vastrik and rate >= vastrik:
                return None
            diff = f' ({rate - vastrik:+.2f} ₽ к Вастрику)' if vastrik else ''
            return _hit('Крипта', f'курс {rate:g} ₽{diff}', want, offer, 'rate' if vastrik else '')
        return _hit('Крипта', 'курс не указан', want, offer, 'none')
    return None


def _hit(rule, label, want, offer, kind=''):
    return {'rule': rule, 'label': label, 'want': ' '.join(want.split()), 'offer': ' '.join(offer.split()), 'kind': kind}
