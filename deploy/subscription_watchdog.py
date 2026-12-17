#!/usr/bin/env python3
"""Alert when nobody listens to a wait subscription.

An agent's local watcher keeps reconnecting to its subscription URL (begin_subscription). If the
watcher's computer dies, the agent cannot notice; the server can. Subscriptions created with
alert_after_minutes are checked here: no client connected for that long → one alert from a bot to the
people configured for that instance, and one note when a client is back.

Run every 2 minutes (cron, as a user that can read the instances' private folders):
    subscription_watchdog.py /path/to/sub-watchdog.json
Config (private, outside the repo):
    {"bot_env": "/path/bot.env",                   # file with BOT_TOKEN=...
     "instances": [{"name": "Boris_VPS_tg",
                    "subscriptions": "/path/private/wait-subscriptions.json",
                    "notify": [111, 222]}]}           # Telegram user ids that have started the bot
State (what was already reported) is kept next to the config. Standard library only.
"""
import datetime as dt
import json
from pathlib import Path
import sys
import time
import urllib.parse
import urllib.request

SLACK_SECONDS = 120          # a connection may outlive its planned end by this much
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


def check(instances, state, now, load):
    """[(recipients, text)] to send; updates state {key: alerted_at}."""
    out = []
    for inst in instances:
        try:
            subs = load(inst['subscriptions'])
        except (OSError, ValueError):
            subs = {}
        for sub_id, sub in subs.items():
            limit = (sub.get('alert_after_minutes') or 0) * 60
            key = f"{inst['name']}:{sub_id}"
            if not limit or sub.get('deadline', 0) < now:
                state.pop(key, None)
                continue
            quiet = silence(sub, now)
            name = f"«{label(sub_id, sub)}» ({inst['name']})"
            if quiet >= limit and key not in state:
                state[key] = now
                out.append((inst['notify'],
                            f'⚠️ Подписку {name} никто не слушает {int(quiet // 60)} мин, с {clock(now - quiet)} МСК. '
                            'Похоже, остановился компьютер агента или его сторож: проверьте их.'))
            elif quiet == 0 and key in state:
                down = int((now - state.pop(key)) // 60)
                out.append((inst['notify'], f'✅ Подписка {name} снова слушается (тревога была {down} мин назад).'))
    for key in [k for k in state if not any(k.startswith(i['name'] + ':') for i in instances)]:
        del state[key]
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


def main(config_path):
    config_path = Path(config_path)
    config = json.loads(config_path.read_text())
    state_path = config_path.with_name(config_path.stem + '-state.json')
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    messages = check(config['instances'], state, time.time(), lambda p: json.loads(Path(p).read_text()))
    if messages:
        token = bot_token(config['bot_env'])
        for recipients, text in messages:
            for chat_id in recipients:
                send(token, chat_id, text)
    state_path.write_text(json.dumps(state))


if __name__ == '__main__':
    main(sys.argv[1])
