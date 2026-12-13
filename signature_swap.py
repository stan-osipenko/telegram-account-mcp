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
# Terminal Telegram edit errors: the swap can never succeed, so drop the entry.
DONE_ERRORS = ('MessageNotModified', 'MessageIdInvalid', 'MessageEditTimeExpired',
               'MessageDeleteForbidden', 'MessageAuthorRequired')


def swap_text(text: str, animated_id: str, static_id: str) -> str:
    """Return text with the animated custom-emoji id replaced by the static one, inside
    every <tg-emoji emoji-id="…"> tag only (visible characters are untouched)."""
    pattern = re.compile(r'(<tg-emoji\s+emoji-id=")' + re.escape(str(animated_id)) + r'(")')
    return pattern.sub(r'\g<1>' + str(static_id) + r'\g<2>', text)


def has_animated(text: str, animated_id: str) -> bool:
    return bool(re.search(r'<tg-emoji\s+emoji-id="' + re.escape(str(animated_id)) + r'"', text))


def queue_path(private: Path) -> Path:
    return private / QUEUE_NAME


def schedule(private: Path, chat_id: int, message_id: int, due_ts: float, html: str) -> None:
    """Append one pending swap. De-duplicated by (chat_id, message_id): a repeat replaces
    the earlier entry so a retried send does not enqueue the swap twice."""
    path = queue_path(private)
    entries = _read(path)
    entries = [e for e in entries if not (e['chat_id'] == chat_id and e['message_id'] == message_id)]
    entries.append({'chat_id': chat_id, 'message_id': message_id, 'due': due_ts, 'html': html})
    _write(path, entries)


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
            await client.edit_message(e['chat_id'], e['message_id'], e['html'], parse_mode='html')
            settled.append((e['chat_id'], e['message_id']))
        except Exception as error:  # noqa: BLE001 — a failed swap must not crash the worker
            if type(error).__name__ in DONE_ERRORS:
                settled.append((e['chat_id'], e['message_id']))
            else:
                e['tries'] = e.get('tries', 0) + 1
                (keep if e['tries'] < 10 else settled).append(e if e['tries'] < 10 else
                                                              (e['chat_id'], e['message_id']))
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
