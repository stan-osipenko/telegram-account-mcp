#!/usr/bin/env python3
"""Alert when nobody listens to a wait subscription.

An agent's local watcher keeps reconnecting to its subscription URL (begin_subscription). If the
watcher's computer dies, the agent cannot notice; the server can. Subscriptions created with
alert_after_minutes are checked here: no client connected for that long → one alert from a bot to the
people configured for that instance, and one note when a client is back. Every connection renews a
subscription; one left unused is reported a day before it expires and when it is gone (expired or lost,
but not when it was cancelled or replaced: the server leaves a mark {"kind": "ended"} for that).

Run every 2 minutes (cron, as a user that can read the instances' private folders):
    subscription_watchdog.py /path/to/sub-watchdog.json
Config (private, outside the repo):
    {"bot_env": "/path/bot.env",                   # file with BOT_TOKEN=...
     "instances": [{"name": "Boris_VPS_tg",
                    "subscriptions": "/path/private/wait-subscriptions.json",
                    "notify": [111, 222]}]}           # Telegram user ids that have started the bot
An entry of "notify" may also be a chat (a forum topic, a group the bot is not in). It is posted silently
by a connector instance on this host, from that instance's account:
    {"chat_id": -100123, "expected_chat": "Agents", "topic_id": 12,
     "service": "/path/to/instance", "signature": "VPS check"}
If that connector is down, the message waits in the state file and is retried for a day.
State (what was already reported, which subscriptions exist) is kept next to the config. Standard library only.
"""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.parse
import urllib.request

RETRY_SECONDS = 86400       # how long an undelivered chat message is retried
SLACK_SECONDS = 120          # a connection may outlive its planned end by this much
WARN_SECONDS = 86400         # an unused subscription is reported this long before it expires
MOSCOW = dt.timezone(dt.timedelta(hours=3))


def silence(sub, now):
    """Seconds without a listening client, or 0 while one is connected."""
    if sub.get('connected') and now <= sub.get('connected_until', 0) + SLACK_SECONDS:
        return 0
    seen = sub.get('seen') or sub.get('created') or now
    if sub.get('connected'):                 # crashed mid-connection: silent since the planned end
        seen = max(seen, sub.get('connected_until', 0))
    return max(0, now - seen)


def label(sub_id, sub):
    return sub.get('replace_key') or sub_id[:8]


def clock(ts):
    return dt.datetime.fromtimestamp(ts, MOSCOW).strftime('%d.%m %H:%M')


def check(instances, state, now, load, known=None):
    """[(recipients, text)] to send; updates state {key: alerted_at} and known {key: last seen facts}."""
    out, known = [], {} if known is None else known
    for inst in instances:
        prefix = inst['name'] + ':'
        try:
            subs = load(inst['subscriptions'])
        except FileNotFoundError:
            subs = {}
        except (OSError, ValueError) as error:       # unreadable is not "gone": look again next time
            print(f"{inst['name']}: {type(error).__name__}", file=sys.stderr)
            continue
        ended = {prefix + i for i, s in subs.items() if s.get('kind') == 'ended'}
        live = {}
        for sub_id, sub in subs.items():
            key, quiet = prefix + sub_id, silence(sub, now)
            if key in ended or (sub.get('deadline', 0) < now and quiet):
                continue
            live[key] = sub
            limit = (sub.get('alert_after_minutes') or 0) * 60
            if not limit:
                state.pop(key, None)
                known.pop(key, None)
                continue
            name = f"«{label(sub_id, sub)}» ({inst['name']})"
            if quiet >= limit and key not in state:
                state[key] = now
                out.append((inst['notify'],
                            f'⚠️ Подписку {name} никто не слушает {int(quiet // 60)} мин, с {clock(now - quiet)} МСК. '
                            'Похоже, остановился компьютер агента или его сторож: проверьте их.'))
            elif quiet == 0 and key in state:
                down = int((now - state.pop(key)) // 60)
                out.append((inst['notify'], f'✅ Подписка {name} снова слушается (тревога была {down} мин назад).'))
            ttl = sub.get('ttl') or sub['deadline'] - sub.get('created', now)
            soon = quiet > 0 and sub['deadline'] - now < min(WARN_SECONDS, ttl / 4)
            if soon and not known.get(key, {}).get('warned'):
                out.append((inst['notify'],
                            f"⚠️ Подписка {name} истечёт {clock(sub['deadline'])} МСК: к ней никто не подключается. "
                            'Если она нужна, запустите сторож агента: подключение продлит срок.'))
            known[key] = {'name': name, 'replace_key': sub.get('replace_key'), 'deadline': sub['deadline'],
                          'warned': soon}
        names = {s.get('replace_key') for s in live.values()} - {None, ''}
        for key in [k for k in known if k.startswith(prefix) and k not in live]:
            gone = known.pop(key)
            state.pop(key, None)
            if key in ended or gone['replace_key'] in names:       # cancelled or replaced on purpose
                continue
            why = (f"истекла {clock(gone['deadline'])} МСК" if gone['deadline'] < now else
                   'пропала с сервера, хотя её не отменяли')
            out.append((inst['notify'], f"⚠️ Подписка {gone['name']} {why}. Сообщения по ней больше не приходят: "
                                        'агенту нужно создать новую и перезапустить сторож.'))
    for kept in (state, known):
        for key in [k for k in kept if not any(k.startswith(i['name'] + ':') for i in instances)]:
            del kept[key]
    return out


def bot_token(path):
    for line in Path(path).read_text().splitlines():
        if line.startswith('BOT_TOKEN='):
            return line.split('=', 1)[1].strip()
    raise SystemExit('BOT_TOKEN not found')


def send(token, chat_id, text):
    data = urllib.parse.urlencode({'chat_id': chat_id, 'text': text}).encode()
    try:
        with urllib.request.urlopen(f'https://api.telegram.org/bot{token}/sendMessage', data, timeout=30) as reply:
            return json.load(reply).get('ok', False)
    except Exception as error:  # noqa: BLE001 - never print the URL: it contains the token
        print(f'send to {chat_id} failed: {type(error).__name__}', file=sys.stderr)
        return False


def send_to_chat(target, text, created, run=subprocess.run):
    """Post through the instance's rpc.py. The same request_id on a retry never posts twice."""
    if target.get('signature'):
        text = f"{text}\n\n{target['signature']}"
    seed = f"{target['chat_id']}:{target.get('topic_id', 0)}:{created}:{text}"
    arguments = {'chat_id': target['chat_id'], 'expected_chat': target['expected_chat'], 'text': text,
                 'topic_id': target.get('topic_id', 0), 'silent': True,
                 'request_id': 'sub-watchdog-' + hashlib.sha256(seed.encode()).hexdigest()[:24]}
    try:
        done = run([f"{target['service']}/.venv/bin/python", 'rpc.py', 'send_message'], cwd=target['service'],
                   input=json.dumps(arguments), capture_output=True, text=True, timeout=90,
                   env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        if done.returncode == 0:
            return True
        print(f"send to chat {target['chat_id']} failed: {done.stdout[-300:]}", file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"send to chat {target['chat_id']} failed: {type(error).__name__}", file=sys.stderr)
    return False


def deliver(messages, pending, now, to_person, to_chat):
    """Send everything; return the chat messages that still have to be delivered."""
    queue = [p for p in pending if now - p['created'] < RETRY_SECONDS]
    for recipients, text in messages:
        for target in recipients:
            if isinstance(target, dict):
                queue.append({'target': target, 'text': text, 'created': now})
            else:
                to_person(target, text)
    return [p for p in queue if not to_chat(p['target'], p['text'], p['created'])]


def main(config_path):
    config_path = Path(config_path)
    config = json.loads(config_path.read_text())
    state_path = config_path.with_name(config_path.stem + '-state.json')
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    pending, known = state.pop('_pending', []), state.pop('_known', {})
    now = time.time()
    messages = check(config['instances'], state, now, lambda p: json.loads(Path(p).read_text()), known)
    if messages or pending:
        token = bot_token(config['bot_env'])
        left = deliver(messages, pending, now, lambda who, text: send(token, who, text), send_to_chat)
        if left:
            state['_pending'] = left
    if known:
        state['_known'] = known
    state_path.write_text(json.dumps(state))


if __name__ == '__main__':
    main(sys.argv[1])
