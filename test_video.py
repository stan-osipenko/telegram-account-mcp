"""Тесты video.py (view_video): настоящий маленький mp4 собирается PyAV, Telegram подменён."""
import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import av
from PIL import Image as PILImage

import video


def make_mp4(path, seconds=5, fps=10, size=(64, 112)):
    with av.open(str(path), 'w') as out:
        stream = out.add_stream('mpeg4', rate=fps)
        stream.width, stream.height = size
        stream.pix_fmt = 'yuv420p'
        for i in range(seconds * fps):
            shade = int(255 * i / (seconds * fps))
            frame = av.VideoFrame.from_image(PILImage.new('RGB', size, (shade, shade, shade)))
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)


class FakeMCP:
    def tool(self, **_):
        return lambda fn: fn


class Client:
    def __init__(self, message, source):
        self.message, self.source, self.downloads = message, source, 0

    async def get_messages(self, entity, ids):
        return self.message

    async def download_media(self, message, file):
        self.downloads += 1
        Path(file).write_bytes(Path(self.source).read_bytes())


def message(mime='video/mp4', size=1000):
    return SimpleNamespace(id=7, chat_id=-100, edit_date=None, photo=None, action=None,
                           document=SimpleNamespace(id=42), peer_id=None,
                           file=SimpleNamespace(mime_type=mime, size=size, name='clip.mp4'))


class VideoPlanTest(unittest.TestCase):
    def test_one_frame_per_second_capped_and_split(self):
        self.assertEqual(len(video.plan_times(36, 36)), 36)
        self.assertEqual(len(video.plan_times(600, 36)), 36)
        self.assertEqual(video.plan_times(0, 36), [0.0])
        sheets = video.split_sheets(video.plan_times(36, 36))
        self.assertEqual([len(s) for s in sheets], [12, 12, 12])
        self.assertEqual(len(video.split_sheets(video.plan_times(5, 36))), 3)
        self.assertLessEqual(max(len(s) for s in video.split_sheets(video.plan_times(900, 72))), 24)

    def test_grids(self):
        self.assertEqual(video.grid_for(6), (3, 2))
        self.assertEqual(video.grid_for(12), (4, 3))
        self.assertEqual(video.grid_for(24), (6, 4))
        with self.assertRaises(ValueError):
            video.grid_for(25)


class ViewVideoTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.private = Path(self.tmp.name)
        self.mp4 = self.private / 'source.mp4'
        make_mp4(self.mp4)
        self.message = message()
        self.client = Client(self.message, self.mp4)

        @asynccontextmanager
        async def telegram():
            yield self.client

        import admin_tools
        self._orig = admin_tools.require_message_chat
        admin_tools.require_message_chat = lambda m, c: None
        self.view = video.register_video_tools(FakeMCP(), self.private, telegram, None)

    async def asyncTearDown(self):
        import admin_tools
        admin_tools.require_message_chat = self._orig
        self.tmp.cleanup()

    async def test_sheets_with_times_and_cache(self):
        result = await self.view(-100, 7)
        meta = json.loads(result[0])
        self.assertEqual(meta['mode'], 'sheets')
        self.assertAlmostEqual(meta['duration'], 5, delta=0.5)
        self.assertEqual(meta['frames'], 5)
        self.assertEqual(sum(len(s['frame_seconds']) for s in meta['sheets']), 5)
        self.assertTrue(all(img.data[:2] == b'\xff\xd8' for img in result[1:]))
        self.assertTrue(1 <= len(result) - 1 <= 3)
        await self.view(-100, 7, max_frames=3)
        self.assertEqual(self.client.downloads, 1)      # second call served from private/attachments

    async def test_single_frame_at_seconds(self):
        result = await self.view(-100, 7, at_seconds=2.5)
        meta = json.loads(result[0])
        self.assertEqual(meta['mode'], 'frame')
        self.assertAlmostEqual(meta['frame_seconds'], 2.5, delta=0.2)
        self.assertEqual(meta['frame_size'], [64, 112])
        self.assertEqual(len(result), 2)
        with self.assertRaises(ValueError):
            await self.view(-100, 7, at_seconds=99)

    async def test_rejects_non_video_and_bad_args(self):
        self.client.message = message(mime='image/jpeg')
        with self.assertRaisesRegex(ValueError, 'no video'):
            await self.view(-100, 7)
        with self.assertRaises(ValueError):
            await self.view(-100, 7, max_frames=0)
        self.client.message = message(size=40 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, '32 MiB'):
            await self.view(-100, 7)


if __name__ == '__main__':
    unittest.main()
