"""telegram(): a hung call must not freeze the connector (wait and hold limits, connection reset)."""
import asyncio
import unittest
from unittest.mock import patch

import server


class Client:
    def __init__(self):
        self.disconnects = 0
    def is_connected(self): return True
    async def connect(self): pass
    async def disconnect(self): self.disconnects += 1


class TelegramLockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = Client()
        self.patches = [patch.object(server, 'CLIENT', self.client), patch.object(server, 'LOCK', asyncio.Lock()),
                        patch.object(server, 'HOLD_LIMIT', 0.2), patch.object(server, 'WAIT_LIMIT', 0.1)]
        for p in self.patches: p.start()

    async def asyncTearDown(self):
        for p in self.patches: p.stop()

    async def test_hung_call_is_cancelled_and_connection_reset(self):
        with self.assertRaisesRegex(ValueError, 'did not answer'):
            async with server.telegram():
                await asyncio.sleep(5)
        self.assertEqual(self.client.disconnects, 1)
        self.assertFalse(server.LOCK.locked())
        async with server.telegram() as client:      # the next call works
            self.assertIs(client, self.client)

    async def test_waiting_behind_a_busy_call_fails_fast(self):
        async def holder():
            async with server.telegram():
                await asyncio.sleep(0.15)
        task = asyncio.create_task(holder())
        await asyncio.sleep(0.01)
        with self.assertRaisesRegex(ValueError, 'busy'):
            async with server.telegram():
                pass
        await task
        self.assertFalse(server.LOCK.locked())

    async def test_inner_timeouts_and_errors_pass_through(self):
        with self.assertRaises(TimeoutError):
            async with server.telegram():
                raise TimeoutError('inner')
        with self.assertRaises(KeyError):
            async with server.telegram():
                raise KeyError('x')
        self.assertEqual(self.client.disconnects, 0)
        self.assertFalse(server.LOCK.locked())


if __name__ == '__main__':
    unittest.main()
