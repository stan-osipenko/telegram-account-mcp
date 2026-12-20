"""notify_owner: a message to the account owner from a bot instead of Saved Messages.

Saved Messages give no push and look like the owner's own notes; a bot message does both right.
The recipient is fixed by the private config, so the tool cannot write to anybody else. It exists
only on instances with private/owner-bot.json (or topic-watch.json, which names the same bot):
{"owner_id": 123, "bot_env": "/path/to/bot.env"}      # file with BOT_TOKEN=..., or "bot_token"
The token never leaves this module: errors carry the Bot API description only.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx

logging.getLogger('httpx').setLevel(logging.WARNING)  # its INFO lines contain the URL, and the URL contains the token

CONFIG_NAMES = ('owner-bot.json', 'topic-watch.json')
TEXT_LIMIT, CAPTION_LIMIT = 4096, 1024


def config(private: Path) -> dict | None:
    for name in CONFIG_NAMES:
        if (Path(private) / name).exists():
            cfg = json.loads((Path(private) / name).read_text())
            if cfg.get('owner_id') and (cfg.get('bot_token') or cfg.get('bot_env')):
                return cfg
    return None


def token(cfg: dict) -> str:
    if cfg.get('bot_token'):
        return cfg['bot_token']
    for line in Path(cfg['bot_env']).read_text().splitlines():
        if line.startswith('BOT_TOKEN='):
            return line.split('=', 1)[1].strip()
    raise RuntimeError('BOT_TOKEN not found')


async def bot_call(cfg: dict, method: str, data: dict, files: dict | None = None, transport=None) -> dict:
    async with httpx.AsyncClient(timeout=120 if files else 30, transport=transport) as http:
        try:
            reply = await http.post(f'https://api.telegram.org/bot{token(cfg)}/{method}', data=data, files=files)
            body = reply.json()
        except (httpx.HTTPError, ValueError) as error:
            raise RuntimeError(f'Bot API did not answer ({type(error).__name__}); the message may have been '
                               'sent, check the bot chat before retrying') from None
    if not body.get('ok'):
        raise ValueError(f"Telegram refused: {body.get('description')}. Nothing was sent; fix it and use a new request_id")
    return body['result']


def register_owner_bot_tool(mcp, private, store, mutate_once, write, transport=None):
    cfg = config(private)
    if not cfg:
        return None

    @mcp.tool(annotations=write)
    async def notify_owner(text: str, request_id: str, parse_mode: str = 'html', silent: bool = False,
                           upload_id: str = '') -> dict:
        """Write to the OWNER of this account from their assistant bot, with a push: alerts, digests,
        reports. Use it instead of Saved Messages. The recipient is fixed; nobody else can be reached.
        parse_mode: 'html' (Telegram HTML: b, i, u, s, a, code, pre, blockquote; escape & < > in quoted
        text) or 'plain'. Up to 4096 characters; split longer texts yourself at a paragraph.
        upload_id (from begin_attachment_upload) sends that file with text as its caption, up to 1024
        characters; JPEG and PNG go as photos. silent=true sends without sound."""
        mode = (parse_mode or 'html').lower()
        if mode not in ('html', 'plain'):
            raise ValueError("parse_mode must be 'html' or 'plain'")
        limit = CAPTION_LIMIT if upload_id else TEXT_LIMIT
        if not upload_id and not text.strip():
            raise ValueError('text is empty')
        if len(text) > limit + (2000 if mode == 'html' else 0):  # tags do not count; Telegram has the last word
            raise ValueError(f'At most {limit} characters; split the text')
        data = {'chat_id': str(cfg['owner_id']), 'disable_notification': json.dumps(bool(silent))}
        if mode == 'html':
            data['parse_mode'] = 'HTML'
        path, meta = store.for_send(upload_id) if upload_id else (None, None)

        async def send():
            if path:
                photo = meta['mime_type'] in ('image/jpeg', 'image/png')
                kind, method = ('photo', 'sendPhoto') if photo else ('document', 'sendDocument')
                with open(path, 'rb') as source:
                    sent = await bot_call(cfg, method, {**data, 'caption': text},
                                          {kind: (meta['filename'], source, meta['mime_type'])}, transport)
            else:
                sent = await bot_call(cfg, 'sendMessage', {
                    **data, 'text': text, 'link_preview_options': '{"is_disabled": true}'}, None, transport)
            return {'sent': True, 'from_bot': (sent.get('from') or {}).get('username'),
                    'bot_message_id': sent['message_id'], 'text': sent.get('text') or sent.get('caption') or ''}
        payload = ['notify_owner', text, mode, bool(silent), upload_id]
        if upload_id:
            return await store.deliver(upload_id, mutate_once, request_id, payload, send)
        return await mutate_once(request_id, payload, send)

    return notify_owner
