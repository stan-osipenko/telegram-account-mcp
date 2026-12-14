"""Telegram checklists (to-do lists): send_checklist, append_checklist_items,
set_checklist_items, get_checklist (1.21.0).

A checklist is a message whose media is a TodoList. Sending one needs Telegram Premium on the
owner's account; with others_can_complete=true every chat member can tick items themselves.
"""
from __future__ import annotations

from telethon import errors, functions, types

MAX_ITEMS = 30
MAX_TITLE = 255
MAX_ITEM = 255


def clean_title(title: str) -> str:
    title = (title or '').strip()
    if not 1 <= len(title) <= MAX_TITLE:
        raise ValueError(f'Checklist title must contain 1–{MAX_TITLE} characters')
    return title


def clean_items(items: list[str], existing: int = 0) -> list[str]:
    if not isinstance(items, list) or not items:
        raise ValueError('items must be a non-empty list of strings')
    cleaned = []
    for item in items:
        if not isinstance(item, str) or not 1 <= len(item.strip()) <= MAX_ITEM:
            raise ValueError(f'Each checklist item must contain 1–{MAX_ITEM} characters')
        cleaned.append(item.strip())
    if existing + len(cleaned) > MAX_ITEMS:
        raise ValueError(f'A checklist holds at most {MAX_ITEMS} items')
    return cleaned


def text_of(value) -> str:
    return getattr(value, 'text', value) or ''


def build_todo(title: str, items: list[str], others_can_complete: bool, others_can_append: bool,
               first_id: int = 1) -> types.TodoList:
    return types.TodoList(
        title=types.TextWithEntities(text=title, entities=[]),
        list=[types.TodoItem(id=first_id + i, title=types.TextWithEntities(text=t, entities=[]))
              for i, t in enumerate(items)],
        others_can_append=others_can_append or None,
        others_can_complete=others_can_complete or None)


def checklist_record(message) -> dict | None:
    """{title, items:[{id, text, completed, completed_by, completed_at}], ...} or None."""
    media = getattr(message, 'media', None)
    if not isinstance(media, types.MessageMediaToDo):
        return None
    todo = media.todo
    done = {c.id: c for c in (media.completions or [])}
    def who(peer):
        for attr in ('user_id', 'channel_id', 'chat_id'):
            if hasattr(peer, attr):
                return getattr(peer, attr)
        return None
    items = []
    for item in todo.list:
        c = done.get(item.id)
        items.append({'id': item.id, 'text': text_of(item.title), 'completed': bool(c),
                      'completed_by': who(c.completed_by) if c else None,
                      'completed_at': c.date.isoformat() if c and c.date else None})
    return {'title': text_of(todo.title), 'items': items,
            'completed_count': sum(1 for i in items if i['completed']), 'total': len(items),
            'others_can_complete': bool(todo.others_can_complete),
            'others_can_append': bool(todo.others_can_append)}


def register_checklist_tools(mcp, telegram, checked_entity, mutate_once, READ, WRITE,
                             prepare_topic_send=None, flag_unread=None):

    async def load(client, entity, message_id):
        message = await client.get_messages(entity, ids=message_id)
        record = checklist_record(message) if message else None
        if not record:
            raise ValueError('That message is not a checklist')
        return message, record

    @mcp.tool(annotations=WRITE)
    async def send_checklist(chat_id: int, expected_chat: str, title: str, items: list[str], request_id: str,
                             others_can_complete: bool = True, others_can_append: bool = False,
                             reply_to_message_id: int = 0, topic_id: int = 0, silent: bool = False) -> dict:
        """Send a native Telegram checklist (to-do list with tick boxes), only when the user asked
        for it in that exact chat. Verify the chat first (get_chat); expected_chat must match its name.
        items: 1–30 strings, 1–255 characters each; they get ids 1..N. others_can_complete=true
        (default) lets every member tick items themselves — use it for "everyone marks themselves"
        lists (payments, who is coming, who brings what). others_can_append lets members add items.
        Needs Telegram Premium on the owner's account. Items are plain text (no mentions). Stable
        request_id prevents a duplicate checklist on retry. The checklist is read back and verified.
        silent=true sends without sound (no notification sound for recipients)."""
        title = clean_title(title)
        items = clean_items(items)
        async with telegram() as client:
            entity, record = await checked_entity(client, chat_id, expected_chat)
            topic, reply_to = (await prepare_topic_send(client, entity, chat_id, topic_id, reply_to_message_id)
                               if prepare_topic_send else (None, reply_to_message_id or None))
            async def send():
                media = types.InputMediaTodo(todo=build_todo(title, items, others_can_complete, others_can_append))
                request = functions.messages.SendMediaRequest(
                    peer=await client.get_input_entity(entity), media=media, message='', silent=silent or None,
                    reply_to=types.InputReplyToMessage(reply_to_msg_id=reply_to) if reply_to else None)
                try:
                    result = await client(request)
                except errors.PremiumAccountRequiredError:
                    raise ValueError('Telegram requires Premium on this account to create checklists; nothing was sent') from None
                message = client._get_response_message(request, result, entity)
                if not message:
                    raise RuntimeError('Telegram did not return the sent checklist; inspect the chat before retrying')
                confirmed, checklist = await load(client, entity, message.id)
                if checklist['title'] != title or [i['text'] for i in checklist['items']] != items:
                    raise RuntimeError('Telegram stored a different checklist; inspect the message before retrying')
                extra = await flag_unread(client, entity) if flag_unread else {}
                return {'sent': True, 'chat': record, 'message_id': message.id,
                        'date': message.date.isoformat(), 'checklist': checklist,
                        **({'topic': {**topic, 'verified': True}} if topic else {}),
                        **({'silent': True} if silent else {}), **extra}
            payload = ['checklist', chat_id, title, items, others_can_complete, others_can_append,
                       reply_to_message_id, topic_id] + (['silent'] if silent else [])
            return await mutate_once(request_id, payload, send)

    @mcp.tool(annotations=READ)
    async def get_checklist(chat_id: int, message_id: int) -> dict:
        """Read a checklist message: title, items with ids, which are ticked, by whom (user id) and
        when. Read-only; does not mark anything read."""
        async with telegram() as client:
            from admin_tools import strict_reference
            entity = await client.get_entity(strict_reference(chat_id))
            _, checklist = await load(client, entity, message_id)
            return {'chat_id': chat_id, 'message_id': message_id, 'checklist': checklist}

    @mcp.tool(annotations=WRITE)
    async def append_checklist_items(chat_id: int, expected_chat: str, message_id: int, items: list[str],
                                     request_id: str) -> dict:
        """Add items to an existing checklist, only on the user's request. Allowed on the owner's own
        checklist, or on another's when it allows appending. New items get the next free ids.
        Read back and verified; stable request_id prevents double appends."""
        async with telegram() as client:
            entity, record = await checked_entity(client, chat_id, expected_chat)
            _, before = await load(client, entity, message_id)
            new = clean_items(items, existing=before['total'])
            async def append():
                first = max([i['id'] for i in before['items']] or [0]) + 1
                todo_items = [types.TodoItem(id=first + i, title=types.TextWithEntities(text=t, entities=[]))
                              for i, t in enumerate(new)]
                await client(functions.messages.AppendTodoListRequest(peer=entity, msg_id=message_id, list=todo_items))
                _, after = await load(client, entity, message_id)
                added = [i for i in after['items'] if i['id'] >= first]
                if [i['text'] for i in added] != new:
                    raise RuntimeError('Appended items were not confirmed; inspect the checklist')
                return {'appended': True, 'chat': record, 'message_id': message_id, 'checklist': after}
            return await mutate_once(request_id, ['checklist_append', chat_id, message_id, new], append)

    @mcp.tool(annotations=WRITE)
    async def set_checklist_items(chat_id: int, expected_chat: str, message_id: int, request_id: str,
                                  completed: list[int] | None = None, incompleted: list[int] | None = None) -> dict:
        """Tick (completed) or untick (incompleted) checklist items by id as the owner, only on the
        user's request (e.g. "отметь, что Рома перевёл"). Get ids from get_checklist. Read back and
        verified; stable request_id prevents repeats."""
        completed, incompleted = sorted(set(completed or [])), sorted(set(incompleted or []))
        if not completed and not incompleted:
            raise ValueError('Pass completed and/or incompleted item ids')
        if set(completed) & set(incompleted):
            raise ValueError('An item cannot be both completed and incompleted')
        async with telegram() as client:
            entity, record = await checked_entity(client, chat_id, expected_chat)
            _, before = await load(client, entity, message_id)
            known = {i['id'] for i in before['items']}
            unknown = [i for i in completed + incompleted if i not in known]
            if unknown:
                raise ValueError(f'Unknown item ids: {unknown}')
            async def toggle():
                await client(functions.messages.ToggleTodoCompletedRequest(
                    peer=entity, msg_id=message_id, completed=completed, incompleted=incompleted))
                _, after = await load(client, entity, message_id)
                state = {i['id']: i['completed'] for i in after['items']}
                if any(not state[i] for i in completed) or any(state[i] for i in incompleted):
                    raise RuntimeError('Telegram did not confirm the new item state; inspect the checklist')
                return {'updated': True, 'chat': record, 'message_id': message_id, 'checklist': after}
            return await mutate_once(request_id, ['checklist_toggle', chat_id, message_id, completed, incompleted], toggle)

    return send_checklist, get_checklist, append_checklist_items, set_checklist_items
