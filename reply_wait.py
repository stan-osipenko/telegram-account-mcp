"""Wait for messages without spending model time.

An assistant that waits for an answer in Telegram should not re-read chats on a timer: every check
wakes the model. Instead:

* `begin_reply_wait` returns a one-shot `wait_url`. An assistant with a shell runs the returned
  `wait_command` (`curl ... wait_url`). The VPS watches the chats with plain code and the request
  returns as soon as a message that passes the wait's rules arrives (or at the deadline).
* `begin_subscription` returns a reusable URL for a long-lived local watcher: every connection is
  one long poll from the subscription's cursors, so no MCP call is needed between waits.
* `wait_for_reply` does the same inside one tool call for clients without a shell (≤55 s per call).

One wait can cover several chats. Optional rules filter on the server: a message that does not pass
does not end the wait; it is listed in `skipped` so the assistant can see what was filtered and refine
the rules (`set_wait_rules`).

All running waits share one poller: every POLL_SECONDS one messages.getPeerDialogs request reads the
newest message id of every watched chat; history is fetched only for chats that changed. So the
Telegram load depends on time, not on how many waits are open.

A URL needs no connector credentials: the secret in the path is the authorization (kept only as
SHA-256). One-shot waits live in memory and are gone after a restart. A wait's slot is freed the
moment its client disconnects; a wait whose URL is never opened is dropped after CLAIM_SECONDS.
Subscriptions are saved on the VPS and survive restarts until they expire or are cancelled.
"""
import asyncio
from collections import Counter
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qs

from rich import full_rich, message_text

POLL_SECONDS = 3
KEEPALIVE_SECONDS = 20
MAX_WAIT_MINUTES = 360
MAX_TOOL_SECONDS = 55
MAX_ACTIVE = 200
MAX_CHATS = 20
CLAIM_SECONDS = 900
ENDED_SECONDS = 86400          # how long a cancelled subscription is remembered for the watchdog
MAX_SUBSCRIPTION_HOURS = 168
FETCH_LIMIT = 50
SKIPPED_LIMIT = 100
HISTORY_LIMIT = 20
WAIT_PATH = re.compile(r'/wait/([0-9a-f]{32})/([A-Za-z0-9_-]{32,64})')
RULES_ID = re.compile(r'[A-Za-z0-9_-]{1,40}')
RULE_LISTS = ('include', 'include_strong', 'exclude')
RULE_IDS = ('wake_reply_to', 'wake_senders')
RULE_KEYS = {'mode', 'wake_empty_with_file', *RULE_LISTS, *RULE_IDS}
RULES_FORMAT = (
    'rules = {"default": {rule}, "chats": {"<chat_id>": {rule}}, "note": "..."}. A chat rule overrides the '
    'default key by key. rule keys: mode "all" (any message wakes, default) | "filter"; include: terms '
    'that wake; include_strong: terms that wake even if an exclude term is present; exclude: stop terms; '
    'wake_reply_to: message ids, a reply to any wakes; wake_senders: sender ids that always wake; '
    'wake_empty_with_file: a file without text wakes (default true). Terms are case-insensitive substrings '
    '(ё = е, any dash = -) of the text, caption and file name; prefix "re:" for a regular expression.')


def _when(ts):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts)) if ts else None


class WaitRejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


# ---- rules ----

def normalize(text):
    text = (text or '').lower().replace('ё', 'е')
    text = re.sub('[‐-―−]', '-', text)
    return re.sub(r'\s+', ' ', text)


def _terms(value, where):
    if not isinstance(value, list) or len(value) > 500:
        raise ValueError(f'{where} must be a list of at most 500 strings')
    out = []
    for term in value:
        if not isinstance(term, str) or not term.strip() or len(term) > 200:
            raise ValueError(f'{where}: every term must be a non-empty string of at most 200 characters')
        if term.startswith('re:'):
            try:
                re.compile(term[3:], re.I)
            except re.error as error:
                raise ValueError(f'{where}: bad regular expression {term!r}: {error}') from None
        out.append(term)
    return out


def _rule(value, where):
    if not isinstance(value, dict):
        raise ValueError(f'{where} must be an object')
    unknown = set(value) - RULE_KEYS
    if unknown:
        raise ValueError(f'{where}: unknown keys {sorted(unknown)}. {RULES_FORMAT}')
    rule = {}
    if 'mode' in value:
        if value['mode'] not in ('all', 'filter'):
            raise ValueError(f'{where}.mode must be "all" or "filter"')
        rule['mode'] = value['mode']
    for key in RULE_LISTS:
        if key in value:
            rule[key] = _terms(value[key], f'{where}.{key}')
    for key in RULE_IDS:
        if key in value:
            ids = value[key]
            if not isinstance(ids, list) or len(ids) > 1000 or not all(isinstance(i, int) for i in ids):
                raise ValueError(f'{where}.{key} must be a list of integer ids')
            rule[key] = ids
    if 'wake_empty_with_file' in value:
        if not isinstance(value['wake_empty_with_file'], bool):
            raise ValueError(f'{where}.wake_empty_with_file must be true or false')
        rule['wake_empty_with_file'] = value['wake_empty_with_file']
    return rule


def validate_rules(rules):
    """Check a rules object and return it in canonical form (chat ids as strings)."""
    if rules is None:
        return None
    if not isinstance(rules, dict) or set(rules) - {'default', 'chats', 'note'}:
        raise ValueError(RULES_FORMAT)
    out = {'default': _rule(rules.get('default') or {}, 'default'), 'chats': {}}
    chats = rules.get('chats') or {}
    if not isinstance(chats, dict) or len(chats) > 200:
        raise ValueError('chats must be an object {"<chat_id>": rule}, at most 200 chats')
    for chat, rule in chats.items():
        try:
            key = str(int(chat))
        except (TypeError, ValueError):
            raise ValueError(f'chats: {chat!r} is not a numeric chat id') from None
        out['chats'][key] = _rule(rule, f'chats.{key}')
    if isinstance(rules.get('note'), str):
        out['note'] = rules['note'][:2000]
    if len(json.dumps(out, ensure_ascii=False)) > 100_000:
        raise ValueError('rules are too large (100 KB at most)')
    return out


class Rule:
    def __init__(self, rule):
        self.mode = rule.get('mode', 'all')
        self.wake_empty_with_file = rule.get('wake_empty_with_file', True)
        self.reply_to = set(rule.get('wake_reply_to', ()))
        self.senders = set(rule.get('wake_senders', ()))
        self.lists = {key: [re.compile(t[3:], re.I) if t.startswith('re:') else normalize(t)
                            for t in rule.get(key, ())] for key in RULE_LISTS}

    def hit(self, key, haystack):
        return next((t if isinstance(t, str) else t.pattern
                     for t in self.lists[key] if (t in haystack if isinstance(t, str) else t.search(haystack))), None)

    def decide(self, message):
        """(wakes, reason)"""
        if self.mode == 'all':
            return True, 'mode all'
        if message.sender_id in self.senders:
            return True, 'sender'
        if getattr(message, 'reply_to_msg_id', None) in self.reply_to:
            return True, 'reply'
        text = message_text(message)             # a rich message has an empty plain text
        file = getattr(message, 'file', None)
        haystack = normalize(text + ' ' + (getattr(file, 'name', None) or ''))
        if term := self.hit('include_strong', haystack):
            return True, f'strong: {term}'
        if term := self.hit('exclude', haystack):
            return False, f'stop: {term}'
        if term := self.hit('include', haystack):
            return True, f'include: {term}'
        if file is not None and not text.strip() and self.wake_empty_with_file:
            return True, 'file without text'
        return False, 'no trigger'


def rule_for(rules, chat_id):
    if not rules:
        return Rule({})
    return Rule({**rules.get('default', {}), **rules.get('chats', {}).get(str(chat_id), {})})


# ---- polling ----

async def fetch_tops(client, chats):
    """{chat_id: newest message id} in one request per 100 chats; unknown chats are left out."""
    from telethon import functions, types, utils
    tops = {}
    for start in range(0, len(chats), 100):
        peers = []
        for chat in chats[start:start + 100]:
            try:
                peers.append(types.InputDialogPeer(peer=await client.get_input_entity(chat)))
            except (ValueError, TypeError):
                pass
        if peers:
            result = await client(functions.messages.GetPeerDialogsRequest(peers=peers))
            for dialog in result.dialogs:
                tops[utils.get_peer_id(dialog.peer)] = dialog.top_message
    return tops


class Poller:
    """Shared newest-id cache: at most one getPeerDialogs per POLL_SECONDS for all running waits."""

    def __init__(self, telegram, clock=time.time, fetch=fetch_tops):
        self.telegram, self.clock, self.fetch = telegram, clock, fetch
        self.lock = asyncio.Lock()
        self.tops, self.when = {}, {}
        self.active = Counter()

    def register(self, chats):
        self.active.update(chats)

    def unregister(self, chats):
        self.active.subtract(chats)
        self.active += Counter()

    async def tops_for(self, chats):
        async with self.lock:
            now = self.clock()
            if any(now - self.when.get(c, -1e18) >= POLL_SECONDS * 0.9 for c in chats):
                stale = [c for c in dict.fromkeys([*chats, *self.active])
                         if now - self.when.get(c, -1e18) >= POLL_SECONDS * 0.5]
                async with self.telegram() as client:
                    got = await self.fetch(client, stale)
                for chat in stale:
                    self.when[chat], self.tops[chat] = now, got.get(chat)
        return {c: self.tops.get(c) for c in chats}


def basic_match(message, spec, topic_of):
    if message.out and not spec['include_outgoing']:
        return False
    if spec.get('sender_id') and message.sender_id != spec['sender_id']:
        return False
    if spec.get('topic_id') and topic_of(message) != spec['topic_id']:
        return False
    return True


async def run_watch(ctx, spec, deadline, tick=None):
    """Poll until a message passes the rules or the deadline. Returns status, woken messages by chat,
    skipped (filtered) messages and the cursor of every chat."""
    cursors = {int(c): int(i) for c, i in spec['after'].items()}
    chats = list(cursors)
    rules = ctx.rules(spec)
    per_chat = {c: rule_for(rules, c) for c in chats}
    skipped, woke = [], {}
    ctx.poller.register(chats)
    try:
        while True:
            try:
                tops = await ctx.poller.tops_for(chats)
                for chat in chats:
                    top = tops.get(chat)
                    if top is not None and top <= cursors[chat]:
                        continue
                    async with ctx.telegram() as client:
                        messages = await client.get_messages(chat, limit=FETCH_LIMIT, min_id=cursors[chat],
                                                             reverse=True)
                        for message in messages:         # long rich messages arrive cut
                            if message and basic_match(message, spec, ctx.topic_of):
                                await full_rich(client, chat, message)
                    for message in sorted((m for m in messages if m and m.id > cursors[chat]), key=lambda m: m.id):
                        cursors[chat] = message.id
                        if not basic_match(message, spec, ctx.topic_of):
                            continue
                        wakes, reason = per_chat[chat].decide(message)
                        if wakes:
                            woke.setdefault(chat, []).append(ctx.record(message))
                        elif len(skipped) < SKIPPED_LIMIT:
                            item = ctx.record(message)
                            skipped.append({'chat_id': chat, 'id': message.id, 'sender_id': message.sender_id,
                                            'sender': item.get('sender_name'),
                                            'text': (item.get('text') or '')[:80], 'reason': reason})
            except ValueError as error:          # rate limit: wait it out
                match = re.search(r'retry after (\d+)', str(error))
                if not match:
                    raise
                await ctx.sleep(min(int(match[1]), max(0, deadline - ctx.clock())))
            if woke:
                return {'status': 'message', 'by_chat': woke, 'skipped': skipped, 'cursors': cursors}
            if ctx.clock() + POLL_SECONDS > deadline:
                return {'status': 'timeout', 'by_chat': {}, 'skipped': skipped, 'cursors': cursors}
            if tick:
                await tick()
            await ctx.sleep(POLL_SECONDS)
    finally:
        ctx.poller.unregister(chats)


def result_payload(spec, outcome):
    after = {int(c): int(i) for c, i in spec['after'].items()}
    cursors = outcome.get('cursors') or after
    by_chat = outcome.get('by_chat') or {}
    messages = [m for chat in after for m in by_chat.get(chat, [])]
    status = outcome['status']
    payload = {'status': status, 'messages': messages,
               'by_chat': {str(c): {'messages': by_chat.get(c, []), 'last_message_id': cursors[c]}
                           for c in after if by_chat.get(c)},
               'skipped': outcome.get('skipped', []),
               'after': {str(c): i for c, i in after.items()},
               'last_message_ids': {str(c): cursors[c] for c in after}}
    if 'error' in outcome:
        payload['error'] = outcome['error']
    if len(after) == 1:
        (chat, first), = after.items()
        payload.update(chat_id=chat, after_message_id=first, last_message_id=cursors[chat])
        next_after = f'after_message_id={cursors[chat]}'
    else:
        next_after = 'after=last_message_ids'
    payload['next'] = {
        'message': 'Read what woke you (attachments with view_attachment), act, then start the next wait with '
                   + next_after + '.',
        'timeout': 'Nothing passed the rules. Start the next wait with ' + next_after + '.',
        'restarting': 'The server is restarting, nothing is lost. Subscription: reconnect to the same URL in '
                      '15 seconds. One-shot wait: start a new one with ' + next_after + '.',
    }.get(status, 'Read the chats, then start a new wait.')
    if payload['skipped']:
        payload['next'] += ' Check skipped: if something there mattered, extend the rules (set_wait_rules).'
    return payload


# ---- waits and subscriptions ----

class WaitStore:
    """Waits {id: record}. Secrets only as SHA-256. Subscriptions are saved to `path`."""

    def __init__(self, base_url=None, clock=time.time, path=None):
        self.base_url, self.clock, self.path = base_url, clock, path
        self.waits, self.running, self.closing = {}, {}, False
        self.ended = {}      # {id: why and when}: the watchdog tells a cancelled subscription from a lost one
        if path and Path(path).exists():
            try:
                saved = json.loads(Path(path).read_text())
                self.waits = {k: v for k, v in saved.items() if v.get('kind') == 'subscription'}
                self.ended = {k: v for k, v in saved.items() if v.get('kind') == 'ended'}
            except (OSError, ValueError):
                self.waits = {}
            for wait in self.waits.values():
                if wait.get('connected'):
                    self._log(wait, {'start': wait.get('seen'), 'end': self.clock(), 'result': 'server restarted'})
                    wait['seen'] = self.clock()   # it was listening until now: silence starts here
                    self._renew(wait)
                wait['connected'] = False
            self.save()

    def save(self):
        if self.path:
            subs = {k: v for k, v in self.waits.items() if v['kind'] == 'subscription'}
            temporary = Path(self.path).with_suffix('.tmp')
            temporary.write_text(json.dumps({**subs, **self.ended}))
            temporary.replace(self.path)

    def _renew(self, wait):
        """A subscription in use never expires: its full lifetime starts again whenever a client connects or
        leaves. One that nobody uses still expires."""
        ttl = wait.setdefault('ttl', wait['deadline'] - wait['created'])     # saved before 'ttl' existed
        wait['deadline'] = max(wait['deadline'], self.clock() + ttl)

    def _prune(self):
        now = self.clock()
        self.ended = {k: e for k, e in self.ended.items() if now - e['at'] < ENDED_SECONDS}
        gone = [k for k, w in self.waits.items()
                if (w['kind'] == 'wait' and not w['claimed'] and now > w['created'] + CLAIM_SECONDS)
                or (w['deadline'] < now - 60 and k not in self.running)]
        for key in gone:
            del self.waits[key]
        if gone:
            self.save()

    def _new(self, kind, spec, deadline, replace_key=''):
        if not self.base_url:
            raise ValueError('This instance has no public address; use wait_for_reply instead')
        self._prune()
        if replace_key:
            for key in [k for k, w in self.waits.items() if w.get('replace_key') == replace_key]:
                self.cancel(key, 'replaced')
        if len(self.waits) >= MAX_ACTIVE:
            raise ValueError(f'Too many active waits (max {MAX_ACTIVE}); cancel some with cancel_wait '
                             '(list_waits shows them)')
        wait_id, secret = secrets.token_hex(16), secrets.token_urlsafe(32)
        self.waits[wait_id] = {'kind': kind, 'spec': spec, 'created': self.clock(), 'deadline': deadline,
                               'claimed': False, 'connected': False, 'replace_key': replace_key,
                               'secret_sha256': hashlib.sha256(secret.encode()).hexdigest()}
        if kind == 'subscription':
            self.save()
        return wait_id, f'{self.base_url}/wait/{wait_id}/{secret}'

    def create(self, spec, minutes, replace_key=''):
        if not 1 <= minutes <= MAX_WAIT_MINUTES:
            raise ValueError(f'timeout_minutes must be between 1 and {MAX_WAIT_MINUTES}')
        deadline = self.clock() + minutes * 60
        wait_id, url = self._new('wait', spec, deadline, replace_key)
        return wait_id, url, deadline

    def subscribe(self, spec, hours, replace_key='', alert_after_minutes=0):
        if not 1 <= hours <= MAX_SUBSCRIPTION_HOURS:
            raise ValueError(f'ttl_hours must be between 1 and {MAX_SUBSCRIPTION_HOURS}')
        if alert_after_minutes and not 5 <= alert_after_minutes <= 1440:
            raise ValueError('alert_after_minutes must be 0 (off) or 5–1440')
        deadline = self.clock() + hours * 3600
        wait_id, url = self._new('subscription', spec, deadline, replace_key)
        self.waits[wait_id].update(ttl=hours * 3600, connected_until=0, seen=self.clock(),
                                   alert_after_minutes=alert_after_minutes)
        self.save()
        return wait_id, url, deadline

    def close(self):
        """The service is stopping: every connected client gets a complete answer at once."""
        self.closing = True
        for wait_id in list(self.running):
            self.stop(wait_id, 'restarting')

    def claim(self, wait_id, secret):
        if self.closing:
            raise WaitRejected(503, 'The server is restarting; reconnect in 15 seconds')
        self._prune()
        wait = self.waits.get(wait_id)
        if not wait or not hmac.compare_digest(wait['secret_sha256'],
                                               hashlib.sha256(secret.encode()).hexdigest()):
            raise WaitRejected(404, 'Unknown, cancelled or expired wait; start a new one')
        if wait['deadline'] <= self.clock():
            raise WaitRejected(410, 'This wait has expired; start a new one')
        if wait['kind'] == 'wait':
            if wait['claimed']:
                raise WaitRejected(409, 'This wait URL was already used; start a new wait')
        elif wait_id in self.running:
            self.stop(wait_id, 'replaced')       # a new connection takes over the subscription
        wait['claimed'] = wait['connected'] = True
        wait['connection'] = wait.get('connection', 0) + 1   # release() of an older connection is told apart by it
        if wait['kind'] == 'subscription':
            wait['seen'] = self.clock()
            self._renew(wait)
            self.save()
        return wait

    def connected_until(self, wait_id, deadline):
        """Record how long this connection may last: an outside watchdog treats a connected
        subscription past this time (+ slack) as silent, e.g. after a crash."""
        wait = self.waits.get(wait_id)
        if wait and wait['kind'] == 'subscription':
            wait['connected_until'] = deadline
            self.save()

    def stop(self, wait_id, reason):
        task = self.running.pop(wait_id, None)
        if task:
            task.end_reason = reason
            task.cancel()

    @staticmethod
    def _log(wait, entry):
        wait['history'] = (wait.get('history') or [])[-(HISTORY_LIMIT - 1):] + [entry]

    def release(self, wait_id, cursors=None, result=None, connection=None, started=None):
        """Connection over: a one-shot wait is deleted, a subscription keeps its new cursors and a
        line in its connection history (when, how long, how it ended) for diagnosing dropped links.
        `connection` is its number from claim(): if a newer one has taken over, only the history changes."""
        wait = self.waits.get(wait_id)
        if not wait:
            return
        if wait['kind'] == 'wait':
            del self.waits[wait_id]
            return
        if result:
            self._log(wait, {'start': wait.get('seen') if started is None else started, 'end': self.clock(), 'result': result})
        if connection is not None and connection != wait.get('connection'):
            self.save()
            return
        wait['connected'] = False
        wait['seen'] = self.clock()
        self._renew(wait)
        if cursors:
            wait['spec']['after'] = {str(c): i for c, i in cursors.items()}
        self.save()

    def cancel(self, wait_id, reason='cancelled'):
        keys = list(self.waits) if wait_id == 'all' else [wait_id]
        found = [k for k in keys if k in self.waits]
        for key in found:
            self.stop(key, reason)
            if self.waits.pop(key).get('alert_after_minutes'):
                self.ended[key] = {'kind': 'ended', 'reason': reason, 'at': self.clock()}
        if found:
            self.save()
        return found

    def listing(self):
        self._prune()
        now = self.clock()
        return [{'wait_id': k, 'kind': w['kind'], 'chats': [int(c) for c in w['spec']['after']],
                 'after': w['spec']['after'], 'rules_id': w['spec'].get('rules_id') or None,
                 'replace_key': w.get('replace_key') or None,
                 'created_seconds_ago': int(now - w['created']), 'expires_in_seconds': int(w['deadline'] - now),
                 'client_connected': k in self.running,
                 'url_opened': w['claimed'],
                 **({'recent_connections': [
                     {'started': _when(h.get('start')), 'seconds': int((h.get('end') or 0) - (h.get('start') or 0)),
                      'result': h.get('result')} for h in w.get('history', [])[-10:]]}
                    if w['kind'] == 'subscription' else {}),
                 **({'alert_after_minutes': w['alert_after_minutes'],
                     'last_seen_seconds_ago': int(now - w.get('seen', now))}
                    if w.get('alert_after_minutes') else {})} for k, w in self.waits.items()]


class Context:
    def __init__(self, telegram, record, topic_of, rules_dir=None, sleep=asyncio.sleep, clock=time.time,
                 fetch=fetch_tops):
        self.telegram, self.record, self.topic_of = telegram, record, topic_of
        self.rules_dir = Path(rules_dir) if rules_dir else None
        self.sleep, self.clock = sleep, clock
        self.poller = Poller(telegram, clock, fetch)

    def rules_path(self, rules_id):
        if not RULES_ID.fullmatch(rules_id or ''):
            raise ValueError('rules_id: 1–40 letters, digits, - or _')
        if not self.rules_dir:
            raise ValueError('Saved rules are not available on this instance')
        return self.rules_dir / f'{rules_id}.json'

    def load_rules(self, rules_id):
        path = self.rules_path(rules_id)
        if not path.exists():
            raise ValueError(f'No rules saved under {rules_id!r}; create them with set_wait_rules')
        return json.loads(path.read_text())

    def save_rules(self, rules_id, rules):
        path = self.rules_path(rules_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps(rules, ensure_ascii=False, indent=1))

    def rules(self, spec):
        """Rules at the start of every connection, so set_wait_rules applies to the next wait."""
        if spec.get('rules_id'):
            return self.load_rules(spec['rules_id'])
        return spec.get('rules')


def parse_after(text):
    """'chat:id,chat:id' or a JSON object {chat: id}."""
    text = (text or '').strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return {int(c): int(i) for c, i in value.items()}
    except ValueError:
        pass
    return {int(c): int(i) for c, i in (part.rsplit(':', 1) for part in text.split(',') if part)}


async def wait_disconnect(receive):
    while (await receive())['type'] != 'http.disconnect':
        pass


def create_wait_app(store, ctx):
    """ASGI handler for GET /wait/<id>/<secret>: a long poll. Headers go out at once, a space every
    KEEPALIVE_SECONDS keeps proxies from closing the idle connection, then one JSON object. When the
    client goes away the poll stops and the slot is freed at once.
    Subscriptions take ?minutes=1–360 (default 50) and optional ?after=chat:id,chat:id."""
    async def app(scope, receive, send):
        async def start(status):
            await send({'type': 'http.response.start', 'status': status,
                        'headers': [(b'content-type', b'application/json; charset=utf-8'),
                                    (b'cache-control', b'no-store')]})

        async def finish(payload):
            await send({'type': 'http.response.body',
                        'body': json.dumps(payload, ensure_ascii=False).encode() + b'\n'})

        async def refuse(status, error):
            # the code is in the body too: `curl -s` in a watcher does not show the HTTP status
            await start(status)
            await finish({'status': 'error', 'code': status, 'error': error})

        match = WAIT_PATH.fullmatch(scope.get('path', ''))
        if not match:
            return await refuse(404, 'Not found')
        if scope.get('method') not in ('GET', 'POST'):
            return await refuse(405, 'Use GET (curl URL)')
        wait_id = match[1]
        try:
            query = parse_qs((scope.get('query_string') or b'').decode())
            minutes = int(query.get('minutes', ['50'])[0])
            after = parse_after(query.get('after', [''])[0])
            if not 1 <= minutes <= MAX_WAIT_MINUTES:
                raise ValueError
            wait = store.claim(wait_id, match[2])
        except WaitRejected as error:
            return await refuse(error.status, str(error))
        except ValueError:
            return await refuse(400, 'Bad minutes or after')
        spec, connection, started = wait['spec'], wait['connection'], wait.get('seen')
        if wait['kind'] == 'subscription':
            spec = {**spec, 'after': {**spec['after'],
                                      **{str(c): i for c, i in after.items() if str(c) in spec['after']}}}
            deadline = min(wait['deadline'], ctx.clock() + minutes * 60)
            store.connected_until(wait_id, deadline)
        else:
            deadline = wait['deadline']
        try:
            await start(200)
        except BaseException:                    # the client left before the headers
            store.release(wait_id, None, 'client disconnected', connection, started)
            raise
        if store.closing or store.waits.get(wait_id) is not wait or wait['connection'] != connection:
            # ended while the headers were being sent: stop() had no task to stop yet
            status = ('cancelled' if store.waits.get(wait_id) is not wait else
                      'replaced' if wait['connection'] != connection else 'restarting')
            store.release(wait_id, None, 'answer sent: ' + status, connection, started)
            return await finish(result_payload(spec, {'status': status}))
        last = [ctx.clock()]

        async def tick():
            if ctx.clock() - last[0] >= KEEPALIVE_SECONDS:
                last[0] = ctx.clock()
                await send({'type': 'http.response.body', 'body': b' ', 'more_body': True})

        task = asyncio.ensure_future(run_watch(ctx, spec, deadline, tick))
        task.end_reason = None
        store.running[wait_id] = task
        gone = asyncio.ensure_future(wait_disconnect(receive))
        cursors, ended = None, 'client disconnected'
        try:
            await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():                  # client disconnected: free the slot, nothing to send
                task.cancel()
                return
            try:
                outcome = task.result()
                cursors = outcome['cursors']
            except asyncio.CancelledError:
                outcome = {'status': task.end_reason or 'cancelled'}
            except Exception as error:  # noqa: BLE001 - report instead of dropping the connection
                outcome = {'status': 'error', 'error': str(error)[:300]}
            ended = 'answer sent: ' + outcome['status']
            try:
                await finish(result_payload(spec, outcome))
            except Exception:  # noqa: BLE001 - the client went away; do not move the cursors
                cursors, ended = None, 'answer could not be sent'
        finally:
            gone.cancel()
            if store.running.get(wait_id) is task:
                del store.running[wait_id]
            if wait_id in store.waits and store.waits[wait_id] is wait:
                store.release(wait_id, cursors, ended, connection, started)
    app.close = store.close
    return app


def register_reply_wait_tools(mcp, telegram, checked_entity, record, topic_of, read, base_url,
                              private=None, write=None):
    private = Path(private) if private else None
    store = WaitStore(base_url, path=private / 'wait-subscriptions.json' if private else None)
    ctx = Context(telegram, record, topic_of, private / 'wait-rules' if private else None)
    write = write or read

    async def resolve(chat_id, expected_chat, chat_ids, after_message_id, after):
        """[(chat_id, after_id)], [chat records]. chat_id+expected_chat is checked by name;
        chat_ids are read-only targets resolved by id."""
        from telethon import utils
        if chat_ids:
            if chat_id:
                raise ValueError('Pass either chat_id (one chat) or chat_ids (several), not both')
            ids = list(dict.fromkeys(int(c) for c in chat_ids))
        elif chat_id:
            ids = [int(chat_id)]
        else:
            raise ValueError('chat_id or chat_ids is required')
        if len(ids) > MAX_CHATS:
            raise ValueError(f'At most {MAX_CHATS} chats per wait')
        given = {int(c): int(i) for c, i in (after or {}).items()}
        cursors, chats = {}, []
        async with telegram() as client:
            for index, chat in enumerate(ids):
                if chat_ids:
                    entity = await client.get_entity(chat)
                    info = {'chat_id': utils.get_peer_id(entity), 'name': utils.get_display_name(entity)}
                else:
                    entity, info = await checked_entity(client, chat, expected_chat)
                key = info['chat_id']
                start = given.get(chat, given.get(key, after_message_id if not chat_ids else 0))
                if start <= 0:
                    newest = await client.get_messages(entity, limit=1)
                    start = newest[0].id if newest else 0
                cursors[str(key)] = start
                chats.append(info)
        return cursors, chats

    async def make_spec(chat_id, expected_chat, chat_ids, after_message_id, after, topic_id, sender_id,
                        include_outgoing, rules, rules_id):
        if rules is not None and rules_id:
            raise ValueError('Pass rules or rules_id, not both')
        rules = validate_rules(rules)
        if rules_id:
            ctx.load_rules(rules_id)            # fail now if missing
        cursors, chats = await resolve(chat_id, expected_chat, chat_ids, after_message_id, after)
        return {'after': cursors, 'topic_id': topic_id, 'sender_id': sender_id,
                'include_outgoing': include_outgoing, 'rules': rules, 'rules_id': rules_id or None}, chats

    @mcp.tool(annotations=read)
    async def begin_reply_wait(chat_id: int = 0, expected_chat: str = '', after_message_id: int = 0,
                               timeout_minutes: int = 90, topic_id: int = 0, sender_id: int = 0,
                               include_outgoing: bool = False, chat_ids: list[int] | None = None,
                               after: dict[str, int] | None = None, rules: dict | None = None,
                               rules_id: str = '', replace_key: str = '') -> dict:
        """Wait for messages WITHOUT polling chats yourself. Use whenever you expect a reply and would
        otherwise re-check a chat on a timer.
        Returns wait_command (curl). The VPS watches the chats with plain code (no model time); the
        command finishes within seconds of a message that passes the rules, or at the deadline.
        How to run it depends on your environment:
        - it WAKES you when a background command finishes (Claude Code run_in_background): run it in
          the background and end your turn;
        - it does NOT (Codex and most other agents): run it as a normal foreground command and do not
          end your turn. You are blocked but spend nothing while it waits. Keep timeout_minutes below
          your command timeout (e.g. 20 min with a 25 min command timeout) and loop.
        One chat: chat_id + expected_chat (+ after_message_id). Several chats (up to 20) in one wait:
        chat_ids=[...] and optionally after={"<chat_id>": message_id}; default is the newest message now.
        Filter on the server: rules={...} or rules_id of rules saved with set_wait_rules (see
        get_wait_rules for the format). Messages that do not pass do not end the wait; they come back in
        `skipped` so you can refine the rules. Without rules any incoming message wakes.
        Output is JSON: status message|timeout|error|cancelled|replaced|restarting, messages (each with chat_id),
        by_chat, skipped, last_message_ids (cursors for the next wait; last_message_id for one chat).
        Incoming only unless include_outgoing; sender_id / topic_id narrow it further.
        replace_key: a new wait with the same key cancels the old one (e.g. one key per watcher), so
        waits do not pile up. The URL works once, needs no credentials, expires after timeout_minutes
        (1–360); a URL never opened is dropped after 15 min; the slot is freed as soon as curl stops.
        list_waits / cancel_wait manage open waits. For a permanent watcher use begin_subscription.
        No shell? Use wait_for_reply."""
        spec, chats = await make_spec(chat_id, expected_chat, chat_ids, after_message_id, after, topic_id,
                                      sender_id, include_outgoing, rules, rules_id)
        wait_id, url, deadline = store.create(spec, timeout_minutes, replace_key)
        result = {'wait_id': wait_id, 'chats': chats, 'after': spec['after'],
                  'wait_url': url, 'expires_in_seconds': int(deadline - time.time()),
                  'wait_command': f"curl -sS --max-time {timeout_minutes * 60 + 60} '{url}'",
                  'how_to': ('If finishing background commands wakes you (Claude Code), run wait_command in the '
                             'background and end your turn. Otherwise (Codex and most agents) run it in the '
                             'foreground and keep your turn open: nothing is spent while it waits. Then act and '
                             'start the next wait from last_message_ids.')}
        if len(chats) == 1:
            result.update(chat=chats[0], after_message_id=next(iter(spec['after'].values())))
        return result

    @mcp.tool(annotations=read)
    async def wait_for_reply(chat_id: int = 0, expected_chat: str = '', after_message_id: int = 0,
                             seconds: int = 50, topic_id: int = 0, sender_id: int = 0,
                             include_outgoing: bool = False, chat_ids: list[int] | None = None,
                             after: dict[str, int] | None = None, rules: dict | None = None,
                             rules_id: str = '') -> dict:
        """Block up to `seconds` (1–55) until a message passes the rules, checking every ~3 s on the
        VPS. Same chats, cursors and rules as begin_reply_wait. For clients without a shell; with a
        shell prefer begin_reply_wait or begin_subscription. Pass last_message_ids from the previous
        result as `after` (or last_message_id as after_message_id) when calling again."""
        if not 1 <= seconds <= MAX_TOOL_SECONDS:
            raise ValueError(f'seconds must be between 1 and {MAX_TOOL_SECONDS}')
        spec, chats = await make_spec(chat_id, expected_chat, chat_ids, after_message_id, after, topic_id,
                                      sender_id, include_outgoing, rules, rules_id)
        outcome = await run_watch(ctx, spec, time.time() + seconds)
        return {**result_payload(spec, outcome), 'chats': chats}

    @mcp.tool(annotations=read)
    async def begin_subscription(chat_ids: list[int], rules_id: str = '', rules: dict | None = None,
                                 ttl_hours: int = 24, after: dict[str, int] | None = None,
                                 include_outgoing: bool = False, replace_key: str = '',
                                 alert_after_minutes: int = 0) -> dict:
        """A reusable wait URL for a local watcher script, so no MCP call is needed between waits.
        Each connection (curl the URL, optional ?minutes=1–360, default 50) is one long poll over the
        chats: it returns when a message passes the rules or at the end of `minutes`, like
        begin_reply_wait. The server keeps the cursors and moves them after every delivered answer;
        ?after=chat:id,chat:id overrides them. A dropped link can lose an answer that reached the proxy
        but not you, so a robust watcher always passes ?after= with last_message_ids of the last answer it
        actually parsed (first connection: none). list_waits shows each subscription's recent connections
        and how they ended. A new connection
        replaces a running one. Rules by rules_id are re-read at every connection, so set_wait_rules
        applies at once. Survives restarts. ttl_hours (1–168) starts again at every connection, so a
        subscription in use does not expire and an abandoned one does; cancel with cancel_subscription.
        alert_after_minutes (0 = off, 5–1440): if no client has been connected for that long, a
        watchdog on the VPS sends an alert to the people configured for this instance (and a note when
        it is back) — so a dead watcher computer is noticed. It also alerts when the
        subscription expires. replace_key names it in the alert.
        Keep the URL private: anyone who has it can read those chats until it is cancelled or expires
        unused; if it leaks, cancel it."""
        if not chat_ids:
            raise ValueError('chat_ids is required')
        spec, chats = await make_spec(0, '', chat_ids, 0, after, 0, 0, include_outgoing, rules, rules_id)
        wait_id, url, deadline = store.subscribe(spec, ttl_hours, replace_key, alert_after_minutes)
        return {'subscription_id': wait_id, 'chats': chats, 'after': spec['after'], 'url': url,
                'expires_in_seconds': int(deadline - time.time()),
                'connect_command': f"curl -sS --max-time 3100 '{url}?minutes=50'",
                'how_to': ('Run connect_command in a loop from a watcher script: on status message wake the '
                           'agent with the JSON, on timeout reconnect at once, on a connection error retry '
                           'after a few seconds. "code": 404 or 410 in the body (also the HTTP status) means the '
                           'subscription is gone: stop the loop and create a new one.')}

    @mcp.tool(annotations=read)
    async def list_waits() -> dict:
        """Open waits and subscriptions on this server: id, kind, chats, cursors, rules_id, age, expiry,
        whether a client is connected right now and whether the URL was ever opened."""
        waits = store.listing()
        return {'waits': waits, 'count': len(waits), 'max_active': MAX_ACTIVE}

    @mcp.tool(annotations=write)
    async def cancel_wait(wait_id: str) -> dict:
        """Cancel one wait or subscription by id, or every one with wait_id='all'. A connected client
        gets status 'cancelled'. Only affects waits on this server, never messages or chats."""
        found = store.cancel(wait_id.strip())
        return {'cancelled': found, 'remaining': len(store.waits)}

    @mcp.tool(annotations=write)
    async def cancel_subscription(subscription_id: str) -> dict:
        """Cancel a subscription made by begin_subscription (same as cancel_wait)."""
        found = store.cancel(subscription_id.strip())
        return {'cancelled': found, 'remaining': len(store.waits)}

    @mcp.tool(annotations=read)
    async def get_wait_rules(rules_id: str = '') -> dict:
        """Saved wait rules: without rules_id the list of saved ids, with it the rules themselves, plus
        the rules format."""
        if not rules_id:
            ids = sorted(p.stem for p in ctx.rules_dir.glob('*.json')) if ctx.rules_dir and ctx.rules_dir.exists() else []
            return {'rules_ids': ids, 'format': RULES_FORMAT}
        return {'rules_id': rules_id, 'rules': ctx.load_rules(rules_id), 'format': RULES_FORMAT}

    @mcp.tool(annotations=write)
    async def set_wait_rules(rules_id: str, rules: dict) -> dict:
        """Save (replace) wait rules under rules_id, for begin_reply_wait / begin_subscription
        rules_id=… Running waits pick them up at their next connection. Format: see get_wait_rules.
        Only changes the server-side filter, never messages or chats."""
        clean = validate_rules(rules)
        ctx.save_rules(rules_id, clean)
        return {'saved': True, 'rules_id': rules_id, 'chats': sorted(clean['chats']),
                'terms': {k: sum(len(r.get(k, [])) for r in [clean['default'], *clean['chats'].values()])
                          for k in RULE_LISTS}}

    return begin_reply_wait, wait_for_reply, create_wait_app(store, ctx)
