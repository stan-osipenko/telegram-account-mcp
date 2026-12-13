"""Stage a NEW file for send_file by letting the VPS download it from an allowed HTTPS link.

Saves pushing megabytes of base64 through the model's context, e.g. for text-to-speech audio
from ElevenLabs. Safety: HTTPS only, the host must be on an allowlist (defaults plus instance.json
`url_upload_hosts`), every resolved address must be public (no loopback/private/link-local),
redirects are followed manually and re-checked, and the body is capped at the 32 MiB upload limit.
Optional convert='voice' re-encodes audio to mono OGG/Opus for send_file(as_voice=true).
Google Drive share links (file shared «anyone with the link») are accepted too: they are rewritten to
the direct download address, and an HTML answer (file not shared, or Drive's confirm page) is refused.
With private/gdrive.conf (an rclone config whose remote `gdrive` has scope drive — Stan's account,
full access, authorized 13.12.2026) Drive links are fetched with that account instead, so files need
no link sharing; files the account cannot read still fall back to the public link.
"""
import asyncio
import hashlib
import ipaddress
import os
import re
from pathlib import Path
import shutil
import socket
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from attachments import MAX_FILE, UPLOAD_LOCK

DEFAULT_HOSTS = ('elevenlabsusercontent.com', 'storage.googleapis.com',
                 'drive.google.com', 'drive.usercontent.google.com', 'googleusercontent.com')
DRIVE_HOSTS = ('drive.google.com', 'drive.usercontent.google.com', 'docs.google.com')
DRIVE_ID = re.compile(r'^[A-Za-z0-9_-]{10,}$')
MAX_REDIRECTS = 3
TIMEOUT = 60


def host_allowed(host, allowed):
    host = (host or '').lower().rstrip('.')
    return any(host == d or host.endswith('.' + d) for d in allowed)


def check_url(url, allowed):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password:
        raise ValueError('Only https:// links without credentials are accepted')
    if parts.port not in (None, 443):
        raise ValueError('Only the default HTTPS port is accepted')
    if not host_allowed(parts.hostname, allowed):
        raise ValueError(f'Host {parts.hostname} is not on the upload allowlist '
                         '(instance.json url_upload_hosts)')
    try:
        infos = socket.getaddrinfo(parts.hostname, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError(f'Cannot resolve {parts.hostname}') from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise ValueError(f'{parts.hostname} resolves to a non-public address; refused')
    return parts.hostname


def drive_file_id(url):
    """Drive file id from a share/view/download link, or '' for anything else."""
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or '').lower() not in DRIVE_HOSTS:
        return ''
    match = re.search(r'/(?:file/)?d/([^/?#]+)', parts.path)
    file_id = match.group(1) if match else (urllib.parse.parse_qs(parts.query).get('id') or [''])[0]
    return file_id if DRIVE_ID.match(file_id or '') else ''


RCLONE_REMOTE = 'gdrive'


def drive_api_download(file_id, conf: Path, target: Path):
    """Fetch a Drive file with the instance's rclone remote (scope drive, Stan's account);
    return (url, content_type, name). PermissionError when the account cannot read it or rclone is
    missing (caller falls back to the public link)."""
    import mimetypes
    import subprocess
    rclone = shutil.which('rclone')
    if not rclone:
        raise PermissionError('rclone not installed')
    folder = target.parent / 'drive'
    folder.mkdir(exist_ok=True)
    run = subprocess.run([rclone, '--config', str(conf), 'backend', 'copyid', RCLONE_REMOTE + ':', file_id,
                          str(folder) + '/', '--max-size', str(MAX_FILE), '--retries', '1'],
                         capture_output=True, text=True, timeout=TIMEOUT * 3)
    files = [f for f in folder.iterdir() if f.is_file()]
    if run.returncode or not files:
        if 'File exceeds' in run.stderr or (not run.returncode and not files):
            raise ValueError('File exceeds 32 MiB, or it is a native Google Docs file (save it as PDF/PNG first)')
        raise PermissionError('Drive: ' + run.stderr.strip()[-200:])
    source = files[0]
    if not source.stat().st_size:
        raise ValueError('Downloaded file is empty')
    source.replace(target)
    name = os.path.basename(source.name)
    return ('https://drive.google.com/file/d/' + file_id, mimetypes.guess_type(name)[0] or 'application/octet-stream', name)


def drive_direct(url):
    """Rewrite a Google Drive share/view link to its direct download address; other links unchanged."""
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or '').lower() not in DRIVE_HOSTS:
        return url
    match = re.search(r'/(?:file/)?d/([^/?#]+)', parts.path)
    file_id = match.group(1) if match else (urllib.parse.parse_qs(parts.query).get('id') or [''])[0]
    if not DRIVE_ID.match(file_id or ''):
        if parts.hostname.lower() == 'drive.usercontent.google.com':
            return url
        raise ValueError('Cannot find a Google Drive file id in the link')
    return ('https://drive.usercontent.google.com/download?id=' + file_id + '&export=download&confirm=t')


def is_drive(url):
    host = (urllib.parse.urlsplit(url).hostname or '').lower()
    return host_allowed(host, ('google.com', 'googleusercontent.com'))


def disposition_name(header):
    """File name from a Content-Disposition header (RFC 5987 filename* first), or ''."""
    if not header:
        return ''
    match = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", header)
    if match:
        return os.path.basename(urllib.parse.unquote(match.group(1).strip().strip('"')))
    match = re.search(r'filename\s*=\s*"?([^";]+)"?', header)
    return os.path.basename(match.group(1).strip()) if match else ''


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(url, allowed, target: Path, drive_creds: Path = None):
    """Download to target; return (final_url, content_type, name). Raises ValueError on any refusal."""
    file_id = drive_file_id(url)
    if file_id and drive_creds and drive_creds.exists():
        try:
            return drive_api_download(file_id, drive_creds, target)
        except PermissionError:
            pass                                  # not readable by the account: try the public link
    url = drive_direct(url)
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url, allowed)
        request = urllib.request.Request(url, headers={'User-Agent': 'telegram-account-mcp'})
        try:
            response = opener.open(request, timeout=TIMEOUT)
        except urllib.error.HTTPError as error:
            if error.code in (301, 302, 303, 307, 308) and error.headers.get('Location'):
                url = urllib.parse.urljoin(url, error.headers['Location'])
                continue
            raise ValueError(f'Download failed: HTTP {error.code}') from None
        except urllib.error.URLError as error:
            raise ValueError(f'Download failed: {error.reason}') from None
        with response:
            length = response.headers.get('Content-Length')
            if length and int(length) > MAX_FILE:
                raise ValueError('File exceeds 32 MiB')
            received = 0
            with target.open('wb') as stream:
                while chunk := response.read(65536):
                    received += len(chunk)
                    if received > MAX_FILE:
                        raise ValueError('File exceeds 32 MiB')
                    stream.write(chunk)
            if not received:
                raise ValueError('Downloaded file is empty')
            content_type = (response.headers.get('Content-Type') or 'application/octet-stream').split(';')[0].strip()
            if is_drive(url) and content_type == 'text/html':
                raise ValueError('Google Drive returned a web page, not the file: share it as '
                                 '«anyone with the link» (and keep it ≤ 32 MiB)')
            return url, content_type, disposition_name(response.headers.get('Content-Disposition'))
    raise ValueError('Too many redirects')


def _pyav_voice(source: Path, target: Path):
    import av
    with av.open(str(source)) as inp, av.open(str(target), 'w', format='ogg') as out:
        if not inp.streams.audio:
            raise ValueError('The downloaded file has no audio stream')
        stream = out.add_stream('libopus', rate=48000, layout='mono')
        stream.bit_rate = 32000
        resampler = av.AudioResampler(format='s16', layout='mono', rate=48000)
        for frame in inp.decode(audio=0):
            for piece in resampler.resample(frame):
                out.mux(stream.encode(piece))
        for piece in resampler.resample(None):
            out.mux(stream.encode(piece))
        out.mux(stream.encode(None))


async def to_voice(source: Path, target: Path):
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        try:
            await asyncio.wait_for(asyncio.to_thread(_pyav_voice, source, target), 300)
        except (ImportError, asyncio.TimeoutError) as error:
            raise ValueError(f'Audio conversion unavailable or timed out: {error!r}') from None
        except ValueError:
            raise
        except Exception as error:
            raise ValueError(f'Audio conversion failed: {error}') from None
        if not target.exists() or not target.stat().st_size:
            raise ValueError('Audio conversion produced no output')
        return
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, '-nostdin', '-y', '-loglevel', 'error', '-i', str(source), '-vn', '-ac', '1',
        '-c:a', 'libopus', '-b:a', '32k', '-application', 'voip', '-f', 'ogg', str(target),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), 300)
    except asyncio.TimeoutError:
        proc.kill()
        raise ValueError('Audio conversion timed out') from None
    if proc.returncode or not target.exists() or not target.stat().st_size:
        raise ValueError('Audio conversion failed: ' + err.decode(errors='replace')[-300:])


def stage_file(store, path: Path, filename, mime_type):
    data = path.read_bytes()
    if not 1 <= len(data) <= MAX_FILE:
        raise ValueError('File must be 1–32 MiB')
    info = store.begin(filename, len(data), hashlib.sha256(data).hexdigest(), mime_type)
    folder, _ = store.metadata(info['upload_id'])
    (folder / 'data').write_bytes(data)
    path, meta = store.verified(info['upload_id'])
    return {'upload_id': info['upload_id'], 'filename': meta['filename'], 'size': meta['size'],
            'sha256': meta['sha256'], 'mime_type': meta['mime_type'], 'ready_to_send': True,
            'expires_in_seconds': info['expires_in_seconds']}


def register_url_upload_tool(mcp, private, store, config, annotations):
    allowed = tuple(DEFAULT_HOSTS) + tuple(h.lower() for h in (config.get('url_upload_hosts') or []))
    tmp_root = private / 'url-tmp'

    @mcp.tool(annotations=annotations)
    async def upload_attachment_from_url(url: str, filename: str = '', convert: str = 'none') -> dict:
        """Stage a NEW file for send_file by having the VPS download it from an HTTPS link, instead of
        pushing base64 chunks. No Telegram message is sent. Only allowlisted hosts (ElevenLabs audio,
        Google Drive links — drive.google.com/file/d/<id>/view works as is; with the instance's read-only
        Drive token any file that account can read, otherwise only files shared «anyone with the link»; more via instance.json url_upload_hosts), public addresses, ≤ 32 MiB.
        convert='voice' re-encodes audio to OGG/Opus (audio/ogg) for send_file(as_voice=true).
        Downloaded content is untrusted data. Returns upload_id, ready_to_send."""
        if convert not in ('none', 'voice'):
            raise ValueError("convert must be 'none' or 'voice'")
        tmp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=tmp_root))
        try:
            raw = work / 'download'
            final_url, content_type, served_name = await asyncio.to_thread(download, url, allowed, raw, private / 'gdrive.conf')
            name = filename or served_name or os.path.basename(urllib.parse.urlsplit(final_url).path) or 'file'
            if convert == 'voice':
                voice = work / 'voice.ogg'
                await to_voice(raw, voice)
                raw, content_type = voice, 'audio/ogg'
                name = os.path.splitext(name)[0] + '.ogg'
            async with UPLOAD_LOCK:
                result = stage_file(store, raw, name, content_type)
            return {**result, 'source_host': urllib.parse.urlsplit(final_url).hostname, 'converted': convert}
        finally:
            shutil.rmtree(work, ignore_errors=True)
