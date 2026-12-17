# How to write in Telegram on the owner's behalf

Any assistant that sends messages through this connector reads this guide (tool `get_messaging_guide`).
It says which Telegram features to use by default, so new features show up in everyday messages
without the owner asking for each one. The weekly adoption agent adds new features to the log at the end.

These are defaults for messages the owner already asked for. A format never authorizes a message:
whom to write, what to say and when still come only from the owner.

## Defaults

- **Match the chat.** Short, informal chats get short plain messages. Do not turn a one-line reply into a report.
- **Tables for comparisons and numbers.** Two or more items compared on two or more attributes, money by line, schedules, statuses: send a rich message with a table (`send_rich_message`, or `send_message` with `parse_mode='rich_markdown'`).
- **Headings and lists for long answers.** A summary, a report or instructions with several steps: rich message with a heading, short paragraphs and a list or numbered list.
- **Corrections in place.** Fix a mistake in an own message with `edit_message` / `edit_rich_message` instead of deleting and resending. Rich messages are edited in place too.
- **One current version of a file in a chat.** After sending an updated version of a file (a document, table, image or other attachment), delete the earlier versions of the same file that the owner sent to that chat: `delete_messages` with `revoke=true` and a `request_id`. Delete only the owner's own messages, never other people's. The old versions are kept outside Telegram (locally, in the cloud or in a repository), so nothing is lost. (Owner's rule since 2026-11-30.)
- **References to other messages: a link, a date and an author, never a bare number.** When a message points to a message in another chat, give a clickable link labelled with what it is, when and who: `[фото Руслана 03.12 в 10:51](https://t.me/c/1234567890/45)`. Take the link from the `link` field of `read_messages` / `get_message` (supergroups and channels: `t.me/c/<id without -100>/<message_id>`, public ones `t.me/<username>/<message_id>`), the author from `sender_name`, the time from `date` in the owner's time zone. Private chats and basic groups have no message links: write the date, time and author instead («сообщение Руслана 03.12 в 10:51»). Mentions and links can go in one message: `parse_mode='markdown'` with `mentions` whose ranges count in the visible text. (Owner's rule since 2026-12-03.)
- **One question, one message.** Several questions to a person go as several messages, one question in each, so they can reply to each message separately. Applies to private chats and groups, and to reminders and follow-ups too.
  - Each message makes sense on its own: the object, what exactly is asked, the file or link it is about. If questions are numbered, keep the number in its message. No separate "I have 5 questions" message.
  - Answer options for one question ("recalculate or keep?") stay in that question's message.
  - Send the first one normally and the rest with `silent=true`, so the person gets one notification sound, not five.
  - Ask only what is needed now, most important first; hold the rest until there are answers.
  - Reminder: do not resend the whole list. Reply to the original message of each question that is still open.
  - Match each answer by its `reply_to_id`, and reply to that answer.
  - A chat's required signature goes in every top-level message. (Owner's rule since 2026-12-16, asked for by a colleague who answers these questions.)
- **Reactions instead of empty replies.** When the owner only wants to acknowledge ("ok", "seen", "thanks"), use `set_reaction` instead of a text message. Custom (Premium) reactions: pass `custom_emoji_id` as a string, since these ids are longer than a JSON number holds exactly, and add `fallback_emoji` (e.g. `✍`) so the reaction still lands where Telegram refuses the custom one.
- **Classic markdown syntax** (`parse_mode='markdown'`, captions too): bold is `**text**`, italic is `__text__`, strikethrough `~~text~~`, code `` `text` ``. Single `*text*` / `_text_` are not Telegram markdown; the connector converts them since 1.17.3, but write the double form.
- **Links as text with a label** in rich messages (`[site name](https://...)`), not bare long URLs, unless the chat is plain.
- **Files from a computer: upload with curl.** If you can run shell commands, send the bytes to the `upload_url` from `begin_attachment_upload` with its `upload_command` (`curl -T FILE URL`), then `send_file`. Do not paste base64 into `append_attachment_upload` unless you have no shell. Images meant to be seen (infographics, screenshots) go with `send_as='photo'`; MP4 clips meant to be watched in the chat with `send_as='video'` (mime `video/mp4`); documents and files to download with `send_as='document'`.
- **Waiting for an answer: let the server wait.** When you expect someone to reply (you asked a question, you are guiding someone step by step), do not re-read the chat on a timer and do not ask the owner to ping you. Call `begin_reply_wait(chat_id, expected_chat)` right after your message and run its `wait_command`. If a finished background command wakes you (Claude Code), run it in the background and end your turn. If not (Codex and most other agents: a finished background command does NOT start a new turn), run it as a normal foreground command and keep your turn open, looping wait → act → wait; use `timeout_minutes` below your command timeout (e.g. 20). Either way you react within seconds of their answer and spend nothing while waiting. Its result has `last_message_id`; after you act, start the next wait from it. Without a shell, loop `wait_for_reply` (up to 55 s per call) only while the owner is actively waiting with you. (Owner's rule since 2026-12-07.)
- **Voice messages in the owner's voice** only when the owner asks for a voice message.
- **Never** use a new feature that changes who can see something, costs money (Stars, gifts, paid media) or affects other people's accounts without the owner's explicit request.

## Feature log

New Telegram features the connector supports, newest first. Each entry: date, feature, how to use it, when it is a good default.

- 2026-12-17 · **Smart waits** · `begin_reply_wait(chat_ids=[...], after={chat: id}, rules_id=…)` waits on up to 20 chats at once; rules filter on the server (mode all/filter, include, include_strong, exclude, wake_reply_to, wake_senders) so you wake only for what matters; filtered messages come back in `skipped`. Rules: `set_wait_rules` / `get_wait_rules`. `begin_subscription` gives a reusable URL for a local watcher script. Up to 200 open waits; a slot frees as soon as curl stops; `replace_key` replaces your previous wait; `list_waits` / `cancel_wait` · default for any agent that watches several chats.
- 2026-12-16 · **Notes to the owner from a bot** · `notify_owner(text, request_id)` writes to the account owner from the assistant bot, with a push; Telegram HTML, `upload_id` for a file, `silent=true` without sound; the recipient is fixed. Present only where a bot is configured · default for alerts, digests and reports to the owner, instead of Saved Messages.
- 2026-12-14 · **Send without sound** · `silent=true` in `send_message`, `send_rich_message`, `send_file`, `send_checklist`, `forward_messages`: the message arrives without notification sound or vibration · use it for FYI and non-urgent messages, reports, evening and night sends; urgent questions stay loud.
- 2026-12-13 · **Seeing videos** · `view_video(chat_id, message_id)` returns 1–3 contact sheets (≈1 frame/s, up to 24 per sheet, each tile timed) plus JSON with duration and frame times; `at_seconds=` gives one full-size frame; sound/speech via `transcribe_voice`, which handles ordinary mp4/mov too · default whenever someone sends a video, round video note or screen recording — look before answering.
- 2026-12-13 · **Video as video** · `send_file(send_as='video')` sends an MP4 as a playable streaming video (duration and size read from the file) instead of a file · use it for clips; `send_as='document'` still sends the file as is.
- 2026-12-11 · **Checklists** · `send_checklist(title, items)` sends a native to-do list with tick boxes; `others_can_complete=true` (default) lets everyone tick themselves; `get_checklist` shows who ticked what, `append_checklist_items` / `set_checklist_items` add and tick items; `read_messages` shows `checklist` too. Needs Premium · default when the owner asks for a list people mark themselves (payments, who's coming, who brings what) — never a text message with ⬜.
- 2026-12-10 · **Reactions on albums** · `set_reaction` on any item of an album (several photos/files sent together) is verified on the message that holds the album's reactions; the result names it in `album_reaction_on_message_id` · nothing to change in calls.
- 2026-12-10 · **Rich messages readable as text** · `read_messages`/`get_message`: `text` of a rich message is its Markdown (`rich.markdown`); plain text when there is any · no special handling needed to read rich posts.
- 2026-12-07 · **Waiting for replies on the server** · `begin_reply_wait` → background `curl wait_url`; `wait_for_reply` without a shell · default whenever you expect an answer.
- 2026-12-03 · **Mentions with formatting, message links** · `mentions` + `parse_mode='markdown'/'html'`; `link`, `sender_name` in message records · mention people and link sources in one message.
- 2026-12-01 · **One-shot file upload URL** · `begin_attachment_upload` → `curl -T` → `send_file` · default for files from a computer.
- 2026-11-28 · **Rich message editing** · `edit_rich_message` / `edit_message` rich modes · fix tables and reports in place.
- 2026-11-27 · **Rich messages (Telegram editor format)** · `send_rich_message` / `parse_mode='rich_markdown'` · tables, headings, lists, quotes, code; default for structured content.
