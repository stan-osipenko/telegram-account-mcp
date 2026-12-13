"""Guard outgoing sends to configured "work chats" — opt-in, per instance.

Two mistakes this prevents when posting into real people's work chats:
  1. a top-level message/caption that lacks the owner's assistant signature marker
     (e.g. an assistant persona name), so unsigned or wrongly-branded messages are refused;
  2. an accidental duplicate — a near-identical message sent to the same chat again within a
     short window (e.g. two sessions both acting on one forwarded request).

Everything account-specific (which chats, the marker text, the window) lives in instance.json,
so this code stays generic and is INERT for any instance that does not configure both
`work_chats` and `required_signature`. Config keys (all optional, see instance.py DEFAULTS):
  work_chats: [chat_id, ...]            # chats the guard applies to; empty/None → guard off
  required_signature: "..."             # marker that must appear in the text/caption
  dedup_seconds: 600                    # near-identical repeat window (0 → dedup off)
  file_caption_exempt_chars: 80         # a file with a caption this short needs no marker

Replies (reply_to_message_id set) and short file captions are exempt from the marker check,
so continuations and plain attachments still go through. The dedup check is request_id-aware:
a retry that reuses its request_id is never treated as a duplicate.
"""
from __future__ import annotations

import re
import time

# (chat_id, normalized_body) -> (timestamp, request_id); recorded only on a real send.
_recent: dict[tuple[int, str], tuple[float, str]] = {}


def _norm(text: str | None) -> str:
    return re.sub(r'\s+', ' ', (text or '')).strip().lower()


def reset() -> None:
    """Clear the dedup memory (used by tests)."""
    _recent.clear()


def _marker(config: dict, chat_id: int) -> str | None:
    work = config.get('work_chats') or []
    marker = config.get('required_signature')
    if marker and work and chat_id in work:
        return marker
    return None


def _prune(now: float, window: float) -> None:
    for key, (ts, _) in list(_recent.items()):
        if now - ts > window:
            del _recent[key]


def check(config: dict, chat_id: int, text: str, request_id: str, *,
          is_file: bool = False, caption: str = '', has_reply: bool = False,
          now: float | None = None) -> None:
    """Raise ValueError if a send into a work chat is unsigned or a near-duplicate. No-op
    (returns None) when the guard is inert for this instance/chat. Does not record anything."""
    marker = _marker(config, chat_id)
    if not marker:
        return
    now = time.time() if now is None else now
    body = caption if is_file else text
    short = config.get('file_caption_exempt_chars', 80)
    exempt = has_reply or (is_file and len((caption or '').strip()) <= short)
    if not exempt and marker.lower() not in _norm(body):
        raise ValueError(
            f'Отправка в рабочий чат {chat_id} отклонена: в тексте нет подписи '
            f'«{marker}». Добавьте html-подпись ассистента в конец сообщения. '
            'Короткая подпись к файлу-вложению и ответ (reply_to) на сообщение '
            'разрешены без подписи.')
    window = config.get('dedup_seconds') or 0
    if window and _norm(body):
        _prune(now, window)
        prev = _recent.get((chat_id, _norm(body)))
        if prev and now - prev[0] <= window and prev[1] != request_id:
            mins = max(1, int(window // 60))
            raise ValueError(
                f'Похожее сообщение уже отправлено в чат {chat_id} менее {mins} мин назад — '
                'повтор отклонён (защита от дублей). Если это намеренно, измените текст '
                'или подождите; на ретрае используйте тот же request_id.')


def record(config: dict, chat_id: int, text: str, request_id: str, *,
           is_file: bool = False, caption: str = '', now: float | None = None) -> None:
    """Remember a successful send so a later near-identical one (different request_id) is caught."""
    if not _marker(config, chat_id):
        return
    if not (config.get('dedup_seconds') or 0):
        return
    body = caption if is_file else text
    if not _norm(body):
        return
    _recent[(chat_id, _norm(body))] = (time.time() if now is None else now, request_id)
