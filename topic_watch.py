"""Real-time watcher of exchange topics: matching announcements -> push from a bot to the owner.

Runs inside the connector process on the same Telethon session (no second login). Enabled only
when private/topic-watch.json exists, so other instances are untouched. Telegram updates arrive
as NewMessage / MessageEdited events within seconds; a light history poll every POLL seconds is
the safety net. Notifications go through the Bot API (messages from the own account give no push).
Nothing is ever sent to the watched chats. With "auto_dm" the author of a new crypto announcement
gets one private message from the owner's account (off by default).

private/topic-watch.json:
{
  "owner_id": 123,                                  # who gets the pushes
  "bot_env": "/path/to/bot.env",                    # file with BOT_TOKEN=... (or "bot_token")
  "control_file": "/path/to/topic-watch-control.jsonl",  # {"cmd": "status|pause|resume|test|backfill", "arg": "24h"} lines
  "heartbeat_url": "http://127.0.0.1:18797/hb/name/secret",   # optional dead-man's switch
  "rate_url": "https://kurs.vas3k.club",            # optional: reference USDT rate page
  "auto_dm": {"google": "Hi! {link}", "rate": "...", "none": "...",   # optional: text by the kind of rate
              "per_day": 3, "per_person_days": 7, "max_age_min": 15, "quiet": [23, 7]},
  "chats": {"-100123": {"name": "Chat", "topics": {"10": "Topic"}}}
}
Logs carry ids and rule names only, never message text.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from telethon import events

import exchange_rules as er
from rich import message_text
from topics import message_topic_id
from unread_mark import flag_unread

log = logging.getLogger('topic_watch')
MSK = timezone(timedelta(hours=3))
CONFIG_NAME = 'topic-watch.json'
POLL, TICK, RATE_EVERY, HEARTBEAT_EVERY = 30, 3, 3600, 300
BACKFILL_CAP = 25
DM_DEFAULTS = {'per_day': 3, 'per_person_days': 7, 'max_age_min': 15, 'quiet': [23, 7]}


def enabled(private: Path) -> bool:
    return (private / CONFIG_NAME).exists()


def normalize(msg) -> dict:
    sender = getattr(msg, 'sender', None)
    name = ' '.join(filter(None, [getattr(sender, 'first_name', None), getattr(sender, 'last_name', None)])) \
        or getattr(sender, 'title', None) or str(msg.sender_id)
    return {'id': msg.id, 'sender_id': msg.sender_id, 'name': name, 'username': getattr(sender, 'username', None),
            'text': message_text(msg), 'date': msg.date,
            'entities': [{'type': type(e).__name__, 'offset': e.offset, 'length': e.length} for e in (msg.entities or [])]}


def message_link(chat_id: int, topic_id: int, msg_id: int) -> str:
    return f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{topic_id}/{msg_id}"


def quiet_now(quiet: list[int], hour: int) -> bool:
    start, end = quiet
    return start <= hour or hour < end if start > end else start <= hour < end


def format_hit(hit: dict, m: dict, chat_id: int, chat: dict, topic_id: int, rate: dict | None) -> str:
    who = m['name'] + (f" (@{m['username']})" if m['username'] else '')
    when = ''
    if m.get('date'):
        local = m['date'].astimezone(MSK)
        same_day = local.date() == datetime.now(MSK).date()
        when = local.strftime('%H:%M' if same_day else '%d.%m %H:%M')
    link = message_link(chat_id, topic_id, m['id'])
    lines = [f"🔔 {hit['rule']}" + (f"  {hit['label']}" if hit['label'] else ''),
             f"{who} · {chat['name']}/{chat['topics'].get(str(topic_id), topic_id)} · {when} МСК",
             f"#предлагаю {hit['offer'][:300]}", f"#ищу {hit['want'][:200]}"]
    if hit['rule'] == 'Крипта' and rate:
        lines.append(f"Вастрик {rate['vastrik']:g} ₽, Гугл {rate['google']:g} ₽")
    lines.append(f"➡️ {link}")
    return '\n'.join(lines)


class Watcher:
    def __init__(self, client, private: Path, telegram):
        self.client, self.private, self.telegram = client, private, telegram
        self.cfg = json.loads((private / CONFIG_NAME).read_text())
        self.chats = {int(k): v for k, v in self.cfg['chats'].items()}
        self.rules = er.load_rules(private)
        self.db = sqlite3.connect(private / 'topic-watch.sqlite3')
        self.db.executescript('create table if not exists seen(chat integer, msg integer, sent real, rule text, '
                              'note text, primary key(chat, msg));'
                              'create table if not exists meta(k text primary key, v text);'
                              'create table if not exists dm(user integer, chat integer, msg integer, sent real, '
                              'primary key(chat, msg));')
        self.dm_queue = []
        self.rate, self.started = None, time.time()
        self.token = self._token()

    # ---- state
    def meta(self, key, default=None):
        row = self.db.execute('select v from meta where k=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.db.execute('insert or replace into meta values(?,?)', (key, json.dumps(value)))
        self.db.commit()

    def _token(self):
        if self.cfg.get('bot_token'):
            return self.cfg['bot_token']
        for line in Path(self.cfg['bot_env']).read_text().splitlines():
            if line.startswith('BOT_TOKEN='):
                return line.split('=', 1)[1].strip()
        raise RuntimeError('BOT_TOKEN not found')

    # ---- outgoing
    async def push(self, text: str):
        async with httpx.AsyncClient(timeout=20) as http:
            for attempt in range(3):
                try:
                    r = await http.post(f'https://api.telegram.org/bot{self.token}/sendMessage',
                                        json={'chat_id': self.cfg['owner_id'], 'text': text[:4000],
                                              'disable_web_page_preview': True})
                    if r.status_code == 200:
                        return True
                    log.warning('bot send failed: %s', r.status_code)
                except httpx.HTTPError as error:
                    log.warning('bot send error: %s', type(error).__name__)
                await asyncio.sleep(2 * (attempt + 1))
        return False

    # ---- matching
    async def consider(self, chat_id: int, msg, force=False, dm=True) -> bool:
        chat = self.chats.get(chat_id)
        topic = message_topic_id(msg, forum=True)
        if not chat or str(topic) not in chat['topics'] or msg.sender_id == self.cfg['owner_id']:
            return False
        m = normalize(msg)
        hit = er.evaluate(m['text'], m['entities'], self.rules, self.rate and self.rate['vastrik'])
        if not hit:
            return False
        if self.db.execute('select 1 from seen where chat=? and msg=?', (chat_id, m['id'])).fetchone() and not force:
            return False
        text = format_hit(hit, m, chat_id, chat, topic, self.rate)
        paused = self.meta('paused', False)
        self.db.execute('insert or replace into seen values(?,?,?,?,?)',
                        (chat_id, m['id'], time.time(), hit['rule'], text))
        self.db.commit()
        log.info('match chat=%s msg=%s rule=%s paused=%s', chat_id, m['id'], hit['rule'], paused)
        if not paused:
            await self.push(text)
            if dm and self.cfg.get('auto_dm', {}).get(hit['kind']):
                self.dm_queue.append((chat_id, topic, m['id'], m['name']))
        return True

    # ---- private messages from the owner's account
    def dm_option(self, key):
        return self.cfg['auto_dm'].get(key, DM_DEFAULTS[key])

    async def dm_refusal(self, client, msg) -> str | None:
        """Why the author must not be written to now, or None."""
        user, now = msg.sender_id, time.time()
        if (datetime.now(timezone.utc) - msg.date).total_seconds() > self.dm_option('max_age_min') * 60:
            return 'объявление уже не свежее'
        if quiet_now(self.dm_option('quiet'), datetime.now(MSK).hour):
            return 'ночь'
        if not user or user <= 0 or getattr(msg.sender, 'bot', False):
            return 'автор не человек'
        if self.db.execute('select 1 from dm where user=? and sent>?',
                           (user, now - self.dm_option('per_person_days') * 86400)).fetchone():
            return 'этому человеку уже писал'
        recent = self.db.execute('select user, sent from dm where sent>?', (now - 86400,)).fetchall()
        if len(recent) >= self.dm_option('per_day'):
            return 'дневной предел сообщений'
        for other, sent in recent:     # somebody has answered: the owner is negotiating already
            last = await client.get_messages(other, limit=5)
            if any(not m.out and m.date.timestamp() > sent for m in last):
                return 'на прошлое предложение уже ответили'
        return None

    async def send_dms(self):
        """Runs from the main loop, not from consider(): poll() already holds the connection lock."""
        while self.dm_queue:
            chat_id, topic, msg_id, name = self.dm_queue.pop(0)
            try:
                async with self.telegram() as client:
                    msg = await client.get_messages(chat_id, ids=msg_id)      # deleted or closed meanwhile?
                    hit = msg and er.evaluate(message_text(msg), normalize(msg)['entities'], self.rules,
                                              self.rate and self.rate['vastrik'])
                    template = hit and self.cfg['auto_dm'].get(hit['kind'])
                    if self.meta('paused', False):
                        refusal = 'сторож на паузе'
                    else:
                        refusal = await self.dm_refusal(client, msg) if template else 'объявление закрыто или изменено'
                    if not refusal:
                        text = template.replace('{link}', message_link(chat_id, topic, msg_id))
                        peer = await msg.get_input_sender()
                        # recorded first: a crash must not lead to a second message
                        self.db.execute('insert into dm values(?,?,?,?)', (msg.sender_id, chat_id, msg_id, time.time()))
                        self.db.commit()
                        await client.send_message(peer, text, parse_mode=None, link_preview=False)
                        await flag_unread(client, peer)
            except Exception as error:
                log.warning('dm failed: %s', type(error).__name__)
                await self.push(f'⚠️ Не смог написать от Вас: {name} ({type(error).__name__}). Проверьте личку, прежде чем писать.')
                continue
            log.info('dm chat=%s msg=%s sent=%s', chat_id, msg_id, not refusal)
            await self.push(f'🤫 {name}: сам не написал, {refusal}.' if refusal else f'✉️ Написал от Вас: {name}\n\n{text}')

    async def on_event(self, event):
        try:
            await self.consider(event.chat_id, event.message)
        except Exception:
            log.exception('event handling failed')

    # ---- periodic
    async def poll(self):
        last = self.meta('last_ids', {})
        async with self.telegram() as client:
            for chat_id in self.chats:
                messages = await client.get_messages(chat_id, limit=20)
                top = max((m.id for m in messages), default=0)
                if str(chat_id) in last:
                    for msg in messages:
                        if msg.id > last[str(chat_id)]:
                            await self.consider(chat_id, msg)
                last[str(chat_id)] = max(top, last.get(str(chat_id), 0))
        self.set_meta('last_ids', last)

    async def refresh_rate(self):
        url = self.cfg.get('rate_url', 'https://kurs.vas3k.club')
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as http:
            page = (await http.get(url)).text
        vastrik = re.search(r'data-exchange-rate="([\d.]+)"', page)
        google = re.search(r'Google</a>:\s*<span[^>]*>([\d.]+)', page)
        if vastrik:
            self.rate = {'vastrik': float(vastrik.group(1)), 'google': float(google.group(1)) if google else 0.0,
                         'at': time.time()}

    async def heartbeat(self):
        if self.cfg.get('heartbeat_url'):
            async with httpx.AsyncClient(timeout=10) as http:
                await http.get(self.cfg['heartbeat_url'])

    async def backfill(self, hours: float):
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        found = 0
        for chat_id, chat in self.chats.items():
            for topic in chat['topics']:
                async with self.telegram() as client:
                    messages = [m async for m in client.iter_messages(chat_id, reply_to=int(topic), limit=200)
                                if m.date >= since]
                for msg in reversed(messages):
                    if found >= BACKFILL_CAP:
                        return found
                    if await self.consider(chat_id, msg, dm=False):
                        found += 1
        return found

    def status_text(self):
        day = self.db.execute('select count(*) from seen where sent>?', (time.time() - 86400,)).fetchone()[0]
        rate = f"Вастрик {self.rate['vastrik']:g} ₽, Гугл {self.rate['google']:g} ₽" if self.rate else 'курс не загружен'
        up = int((time.time() - self.started) / 3600)
        return (f"Сторож обменов: {'на паузе' if self.meta('paused', False) else 'работает'}, "
                f"без перезапуска {up} ч.\nПоймано за сутки: {day}.\n{rate}.")

    async def control(self):
        path = Path(self.cfg['control_file'])
        if not path.exists():
            return
        size, offset = path.stat().st_size, self.meta('control_offset')
        if offset is None or offset > size:
            self.set_meta('control_offset', size)
            return
        if size == offset:
            return
        with path.open('rb') as f:
            f.seek(offset)
            chunk = f.read()
        self.set_meta('control_offset', offset + len(chunk))
        for line in chunk.decode(errors='replace').splitlines():
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            await self.command(cmd.get('cmd', ''), str(cmd.get('arg', '')))

    async def command(self, cmd, arg):
        if cmd == 'pause':
            self.set_meta('paused', True)
            await self.push('⏸ Сторож обменов на паузе. Объявления копятся, уведомлений нет. /resume — продолжить.')
        elif cmd == 'resume':
            self.set_meta('paused', False)
            await self.push('▶️ Сторож обменов снова присылает объявления.')
        elif cmd == 'status':
            await self.push(self.status_text())
        elif cmd == 'test':
            row = self.db.execute('select note from seen order by sent desc limit 1').fetchone()
            await self.push('🧪 Последнее подходящее объявление:\n\n' + row[0] if row else 'Подходящих объявлений ещё не было.')
        elif cmd == 'backfill':
            m = re.match(r'(\d+(?:\.\d+)?)\s*([hд]|ч|d)?', arg or '24h')
            hours = float(m.group(1)) * (24 if m and m.group(2) in ('d', 'д') else 1) if m else 24
            found = await self.backfill(min(hours, 168))
            await self.push(f'Прогон за {hours:g} ч: новых подходящих {found}.')

    async def run(self):
        ids = list(self.chats)
        self.client.add_event_handler(self.on_event, events.NewMessage(chats=ids))
        self.client.add_event_handler(self.on_event, events.MessageEdited(chats=ids))
        log.info('topic watch started: %d chats', len(ids))
        last_poll = last_rate = last_hb = 0.0
        while True:
            now = time.time()
            for due, job, every in ((last_rate, self.refresh_rate, RATE_EVERY), (last_hb, self.heartbeat, HEARTBEAT_EVERY),
                                    (last_poll, self.poll, POLL)):
                if now - due >= every:
                    try:
                        await job()
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        log.warning('%s failed: %s', job.__name__, type(error).__name__)
            last_rate = now if now - last_rate >= RATE_EVERY else last_rate
            last_hb = now if now - last_hb >= HEARTBEAT_EVERY else last_hb
            last_poll = now if now - last_poll >= POLL else last_poll
            try:
                await self.control()
            except Exception as error:
                log.warning('control failed: %s', type(error).__name__)
            await self.send_dms()
            await asyncio.sleep(TICK)


async def worker(client, private: Path, telegram):
    try:
        await Watcher(client, private, telegram).run()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception('topic watch stopped')
        raise
