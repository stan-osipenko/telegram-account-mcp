"""notify_owner: fixed recipient, no token in errors, only on instances that have a bot."""
import json
import tempfile
import unittest
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

import owner_bot


class OwnerBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.private = Path(self.dir.name)
        self.requests, self.answer = [], lambda request: httpx.Response(200, json={'ok': True, 'result': {
            'message_id': 7, 'from': {'username': 'some_bot'}, 'text': 'x'}})

    def tearDown(self):
        self.dir.cleanup()

    def tool(self):
        async def once(request_id, payload, operation):
            return await operation()

        def handle(request):
            request.read()
            self.requests.append(request)
            return self.answer(request)

        data = self.private / 'data'
        data.write_bytes(b'%PDF-1')

        class Store:
            def for_send(self, upload_id):
                return data, {'filename': 'a.pdf', 'mime_type': 'application/pdf'}

            async def deliver(self, upload_id, mutate_once, request_id, payload, send):
                return await mutate_once(request_id, payload, send)
        return owner_bot.register_owner_bot_tool(FastMCP('t'), self.private, Store(), once, None,
                                                 httpx.MockTransport(handle))

    def configure(self):
        (self.private / 'bot.env').write_text('BOT_TOKEN=1:SECRET\n')
        (self.private / 'owner-bot.json').write_text(json.dumps(
            {'owner_id': 42, 'bot_env': str(self.private / 'bot.env')}))

    async def test_absent_without_config(self):
        self.assertIsNone(self.tool())

    async def test_text_goes_to_the_owner(self):
        self.configure()
        result = await self.tool()('<b>hi</b>', 'request-1', silent=True)
        self.assertEqual((result['bot_message_id'], result['from_bot']), (7, 'some_bot'))
        self.assertNotIn('SECRET', json.dumps(result))
        form = httpx.QueryParams(self.requests[0].content.decode())
        self.assertEqual((form['chat_id'], form['parse_mode'], form['disable_notification']), ('42', 'HTML', 'true'))

    async def test_file(self):
        self.configure()
        await self.tool()('caption', 'request-2', upload_id='u')
        self.assertTrue(self.requests[0].url.path.endswith('/sendDocument'))
        self.assertIn(b'a.pdf', self.requests[0].content)

    async def test_errors_hide_the_token(self):
        self.configure()
        self.answer = lambda r: httpx.Response(400, json={'ok': False, 'description': "can't parse entities"})
        with self.assertRaisesRegex(ValueError, 'parse entities') as caught:
            await self.tool()('<b', 'request-3')
        self.assertNotIn('SECRET', str(caught.exception))

        def broken(request):
            raise httpx.ConnectError(str(request.url))
        self.answer = broken
        with self.assertRaises(RuntimeError) as caught:
            await self.tool()('hi', 'request-4')
        self.assertNotIn('SECRET', str(caught.exception))

    async def test_limits(self):
        self.configure()
        for text, extra in (('', {}), ('x' * 4097, {'parse_mode': 'plain'}), ('x' * 1025, {'parse_mode': 'plain', 'upload_id': 'u'})):
            with self.assertRaises(ValueError):
                await self.tool()(text, 'request-5', **extra)
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
