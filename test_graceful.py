"""A stop with open waits is quick and every client gets a complete answer. Real sockets on 127.0.0.1."""
import asyncio
import json
import time
import unittest

import uvicorn

import graceful
from reply_wait import WaitStore, create_wait_app
from test_reply_wait import BASE, make, spec


async def get(port, path):
    reader, writer = await asyncio.open_connection('127.0.0.1', port)
    writer.write(f'GET {path} HTTP/1.1\r\nHost: x\r\n\r\n'.encode())
    raw = await reader.read()
    writer.close()
    return raw


class GracefulTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, app, on_stop):
        config = uvicorn.Config(app, host='127.0.0.1', port=0, log_level='critical', lifespan='off',
                                timeout_graceful_shutdown=1)
        server = graceful.Server(config, on_stop)
        task = asyncio.ensure_future(server._serve())
        while not server.started:
            await asyncio.sleep(0.01)
        return server, task, server.servers[0].sockets[0].getsockname()[1]

    async def test_open_waits_get_a_whole_answer_and_keep_their_place(self):
        clock, world, ctx = make()
        ctx.sleep = lambda seconds: asyncio.sleep(0.01)
        store = WaitStore(BASE, clock)
        sub_id, sub_url, _ = store.subscribe(spec({1: 10}), 24)
        _, once_url, _ = store.create(spec({2: 20}), 60)
        app = create_wait_app(store, ctx)
        server, task, port = await self.start(app, app.close)
        clients = [asyncio.ensure_future(get(port, url[len(BASE):])) for url in (sub_url, once_url)]
        while len(store.running) < 2:
            await asyncio.sleep(0.01)
        begun = time.monotonic()
        server.should_exit = True
        answers = await asyncio.wait_for(asyncio.gather(*clients), 5)
        await asyncio.wait_for(task, 5)
        self.assertLess(time.monotonic() - begun, 1)
        for raw in answers:
            self.assertTrue(raw.endswith(b'0\r\n\r\n'))                      # chunked body is complete
            payload = json.loads(raw[raw.index(b'{'):raw.rindex(b'}') + 1])
            self.assertEqual(payload['status'], 'restarting')
            self.assertIn('restarting', payload['next'])
        self.assertEqual(list(store.waits), [sub_id])
        self.assertEqual(store.waits[sub_id]['spec']['after'], {'1': 10})
        self.assertFalse(store.waits[sub_id]['connected'])
        self.assertEqual(store.waits[sub_id]['history'][-1]['result'], 'answer sent: restarting')
        with self.assertRaisesRegex(Exception, 'restarting'):
            store.claim(sub_id, sub_url.rsplit('/', 1)[1])

    async def test_other_long_requests_are_cut_and_a_broken_hook_does_not_matter(self):
        async def endless(scope, receive, send):
            await asyncio.Event().wait()

        def broken():
            raise RuntimeError('hook')
        server, task, port = await self.start(endless, broken)
        client = asyncio.ensure_future(get(port, '/'))
        await asyncio.sleep(0.1)
        begun = time.monotonic()
        server.should_exit = True
        with self.assertLogs('graceful', 'ERROR'):
            await asyncio.wait_for(task, 5)
        self.assertLess(time.monotonic() - begun, 3)
        await asyncio.wait_for(client, 2)


if __name__ == '__main__':
    unittest.main()
