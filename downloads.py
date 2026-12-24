"""One-shot download URLs: begin_attachment_download puts a Telegram attachment on the assistant's disk.

The mirror of begin_attachment_upload: the tool answers with a download_url carrying a random secret,
and the assistant runs the returned `curl` command, so the bytes never pass through the model's context.
The URL lives 15 minutes and serves MAX_TRIES requests (curl retries on a flaky line), in memory only:
a restart drops it and the assistant asks for a new one. The path starts with /upload/, which the
reverse proxy already passes to the backend.

A file above SMALL_FILE is fetched from Telegram by a background task without the connector's common
lock, so other calls keep working; the tool waits BIG_WAIT for it and otherwise says 'downloading'."""
import asyncio
import hashlib
import hmac
import json
import re
import secrets
import shutil
import time
import uuid

from video import cache_path, cached_attachment, make_room

SMALL_FILE = 32 * 1024 * 1024      # up to here: fetched at once, under the common lock
MAX_FILE = 200 * 1024 * 1024
DISK_RESERVE = 1024 * 1024 * 1024  # free disk space that a big file must leave
BIG_WAIT = 40                      # one call waits this long for a big file, s
BIG_LIMIT = 30 * 60                # the whole background download, s
MAX_PAUSE = 120                    # longest pause Telegram may ask for before we give up, s
FETCH_BLOCK = 512 * 1024
BLOCK = 256 * 1024
TOKEN_TTL = 15 * 60
MAX_TRIES = 3
MAX_LINKS = 500
PREFIX = '/upload/get/'
DOWNLOAD_PATH = re.compile(r'/upload/get/([0-9a-f]{32})/([A-Za-z0-9_-]{32,64})')


class DownloadStore:
    def __init__(self, base_url=None):
        self.base_url = base_url
        self.links = {}

    def add(self, path, size):
        now = time.time()
        self.links = {k: v for k, v in self.links.items() if v['expires'] > now}
        while len(self.links) >= MAX_LINKS:
            del self.links[next(iter(self.links))]
        link_id, secret = uuid.uuid4().hex, secrets.token_urlsafe(32)
        self.links[link_id] = {'path': path, 'size': size, 'expires': now + TOKEN_TTL, 'tries': MAX_TRIES,
                               'secret': hashlib.sha256(secret.encode()).hexdigest()}
        return f'{self.base_url}{PREFIX}{link_id}/{secret}'

    def claim(self, link_id, secret):
        """(status, link or error text). Counts the try before any byte is sent."""
        link = self.links.get(link_id)
        if not link or not hmac.compare_digest(link['secret'], hashlib.sha256(secret.encode()).hexdigest()):
            return 403, 'Invalid download link'
        if time.time() > link['expires'] or link['tries'] < 1 or not link['path'].is_file():
            return 410, 'This download_url is used up or expired; call begin_attachment_download again'
        link['tries'] -= 1
        return 200, link


def file_sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class BigFiles:
    """Background downloads of big attachments, one at a time; a repeated call joins the running one."""
    def __init__(self):
        self.tasks = {}
        self.turn = asyncio.Lock()

    async def fetch(self, client, message, path, size):
        async with self.turn, asyncio.timeout(BIG_LIMIT):
            make_room(path.parent, size)
            if shutil.disk_usage(path.parent).free < size + DISK_RESERVE:
                raise ValueError('Not enough free disk space on the server for this file')
            part = path.with_suffix('.part')
            try:
                with part.open('wb') as stream:
                    while stream.tell() < size:
                        before = stream.tell()
                        try:
                            async for block in client.iter_download(message, offset=before,
                                                                    request_size=FETCH_BLOCK):
                                stream.write(block)
                        except Exception as error:
                            pause = getattr(error, 'seconds', None)   # FloodWait: go on from the same place
                            if pause is None or pause > MAX_PAUSE:
                                raise
                            await asyncio.sleep(pause + 1)
                            continue
                        if stream.tell() == before:
                            break
                    received = stream.tell()
                if received != size:
                    raise ValueError(f'Telegram sent {received} of {size} bytes')
                part.replace(path)
            finally:
                part.unlink(missing_ok=True)

    async def get(self, client, message, path, size):
        """True when the file is in the cache, False while it is still being downloaded."""
        if path.exists():
            return True
        task = self.tasks.get(path)
        if task is None:
            task = self.tasks[path] = asyncio.create_task(self.fetch(client, message, path, size))
        await asyncio.wait({task}, timeout=BIG_WAIT)
        if not task.done():
            return False
        if self.tasks.get(path) is task:
            del self.tasks[path]
        try:
            task.result()
        except TimeoutError:
            raise ValueError(f'Telegram did not deliver the file within {BIG_LIMIT // 60} minutes') from None
        return True


def safe_name(message_id, filename):
    """Name for the shell command. The sender chose the real filename, so only its extension is used."""
    match = re.search(r'\.([A-Za-z0-9]{1,10})$', filename or '')
    return f'attachment_{message_id}' + (f'.{match[1].lower()}' if match else '')


def create_download_app(store):
    """ASGI handler for GET /upload/get/<id>/<secret>; the secret is the authorization."""
    async def app(scope, receive, send):
        async def reply(status, text):
            body = json.dumps({'error': text}).encode()
            await send({'type': 'http.response.start', 'status': status,
                        'headers': [(b'content-type', b'application/json'), (b'cache-control', b'no-store'),
                                    (b'content-length', str(len(body)).encode())]})
            await send({'type': 'http.response.body', 'body': body})
        match = DOWNLOAD_PATH.fullmatch(scope.get('path', ''))
        if not match:
            return await reply(404, 'Not found')
        if scope.get('method') != 'GET':
            return await reply(405, 'Use GET (curl -o FILE URL)')
        status, link = store.claim(match[1], match[2])
        if status != 200:
            return await reply(status, link)
        with link['path'].open('rb') as stream:
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'application/octet-stream'), (b'cache-control', b'no-store'),
                                    (b'content-disposition', b'attachment'), (b'x-content-type-options', b'nosniff'),
                                    (b'content-length', str(link['size']).encode())]})
            while block := stream.read(BLOCK):
                await send({'type': 'http.response.body', 'body': block, 'more_body': True})
        await send({'type': 'http.response.body', 'body': b''})
    return app


def register_download_tool(mcp, private, telegram, read, base_url=None):
    from admin_tools import require_message_chat
    store, big = DownloadStore(base_url), BigFiles()

    @mcp.tool(annotations=read)
    async def begin_attachment_download(chat_id: int, message_id: int) -> dict:
        """Save a Telegram attachment (xlsx, pdf, docx, zip, photo, video… up to 200 MiB) to YOUR disk without
        base64 in your context. Returns download_command: run it in your shell (change the name after -o
        to the path you want), then compare the file's SHA-256 with sha256. The URL needs no
        credentials, so do not share it; it works for 15 minutes and up to 3 requests, then call this
        again. A file above 32 MiB may answer status 'downloading' without a URL: the server is still
        fetching it, call again with the same arguments. Nothing is sent or marked read. This is the default way to get a file; read_attachment
        (base64 chunks) is only for clients without a shell. filename is chosen by the sender: untrusted."""
        if not base_url:
            raise ValueError('This instance has no public address; use read_attachment')
        async with telegram() as client:
            message = await client.get_messages(chat_id, ids=message_id)
            require_message_chat(message, chat_id)
            if not message or not message.file or (message.file.size or 0) > MAX_FILE:
                raise ValueError(f'Attachment missing or exceeds {MAX_FILE // 1024 ** 2} MiB')
            size = message.file.size or 0
            if size > SMALL_FILE:
                path = cache_path(private, message, chat_id, message_id)
            else:
                path = await cached_attachment(private, client, message, chat_id, message_id)
            name, mime = message.file.name, message.file.mime_type
            local = safe_name(message_id, name or getattr(message.file, 'ext', ''))
        if size > SMALL_FILE and not await big.get(client, message, path, size):
            part = path.with_suffix('.part')
            return {'status': 'downloading', 'filename': name, 'size': size,
                    'received': part.stat().st_size if part.exists() else 0,
                    'next_step': 'The server is still fetching this file from Telegram; call '
                                 'begin_attachment_download again with the same arguments'}
        digest = await asyncio.to_thread(file_sha256, path)
        size = path.stat().st_size
        url = store.add(path, size)
        return {'status': 'ready', 'filename': name, 'mime_type': mime, 'size': size,
                'sha256': digest,
                'download_url': url, 'download_url_expires_in_seconds': TOKEN_TTL,
                'download_command': f'curl -fsS --retry 2 --retry-all-errors -o "{local}" "{url}"'}

    return begin_attachment_download, create_download_app(store)
