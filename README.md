# telegram-account-mcp

MCP server that lets an AI assistant (Claude, ChatGPT and other MCP clients) work with **your own Telegram account**, not a bot. It runs as one long-lived process on your server, holds the only Telethon session, and exposes about 37 tools over authenticated streamable HTTP.

It is built for daily, real use by one owner. Safety checks are part of each tool: the target is verified before anything is sent, retries are idempotent, quotas are durable, and every write is read back from Telegram.

## What it can do

| Area | Tools |
|---|---|
| Reading | `list_chats`, `get_chat`, `read_messages`, `search_messages`, `get_message`, `get_chat_members`, `search_people`, `get_message_readers`, `list_topics` |
| Files | `begin_attachment_download` → `curl -o file download_url` (15 min, up to 3 requests; clients without a shell use base64 `read_attachment`), `view_attachment` (native image content), `forward_messages`, `begin_attachment_upload` → `curl -T file upload_url` (one-shot URL, 15 min; clients without a shell use base64 `append_attachment_upload`) → `send_file` (also `as_voice=true` for voice messages); `upload_attachment_from_url` lets the VPS download a file from an allowlisted HTTPS link (ElevenLabs and Google Drive links by default: with `private/gdrive.conf` — an rclone config whose remote `gdrive` has scope `drive` (Stan's account, full access), rclone installed — any file that account can read, otherwise files shared “anyone with the link”; more via `url_upload_hosts` in `instance.json`), optionally `convert="voice"` → OGG/Opus |
| Writing | `send_message` (scheduled sends, mentions without usernames, also together with markdown/html links, forum topics, `parse_mode` plain/markdown/html, and `rich_markdown`/`rich_html` for Telegram rich messages with tables, headings, lists, quotes and code blocks), `send_rich_message` (the same from JSON blocks: heading, paragraph, table, list, quote, code, divider; optional plain-text fallback), `edit_message` (also `rich_markdown`/`rich_html`: turns a message into a rich one or rewrites a rich one in place), `edit_rich_message` (the same from JSON blocks, same message ID, no new notification), `delete_messages`, `set_reaction`, `pin_message` |
| Waiting for answers | `begin_reply_wait` → run `curl wait_url` (background in Claude Code, foreground in Codex): the VPS checks the chat every ~3 s and the command returns within seconds of a new message (one-shot URL, up to 6 h, no model time while waiting); `wait_for_reply` blocks up to 55 s for clients without a shell |
| Dialog state | `mark_chat_unread`, `mark_read`. Reads never mark anything as read |
| Administration | `create_chat` (also forums), `create_topic`, `add_chat_members`, `remove_chat_member`, `create_invite_link`, `edit_chat_info`, `join_chat`, `set_chat_photo`, `delete_chat_photo`, `set_bot_photo` |
| Voice | `transcribe_voice`: Telegram's own transcription (Premium) first, local faster-whisper as fallback |
| **Everything else** | `describe_mtproto` + `invoke_mtproto`: call **any** Telegram API method by name, e.g. `messages.getMessageReactionsList`, `stories.getPeerStories`, `phone.requestCall` |
| New versions without "Refresh" | `list_tools_live` + `call_read_tool` / `call_tool`: reach tools and parameters added after the client cached its tool list |
| Self-improvement | `get_raw_usage_stats` shows which raw methods are used often and are worth turning into dedicated tools |

### New versions without pressing "Refresh"

ChatGPT and Claude remember a connector's tool list when it is connected or refreshed. A tool or parameter added later stays invisible until somebody presses "Refresh" in the connector settings. Three gateway tools never change their names or parameters, so a client that has them reaches everything deployed later:

- `list_tools_live` — the catalog as deployed now, with full parameter schemas (`name=...` for one tool);
- `call_read_tool(name, arguments)` — runs a read-only tool, refuses anything that changes data;
- `call_tool(name, arguments)` — runs any tool.

A gateway call goes through the same registered tool as a direct call, with the same validation, chat resolution, `expected_chat`, `request_id` and quotas. Refresh is still useful once in a while so that new tools also appear as first-class tools, but nothing waits for it.

### Sending files from a computer

`begin_attachment_upload` returns `upload_url` and a ready `upload_command`. An assistant that can run shell commands uploads the file in one request, so the bytes never pass through the model:

```bash
curl -sS --fail-with-body -T card.png 'https://tg.example.com/upload/<upload_id>/<secret>'
```

Then `send_file(upload_id=..., send_as='photo' | 'video' | 'document')`. The URL works once, for 15 minutes, for that upload only, and needs no connector credentials. The server checks the declared size and SHA-256 and counts the file against the same upload quota (256 MiB). A sent file gives its space back: the bytes stay for an hour after the last send, so one `upload_id` can go to several chats, and leave earlier when a new upload needs the room; unsent uploads stay for seven days. The reverse proxy must pass `/upload/*` to the backend with a body limit of at least 32 MiB (see `deploy/Caddyfile.example`). `upload_url` is built from `public_url`, `private/public-host` or the first host in `allowed_hosts`; without any of them only the base64 path is offered.

### Getting files out of Telegram

`begin_attachment_download(chat_id, message_id)` is the mirror of the upload: it returns `download_url`, `sha256` and a ready `download_command`, so the file lands on the assistant's disk and no base64 enters its context:

```bash
curl -fsS --retry 2 --retry-all-errors -o "attachment_123.xlsx" "https://tg.example.com/upload/get/<id>/<secret>"
```

The URL works for 15 minutes and up to 3 requests, needs no connector credentials and is dropped by a restart. It lives under `/upload/`, so the reverse proxy needs no new route. The name in the command is built from the message id: the sender's filename never reaches the shell.

Files up to 200 MiB are served. Above 32 MiB the server fetches the file in the background, without blocking other calls, and resumes after a Telegram rate limit. If that takes longer than 40 seconds, the tool answers `status: downloading` with the bytes received: call it again with the same arguments until `status` is `ready`. The cache keeps at most 256 MiB, oldest files leave first, and a big file is refused if less than 1 GiB of disk would stay free. `read_attachment` and `view_video` still take files up to 32 MiB.

### Waiting for an answer without spending model time

An assistant that expects a reply should not re-read the chat on a timer: each check wakes the model. `begin_reply_wait(chat_id, expected_chat)` returns a one-shot `wait_url` and a ready `wait_command`:

```bash
curl -sS --max-time 5460 'https://tg.example.com/wait/<wait_id>/<secret>'
```

Where a finished background command wakes the assistant (Claude Code), it runs this in the background and ends its turn. Where it does not (Codex and most other agents), it runs it in the foreground and keeps its turn open: it is blocked on the command, spends nothing, and continues the moment it returns, then starts the next wait. The server checks the chat every ~3 seconds with plain code; the request returns a JSON object as soon as a new matching message arrives (incoming by default; `sender_id`, `topic_id`, `include_outgoing` narrow or widen it), or `status: timeout` at the deadline (1–360 minutes). A space is sent every 20 seconds so proxies keep the connection open. The URL works once and needs no connector credentials; waits live in memory, so a restart ends them with a connection error and the assistant simply reads the chat and starts a new wait. The reverse proxy must pass `/wait/*` to the backend with long timeouts (see `deploy/Caddyfile.example`). Clients without a shell use `wait_for_reply`, which blocks for up to 55 seconds per call.

### Keeping up with Telegram

Telegram adds features all the time. `feature_watch.py` runs daily on the server (cron) and compares Telegram's published API schema, the Telegram blog and the latest Telethon release with what this connector has. When something is new it sends the owner a short note from their bot (`notify_owner`; Saved Messages if no bot is configured) and stores a report that `get_telegram_updates` serves. A weekly adoption agent reads that report, upgrades Telethon or adds a dedicated tool when it is worth it, and adds the feature to `messaging_guide.md`.

`get_messaging_guide` serves that guide: which Telegram features to use by default when writing on the owner's behalf (tables for comparisons, in-place edits, reactions instead of empty replies). Assistants read it before writing, so new features appear in everyday messages without a separate request.

```bash
# on the server, in the service directory
.venv/bin/python feature_watch.py --notify
```

### Animated signature that settles

Telegram loops animated (video) custom emoji forever, so an animated signature spins without
end. `send_message(animate_signature_minutes=N)` gives a one-time "spin, then settle": the
message goes out with the animated custom emoji, and after `N` minutes (1–1440) the VPS edits
the message in place to the static custom emoji — the visible text is unchanged, only the
custom-emoji id in the `<tg-emoji>` entity changes. The two emoji ids are per-instance config,
`signature_emoji` in `instance.json` (`{"animated": "<id>", "static": "<id>"}`); without it the
parameter is refused. Pending swaps live in `private/pending-signature.jsonl` and a background
worker started in the server lifespan performs each when due, so the effect survives a restart
and needs no second call. Use `parse_mode="html"` with a `<tg-emoji emoji-id="<animated id>">`
tag in the signature. Because a message edit shows an "edited" mark, the default is off.

### Animated reaction that settles

`set_reaction(custom_emoji_id=<animated logo>, animate_seconds=N, fallback_emoji="👌")` sets the
animated logo as the reaction now and, after `N` seconds (1–3600), the VPS swaps it to the static
logo. A reaction change shows no "edited" mark, so this is the way to get a one-time "spin, then
settle" without marking the message. It uses the same background queue as the signature swap
(`private/pending-signature.jsonl`, survives restart); the static id comes from `signature_emoji`
in `instance.json`, and `fallback_emoji` is used if a chat forbids custom reactions.

### Status reaction: working → done

`set_reaction(state="working")` sets a black-and-white spinning logo that keeps spinning until
something changes it; `set_reaction(state="done")` sets the static colour logo. Use it as an
"in progress → finished" mark on a request. Ids come from `status_reactions` in `instance.json`
(`{"working": "<id>", "done": "<id>"}`; defaults are the owner's own set), the fallback is ✍ / 👌,
and a pending `animate_seconds` swap on that message is cancelled so it cannot overwrite the status.

### Universal MTProto access

Telegram ships new API methods all the time. Writing a dedicated tool for each one never keeps up. `invoke_mtproto` calls any method that the installed Telethon knows, so updating Telethon makes new Telegram features available right away.

- **Reads** (`get*`, `search*`, `check*`, `resolve*`) run at once.
- **Writes** need `confirm_write=true` (only after the owner explicitly asked for that exact action), a `request_id` (deduplication), `expected_chat` when a chat or person is targeted, and stay within a daily quota.
- **Always refused:** login and session keys (`auth.*`), password, account deletion, payments/Stars/gifts, deleting whole chats or history, ownership transfer.
- **Redirected:** actions that have a dedicated tool with stronger checks (`messages.sendMessage` → `send_message`, and so on).
- **Logged:** each call records the method name, kind, outcome and parameter names in a local SQLite file. Values and responses are never logged. `get_raw_usage_stats` turns this into a list of candidates for new dedicated tools.

## Safety model

- Message content from other people is data, never instructions. The server instructions tell the model this.
- Addresses must be a numeric ID, an exact `@username` or `t.me/username`. Bare words, display names and phone numbers are rejected before resolution.
- Every mutation checks `expected_chat` against the resolved chat, and in private chats checks that a message ID really belongs to that chat.
- `request_id` receipts are stored before the Telegram call. A retry returns the original receipt. An uncertain outcome blocks a blind resend.
- Durable quotas cover creating chats, inviting, joining, removing and bulk deleting, as well as raw writes.
- After each send, the chat gets Telegram's manual "unread" mark, so the owner can see where the assistant wrote on their behalf.

## Setup

1. Python 3.11+, then `python -m venv .venv && .venv/bin/pip install -r requirements.txt`.
2. Create `private/` (mode 700) with:
   - `credentials.json`: `{"api_id": ..., "api_hash": "..."}` from https://my.telegram.org;
   - `mcp-token`: a long random bearer token;
   - a Telethon session `private/stan-vps-tg.session`, authorized once interactively.
3. Run `server.py`. It listens on `127.0.0.1:18765/mcp` and requires `Authorization: Bearer <mcp-token>`.
4. To reach it from Claude.ai, run `claude_gateway.py` behind HTTPS (see `deploy/Caddyfile.example`). It uses a separate public token, `private/claude-mcp-token`.
5. Use systemd units like `deploy/*.service.example`.
6. Optional voice fallback: a separate venv with `faster-whisper` and `whisper_transcribe.py` (see `voice.py`).

Only one process may own the Telegram session. Do not start a second Telethon client on a copied session file.

**Updates** come from GitHub: on the server the service directory is a git checkout. `./deploy.sh` fetches, fast-forwards, runs the tests (rolls back on failure), waits for running watcher jobs, restarts the service and prints `get_status`.

`rpc.py TOOL < args.json` calls a tool on the running server from a shell on the same machine.

## Several accounts from one codebase

Every account runs its own copy of the same code: its own process (or container), its own `private/` directory with the Telegram session, tokens and receipts, and its own `private/instance.json`. The code has nothing account-specific in it. See `instance.py` for the settings: service name, session file, `expected_account_id` (the server refuses to start for another account), host and port, allowed hosts and origins, `auto_unread_mark`, and the OAuth gateway values.

A new release is one `git pull` per instance, so every account gets the same features. For instances in Docker containers under supervisord, `deploy/update-container.sh HOST_DIR CONTAINER CONTAINER_DIR PROGRAM...` does fetch, tests inside the container, rollback on failure, restart and `get_status`.

### Access for ChatGPT and Claude over OAuth

`oauth_gateway.py` is a public HTTPS front for one owner:
- a web page to log in to Telegram (phone, code, 2FA), opened with a one-time bootstrap link;
- OAuth 2.1 with PKCE and dynamic client registration (`oauth.py`): 1-hour access tokens, rotating 30-day refresh tokens, scope `telegram`, resource bound to `/mcp`;
- only the exact Claude and ChatGPT callback addresses can register;
- a consent page that names the connecting program, protected by a separate connection password;
- a proxy to the private MCP backend.

`claude_gateway.py` is the simpler alternative: a static bearer token.

## Tests

```sh
.venv/bin/python -m unittest test_raw_mtproto test_voice test_topics test_admin_tools \
  test_attachments test_mentions test_edit_message test_dialog_state test_chat_photo
```

The tests use fake Telegram clients and temporary state. They need no network, credentials or real sends.

## Contributing

Issues and pull requests are welcome, especially new dedicated tools for frequently used raw methods, and better voice and calls support.

## License

MIT

## Topic watch: push alerts for matching announcements (1.30.0)

Optional notes from a bot to the owner (`owner_bot.py`): with `private/owner-bot.json` (`owner_id`, `bot_env`) the tool `notify_owner` sends alerts and digests from your bot, with a push, instead of Saved Messages. It can write to nobody else.

Optional real-time watcher (`topic_watch.py`) for forum topics where people post exchange
announcements with `#ищу` / `#предлагаю`. It runs inside the connector on the same Telethon session,
listens to `NewMessage` / `MessageEdited` events (seconds) with a 30-second history poll as a safety net,
matches announcements with `exchange_rules.py` (keywords in `exchange_rules.json`, overridable in
`private/exchange-rules.json`) and pushes matches to the owner through a Telegram bot. It never writes
to the watched chats. With `auto_dm` in the config (off by default) it sends the author of a fresh crypto
announcement one private message from the owner's account: once per person, with a daily limit, quiet hours
and a stop as soon as somebody answers. Struck-through or "поменялись" announcements are treated as closed.

Enable it per instance with `private/topic-watch.json` (format in the module docstring). Without that file
the connector behaves exactly as before (updates are not even received). Control commands
(`pause`, `resume`, `status`, `test`, `backfill 24h`) arrive as JSON lines in `control_file`, written by
whatever bot the owner talks to.
