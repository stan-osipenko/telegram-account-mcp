"""Delayed signature-emoji swap.

Telegram loops animated (video) custom emoji forever. To get a one-time «жух, встал»
effect, a message is sent with the animated custom emoji in its signature and, after a
delay, the VPS edits the message in place to the static custom emoji — the visible text is
unchanged, only the custom-emoji id in the <tg-emoji> entity changes.

The connector stores pending swaps in private/pending-signature.jsonl (one JSON object per
line) and a background worker, started in the server lifespan, performs each swap when due.
The queue survives restarts: the worker re-reads the file every tick. The animated/static
emoji ids are per-instance config (instance.json `signature_emoji`), so the code stays generic.
"""
import asyncio
import json
import re
import time
from pathlib import Path

QUEUE_NAME = 'pending-signature.jsonl'
TICK_SECONDS = 20
MAX_TRIES = 10
# Terminal Telegram errors: the swap can never succeed, so drop the entry. Matched as a
# substring of the exception class name, so both the bare form and Telethon's "…Error" match.
DONE_ERRORS = ('MessageNotModified', 'MessageIdInvalid', 'MessageEditTimeExpired',
               'MessageDeleteForbidden', 'MessageAuthorRequired', 'MessageEmpty',
               'ReactionInvalid', 'DocumentInvalid', 'ChatAdminRequired', 'ReactionsTooMany')


def swap_text(text: str, animated_id: str, static_id: str) -> str:
    """Return text with the animated custom-emoji id replaced by the static one, inside
    every <tg-emoji emoji-id="…"> tag only (visible characters are untouched)."""
    pattern = re.compile(r'(<tg-emoji\s+emoji-id=")' + re.escape(str(animated_id)) + r'(")')
    return pattern.sub(r'\g<1>' + str(static_id) + r'\g<2>', text)


def has_animated(text: str, animated_id: str) -> bool:
    return bool(re.search(r'<tg-emoji\s+emoji-id="' + re.escape(str(animated_id)) + r'"', text))


def queue_path(private: Path) -> Path:
    return private / QUEUE_NAME


def _enqueue(private: Path, entry: dict) -> None:
    """Append one pending swap, de-duplicated by (chat_id, message_id, op): a repeat replaces
    the earlier entry so a retry does not enqueue the same swap twice."""
    path = queue_path(private)
    key = (entry['chat_id'], entry['message_id'], entry.get('op', 'edit'))
    entries = [e for e in _read(path)
               if (e['chat_id'], e['message_id'], e.get('op', 'edit')) != key]
    entries.append(entry)
    _write(path, entries)


def schedule(private: Path, chat_id: int, message_id: int, due_ts: float, html: str) -> None:
    """Schedule an in-place message edit (signature emoji swap) to run at due_ts."""
    _enqueue(private, {'op': 'edit', 'chat_id': chat_id, 'message_id': message_id,
                       'due': due_ts, 'html': html})


def schedule_reaction(private: Path, chat_id: int, message_id: int, due_ts: float,
                      static_id: str, fallback: str | None = None) -> None:
    """Schedule swapping our own reaction on a message to the static custom emoji at due_ts.
    If Telegram refuses the custom reaction then, fall back to the plain `fallback` emoji."""
    _enqueue(private, {'op': 'reaction', 'chat_id': chat_id, 'message_id': message_id,
                       'due': due_ts, 'static_id': str(static_id), 'fallback': fallback})


def cancel_reaction(private: Path, chat_id: int, message_ids) -> int:
    """Drop pending reaction swaps for these messages (a later explicit status wins). Returns count."""
    path = queue_path(private)
    ids = set(message_ids)
    entries = _read(path)
    keep = [e for e in entries if not (e.get('op') == 'reaction' and e['chat_id'] == chat_id
                                       and e['message_id'] in ids)]
    if len(keep) != len(entries):
        _write(path, keep)
    return len(entries) - len(keep)


def _read(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _write(path: Path, entries: list) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in entries))
    tmp.replace(path)


async def _apply(client, e: dict) -> None:
    """Perform one due swap: edit the message, or swap our reaction to the static emoji."""
    if e.get('op', 'edit') == 'reaction':
        from telethon import functions, types, errors
        peer = await client.get_input_entity(e['chat_id'])
        reaction = [types.ReactionCustomEmoji(document_id=int(e['static_id']))]
        try:
            await client(functions.messages.SendReactionRequest(peer=peer, msg_id=e['message_id'],
                                                                reaction=reaction))
        except (errors.DocumentInvalidError, errors.ReactionInvalidError):
            if e.get('fallback'):
                await client(functions.messages.SendReactionRequest(
                    peer=peer, msg_id=e['message_id'],
                    reaction=[types.ReactionEmoji(emoticon=e['fallback'])]))
            # no fallback: nothing we can do — treat as done by raising a terminal-named error
            else:
                raise
    else:
        await client.edit_message(e['chat_id'], e['message_id'], e['html'], parse_mode='html')


def _terminal(name: str) -> bool:
    return any(d in name for d in DONE_ERRORS)


async def run_due(client, private: Path, now: float | None = None) -> list:
    """Perform every swap whose time has come. Returns the list of (chat_id, message_id)
    swapped or dropped this tick. Entries not yet due stay in the queue."""
    now = time.time() if now is None else now
    path = queue_path(private)
    entries = _read(path)
    if not entries:
        return []
    keep, settled = [], []
    for e in entries:
        if e['due'] > now:
            keep.append(e)
            continue
        try:
            await _apply(client, e)
            settled.append((e['chat_id'], e['message_id']))
        except Exception as error:  # noqa: BLE001 — a failed swap must not crash the worker
            e['tries'] = e.get('tries', 0) + 1
            if _terminal(type(error).__name__) or e['tries'] >= MAX_TRIES:
                settled.append((e['chat_id'], e['message_id']))
            else:
                keep.append(e)
    _write(path, keep)
    return settled


async def worker(client, private: Path, interval: int = TICK_SECONDS):
    """Background loop: process due swaps forever. Cancelled on server shutdown."""
    while True:
        try:
            await run_due(client, private)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — never let the worker die
            pass
        await asyncio.sleep(interval)
