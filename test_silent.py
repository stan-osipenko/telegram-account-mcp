"""Silent sends ('Send without sound'): every send tool takes silent and passes it to Telegram."""
import unittest
from types import SimpleNamespace as NS

from telethon.tl import functions

import rich
import server

SEND_TOOLS = ('send_message', 'send_rich_message', 'send_file', 'send_checklist', 'forward_messages')


class Capture:
    def __init__(self):
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        return NS()

    def _get_response_message(self, request, result, entity):
        return NS(id=1)


class SilentTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_send_tool_offers_silent(self):
        tools = {t.name: t for t in await server.mcp.list_tools()}
        for name in SEND_TOOLS:
            prop = tools[name].inputSchema['properties'].get('silent')
            self.assertIsNotNone(prop, name)
            self.assertIs(prop.get('default'), False, name)

    async def test_rich_request_carries_silent_flag(self):
        client = Capture()
        await rich.send_rich(client, 'peer', 'hello', 'markdown', silent=True)
        await rich.send_rich(client, 'peer', 'hello', 'markdown')
        loud, = [r for r in client.requests[1:]]
        self.assertIsInstance(client.requests[0], functions.messages.SendMessageRequest)
        self.assertTrue(client.requests[0].silent)
        self.assertFalse(loud.silent)


if __name__ == '__main__':
    unittest.main()
