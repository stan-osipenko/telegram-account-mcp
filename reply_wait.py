"""Wait for a reply without spending model time.

An assistant that is waiting for someone to answer in Telegram should not re-read the chat on a
timer: every check wakes the model. Instead:

* `begin_reply_wait` returns a one-shot `wait_url`. An assistant with a shell runs the returned
  `wait_command` (`curl ... wait_url`). The VPS checks the chat every few seconds with plain code;
  the request returns as soon as a new matching message arrives (or at the deadline). Where a
  finished background command wakes the assistant (Claude Code) it runs in the background and the
  assistant ends its turn; elsewhere (Codex) it runs in the foreground and the assistant keeps its
  turn open, blocked on the command, spending nothing until it returns.
* `wait_for_reply` does the same inside one tool call for clients without a shell, for at most
  55 seconds per call.

The URL needs no connector credentials: the single-use secret in the path is the authorization,
it is bound to one chat and filter, and it is burned when the request starts. Waits live in memory;
a service restart ends them with a connection error, after which the assistant reads the chat and
starts a new wait.
"""
import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time

POLL_SECONDS = 3
KEEPALIVE_SECONDS = 20
MAX_WAIT_MINUTES = 360
MAX_TOOL_SECONDS = 55
MAX_ACTIVE = 20
WAIT_PATH = re.compile(r'/wait/([0-9a-f]{32})/([A-Za-z0-9_-]{32,64})')


class WaitRejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class WaitStore:
    """In-memory one-shot waits: {wait_id: spec}. Secrets are kept only as SHA-256."""

    def __init__(self, base_url=None, clock=time.time):
        self.base_url = base_url
        self.clock = clock
        self.waits = {}

    def _prune(self):
        now = self.clock()
        for key in [k for k, w in self.waits.items() if w['deadline'] < now - 60]:
            del self.waits[key]

    def create(self, spec, minutes):
        if not self.base_url:
            raise ValueError('This instance has no public address; use wait_for_reply instead')
        if not 1 <= minutes <= MAX_WAIT_MINUTES:
            raise ValueError(f'timeout_minutes must be between 1 and {MAX_WAIT_MINUTES}')
        self._prune()
        if len(self.waits) >= MAX_ACTIVE:
            raise ValueError(f'Too many active waits (max {MAX_ACTIVE}); let some finish first')
        wait_id, secret = secrets.token_hex(16), secrets.token_urlsafe(32)
        deadline = self.clock() + minutes * 60
        self.waits[wait_id] = {**spec, 'deadline': deadline, 'claimed': False,
                               'secret_sha256': hashlib.sha256(secret.encode()).hexdigest()}
        return wait_id, f'{self.base_url}/wait/{wait_id}/{secret}', deadline

    def claim(self, wait_id, secret):
        self._prune()
        wait = self.waits.get(wait_id)
        if not wait or not hmac.compare_digest(wait['secret_sha256'],
                                               hashlib.sha256(secret.encode()).hexdigest()):
            raise WaitRejected(404, 'Unknown or expired wait')
        if wait['claimed']:
            raise WaitRejected(409, 'This wait URL was already used; start a new wait')
        if wait['deadline'] <= self.clock():
            raise WaitRejected(410, 'This wait has expired; start a new wait')
        wait['claimed'] = True
        return wait


def matches(message, spec, topic_of):
    if not message or message.id <= spec['after_message_id']:
        return False
    if message.out and not spec['include_outgoing']:
        return False
    if spec['sender_id'] and message.sender_id != spec['sender_id']:
        return False
    if spec['topic_id'] and topic_of(message) != spec['topic_id']:
        return False
    return True


async def check_once(telegram, spec, record, topic_of):
    """New matching messages, oldest first. One short Telegram request under the shared lock."""
    async with telegram() as client:
        messages = await client.get_messages(spec['chat_id'], limit=50, min_id=spec['after_message_id'])
    found = [m for m in messages if matches(m, spec, topic_of)]
    return [record(m) for m in sorted(found, key=lambda m: m.id)]


async def poll(telegram, spec, record, topic_of, deadline, tick=None, sleep=asyncio.sleep, clock=time.time):
    """Check every POLL_SECONDS until something matches or the deadline. Rate limits and transient
    errors are retried; tick() is awaited between checks (HTTP keep-alive)."""
    while True:
        try:
            found = await check_once(telegram, spec, record, topic_of)
        except ValueError as error:          # rate limit: wait it out
            match = re.search(r'retry after (\d+)', str(error))
            if not match:
                raise
            await sleep(min(int(match[1]), max(0, deadline - clock())))
            found = []
        if found:
            return {'status': 'message', 'messages': found}
        if clock() + POLL_SECONDS > deadline:
            return {'status': 'timeout', 'messages': []}
        if tick:
            await tick()
        await sleep(POLL_SECONDS)


def result_payload(spec, outcome):
    last = max([m['id'] for m in outcome['messages']], default=spec['after_message_id'])
    return {**outcome, 'chat_id': spec['chat_id'], 'after_message_id': spec['after_message_id'],
            'last_message_id': last,
            'next': ('Read the chat (attachments with view_attachment), act, then start a new wait with '
                     f'after_message_id={last} if you still expect an answer.' if outcome['status'] == 'message'
                     else f'Nothing new. Start a new wait with after_message_id={last} to keep waiting.')}


def create_wait_app(store, telegram, record, topic_of, sleep=asyncio.sleep, clock=time.time):
    """ASGI handler for GET /wait/<wait_id>/<secret>: a long poll. Headers go out at once, a space
    every KEEPALIVE_SECONDS keeps proxies from closing the idle connection, then one JSON object."""
    async def app(scope, receive, send):
        async def start(status):
            await send({'type': 'http.response.start', 'status': status,
                        'headers': [(b'content-type', b'application/json; charset=utf-8'),
                                    (b'cache-control', b'no-store')]})

        async def finish(payload):
            await send({'type': 'http.response.body',
                        'body': json.dumps(payload, ensure_ascii=False).encode() + b'\n'})

        match = WAIT_PATH.fullmatch(scope.get('path', ''))
        if not match:
            await start(404)
            return await finish({'status': 'error', 'error': 'Not found'})
        if scope.get('method') not in ('GET', 'POST'):
            await start(405)
            return await finish({'status': 'error', 'error': 'Use GET (curl URL)'})
        try:
            spec = store.claim(match[1], match[2])
        except WaitRejected as error:
            await start(error.status)
            return await finish({'status': 'error', 'error': str(error)})
        await start(200)
        last = [clock()]

        async def tick():
            if clock() - last[0] >= KEEPALIVE_SECONDS:
                last[0] = clock()
                await send({'type': 'http.response.body', 'body': b' ', 'more_body': True})
        try:
            outcome = await poll(telegram, spec, record, topic_of, spec['deadline'], tick, sleep, clock)
        except Exception as error:  # noqa: BLE001 - report instead of dropping the connection
            outcome = {'status': 'error', 'messages': [], 'error': str(error)[:300]}
        await finish(result_payload(spec, outcome))
    return app


def register_reply_wait_tools(mcp, telegram, checked_entity, record, topic_of, read, base_url):
    store = WaitStore(base_url)

    async def spec_for(chat_id, expected_chat, after_message_id, topic_id, sender_id, include_outgoing):
        async with telegram() as client:
            entity, chat = await checked_entity(client, chat_id, expected_chat)
            if after_message_id <= 0:
                newest = await client.get_messages(entity, limit=1)
                after_message_id = newest[0].id if newest else 0
        return {'chat_id': chat['chat_id'], 'topic_id': topic_id, 'sender_id': sender_id,
                'include_outgoing': include_outgoing, 'after_message_id': after_message_id}, chat

    @mcp.tool(annotations=read)
    async def begin_reply_wait(chat_id: int, expected_chat: str, after_message_id: int = 0,
                               timeout_minutes: int = 90, topic_id: int = 0, sender_id: int = 0,
                               include_outgoing: bool = False) -> dict:
        """Wait for someone's answer WITHOUT polling the chat yourself. Use whenever you expect a
        reply and would otherwise re-check the chat on a timer.
        Returns wait_command (curl). The VPS checks the chat every ~3 s with plain code (no model
        time); the command finishes within seconds of a new matching message, or at the deadline.
        How to run it depends on your environment:
        - it WAKES you when a background command finishes (Claude Code run_in_background): run it in
          the background and end your turn;
        - it does NOT (Codex and most other agents): run it as a normal foreground command and do not
          end your turn. You are blocked but spend nothing while it waits, and continue the moment it
          returns. Keep timeout_minutes below your command timeout (e.g. 20 min with a 25 min command
          timeout) and loop: act on messages, then start the next wait.
        Output is JSON: status message|timeout|error, the new messages, and last_message_id for the
        next wait.
        after_message_id: only messages newer than this (default: the newest message now).
        Incoming only unless include_outgoing; sender_id / topic_id narrow it further.
        The URL works once, needs no credentials, expires after timeout_minutes (1–360).
        A service restart ends the wait with a connection error: read the chat, then start a new one.
        No shell? Use wait_for_reply instead."""
        spec, chat = await spec_for(chat_id, expected_chat, after_message_id, topic_id, sender_id,
                                    include_outgoing)
        wait_id, url, deadline = store.create(spec, timeout_minutes)
        return {'wait_id': wait_id, 'chat': chat, 'after_message_id': spec['after_message_id'],
                'wait_url': url, 'expires_in_seconds': int(deadline - time.time()),
                'wait_command': f"curl -sS --max-time {timeout_minutes * 60 + 60} '{url}'",
                'how_to': ('If finishing background commands wakes you (Claude Code), run wait_command in the '
                           'background and end your turn. Otherwise (Codex and most agents) run it in the '
                           'foreground and keep your turn open: nothing is spent while it waits. Then act and '
                           'start the next wait from last_message_id.')}

    @mcp.tool(annotations=read)
    async def wait_for_reply(chat_id: int, expected_chat: str, after_message_id: int = 0,
                             seconds: int = 50, topic_id: int = 0, sender_id: int = 0,
                             include_outgoing: bool = False) -> dict:
        """Block up to `seconds` (1–55) until a new matching message arrives in the chat, checking
        every ~3 s on the VPS. For clients without a shell; with a shell prefer begin_reply_wait
        (background, up to 6 hours, frees you meanwhile). Pass last_message_id from the previous
        result as after_message_id when calling again."""
        if not 1 <= seconds <= MAX_TOOL_SECONDS:
            raise ValueError(f'seconds must be between 1 and {MAX_TOOL_SECONDS}')
        spec, chat = await spec_for(chat_id, expected_chat, after_message_id, topic_id, sender_id,
                                    include_outgoing)
        outcome = await poll(telegram, spec, record, topic_of, time.time() + seconds)
        return {**result_payload(spec, outcome), 'chat': chat}

    return begin_reply_wait, wait_for_reply, create_wait_app(store, telegram, record, topic_of)
