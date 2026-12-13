import asyncio
import hashlib
from pathlib import Path
import shutil
import socket
import tempfile
import unittest
from unittest.mock import patch

from attachments import UploadStore
import url_upload
from url_upload import check_url, host_allowed, stage_file

ALLOWED = url_upload.DEFAULT_HOSTS


def resolve_to(address):
    return lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]


class UrlCheckTests(unittest.TestCase):
    def test_host_allowlist(self):
        self.assertTrue(host_allowed('elevenlabsusercontent.com', ALLOWED))
        self.assertTrue(host_allowed('a.b.elevenlabsusercontent.com', ALLOWED))
        self.assertFalse(host_allowed('evilelevenlabsusercontent.com', ALLOWED))
        self.assertFalse(host_allowed('elevenlabsusercontent.com.evil.io', ALLOWED))

    def test_rejects_scheme_port_credentials_and_unlisted_hosts(self):
        with patch('url_upload.socket.getaddrinfo', resolve_to('34.1.2.3')):
            for url in ['http://elevenlabsusercontent.com/a.mp3',
                        'https://elevenlabsusercontent.com:8443/a.mp3',
                        'https://user:pw@elevenlabsusercontent.com/a.mp3',
                        'https://example.com/a.mp3', 'file:///etc/passwd']:
                with self.assertRaises(ValueError, msg=url):
                    check_url(url, ALLOWED)
            self.assertEqual(check_url('https://elevenlabsusercontent.com/a.mp3', ALLOWED),
                             'elevenlabsusercontent.com')

    def test_rejects_private_addresses(self):
        for address in ['127.0.0.1', '10.0.0.5', '169.254.169.254', '192.168.1.1', '::1']:
            with patch('url_upload.socket.getaddrinfo', resolve_to(address)):
                with self.assertRaises(ValueError, msg=address):
                    check_url('https://elevenlabsusercontent.com/a.mp3', ALLOWED)


class DriveTests(unittest.TestCase):
    def test_share_links_become_direct_downloads(self):
        direct = 'https://drive.usercontent.google.com/download?id=1AbCdEfGhIjKlMn_-0&export=download&confirm=t'
        for link in ['https://drive.google.com/file/d/1AbCdEfGhIjKlMn_-0/view?usp=sharing',
                     'https://drive.google.com/open?id=1AbCdEfGhIjKlMn_-0',
                     'https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMn_-0',
                     'https://docs.google.com/file/d/1AbCdEfGhIjKlMn_-0/edit']:
            self.assertEqual(url_upload.drive_direct(link), direct, link)
        other = 'https://elevenlabsusercontent.com/a.mp3'
        self.assertEqual(url_upload.drive_direct(other), other)
        with self.assertRaises(ValueError):
            url_upload.drive_direct('https://drive.google.com/drive/folders/')

    def test_drive_hosts_allowed_by_default(self):
        for host in ['drive.google.com', 'drive.usercontent.google.com', 'doc-0k-3c-docs.googleusercontent.com']:
            self.assertTrue(host_allowed(host, ALLOWED), host)
        self.assertFalse(host_allowed('evil-google.com', ALLOWED))

    def test_disposition_name(self):
        self.assertEqual(url_upload.disposition_name('attachment; filename="dash.png"'), 'dash.png')
        self.assertEqual(url_upload.disposition_name(
            "attachment; filename=\"x.png\"; filename*=UTF-8''%D0%94%D0%B0%D1%88.png"), 'Даш.png')
        self.assertEqual(url_upload.disposition_name('attachment; filename="../../etc/passwd"'), 'passwd')
        self.assertEqual(url_upload.disposition_name(None), '')


class StageTests(unittest.TestCase):
    def test_stage_file_is_verified_and_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UploadStore(Path(directory) / 'uploads')
            source = Path(directory) / 'x.ogg'
            source.write_bytes(b'OggS' + b'\x00' * 100)
            result = stage_file(store, source, 'x.ogg', 'audio/ogg')
            self.assertTrue(result['ready_to_send'])
            self.assertEqual(result['sha256'], hashlib.sha256(source.read_bytes()).hexdigest())
            path, meta = store.verified(result['upload_id'])
            self.assertEqual(path.read_bytes(), source.read_bytes())
            self.assertEqual(meta['mime_type'], 'audio/ogg')


class VoiceConversionTests(unittest.TestCase):
    def test_converts_wav_to_ogg_opus_with_pyav(self):
        import math, struct, wave
        with tempfile.TemporaryDirectory() as directory, patch('url_upload.shutil.which', return_value=None):
            source, target = Path(directory) / 'in.wav', Path(directory) / 'out.ogg'
            with wave.open(str(source), 'wb') as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)
                w.writeframes(b''.join(struct.pack('<h', int(8000*math.sin(i/10))) for i in range(22050)))
            asyncio.run(url_upload.to_voice(source, target))
            self.assertEqual(target.read_bytes()[:4], b'OggS')
            self.assertIn(b'OpusHead', target.read_bytes()[:200])

    def test_non_audio_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, patch('url_upload.shutil.which', return_value=None):
            source = Path(directory) / 'in.mp3'
            source.write_bytes(b'not audio at all' * 50)
            with self.assertRaises(ValueError):
                asyncio.run(url_upload.to_voice(source, Path(directory) / 'out.ogg'))


if __name__ == '__main__':
    unittest.main()


class DriveApiTests(unittest.TestCase):
    def test_file_id(self):
        self.assertEqual(url_upload.drive_file_id('https://drive.google.com/file/d/1AbCdEfGhIjK/view?usp=sharing'), '1AbCdEfGhIjK')
        self.assertEqual(url_upload.drive_file_id('https://drive.google.com/open?id=1AbCdEfGhIjK'), '1AbCdEfGhIjK')
        self.assertEqual(url_upload.drive_file_id('https://example.com/file/d/1AbCdEfGhIjK'), '')

    def test_api_used_when_token_present_and_falls_back(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            creds = Path(d) / 'gdrive-readonly.conf'
            creds.write_text('{}')
            target = Path(d) / 'out'
            url = 'https://drive.google.com/file/d/1AbCdEfGhIjK/view'
            with mock.patch.object(url_upload, 'drive_api_download', return_value=('api', 'image/png', 'a.png')) as api:
                self.assertEqual(url_upload.download(url, url_upload.DEFAULT_HOSTS, target, creds), ('api', 'image/png', 'a.png'))
                api.assert_called_once()
            with mock.patch.object(url_upload, 'drive_api_download', side_effect=PermissionError('403')), \
                 mock.patch.object(url_upload, 'check_url', side_effect=ValueError('public path')):
                with self.assertRaisesRegex(ValueError, 'public path'):
                    url_upload.download(url, url_upload.DEFAULT_HOSTS, target, creds)
            with mock.patch.object(url_upload, 'drive_api_download') as api, \
                 mock.patch.object(url_upload, 'check_url', side_effect=ValueError('public path')):
                with self.assertRaises(ValueError):
                    url_upload.download(url, url_upload.DEFAULT_HOSTS, target, Path(d) / 'missing.conf')
                api.assert_not_called()
