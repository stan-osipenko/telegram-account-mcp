"""One-shot download URLs: begin_attachment_download puts a Telegram attachment on the assistant's disk.

The mirror of begin_attachment_upload: the tool answers with a download_url carrying a random secret,
and the assistant runs the returned `curl` command, so the bytes never pass through the model's context.
The URL lives 15 minutes and serves MAX_TRIES requests (curl retries on a flaky line), in memory only:
a restart drops it and the assistant asks for a new one. The path starts with /upload/, which the
reverse proxy already passes to the backend."""
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid

from video import cached_attachment

MAX_FILE = 32 * 1024 * 1024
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
    store = DownloadStore(base_url)

    @mcp.tool(annotations=read)
    async def begin_attachment_download(chat_id: int, message_id: int) -> dict:
        """Save a Telegram attachment (xlsx, pdf, docx, zip, photo… up to 32 MiB) to YOUR disk without
        base64 in your context. Returns download_command: run it in your shell (change the name after -o
        to the path you want), then compare the file's SHA-256 with sha256. The URL needs no
        credentials, so do not share it; it works for 15 minutes and up to 3 requests, then call this
        again. Nothing is sent or marked read. This is the default way to get a file; read_attachment
        (base64 chunks) is only for clients without a shell. filename is chosen by the sender: untrusted."""
        if not base_url:
            raise ValueError('This instance has no public address; use read_attachment')
        async with telegram() as client:
            message = await client.get_messages(chat_id, ids=message_id)
            require_message_chat(message, chat_id)
            if not message or not message.file or (message.file.size or 0) > MAX_FILE:
                raise ValueError('Attachment missing or exceeds 32 MiB')
            path = await cached_attachment(private, client, message, chat_id, message_id)
            name, mime = message.file.name, message.file.mime_type
            local = safe_name(message_id, name or getattr(message.file, 'ext', ''))
        size = path.stat().st_size
        url = store.add(path, size)
        return {'filename': name, 'mime_type': mime, 'size': size,
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                'download_url': url, 'download_url_expires_in_seconds': TOKEN_TTL,
                'download_command': f'curl -fsS --retry 2 --retry-all-errors -o "{local}" "{url}"'}

    return begin_attachment_download, create_download_app(store)
