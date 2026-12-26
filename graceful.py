"""Quick, clean stop of the web server.

An open long poll (/wait/...) keeps uvicorn's graceful shutdown waiting until systemd or supervisord kills the
process, and the client sees a torn answer. Here `on_stop` runs first (it ends the waits with a complete
answer), and everything else gets GRACE_SECONDS. supervisord kills after 10 s by default: stay below it."""
import logging
import sys

import uvicorn

GRACE_SECONDS = 6


class Server(uvicorn.Server):
    def __init__(self, config, on_stop):
        super().__init__(config)
        self.on_stop = on_stop

    async def shutdown(self, sockets=None):
        try:
            self.on_stop()
        except Exception:  # noqa: BLE001 - never let it keep the server from stopping
            logging.getLogger(__name__).exception('on_stop failed')
        await super().shutdown(sockets)


def serve(app, on_stop, **options):
    """uvicorn.run with on_stop and a limit for the graceful shutdown."""
    server = Server(uvicorn.Config(app, timeout_graceful_shutdown=GRACE_SECONDS, **options), on_stop)
    server.run()
    if not server.started:
        sys.exit(3)          # as uvicorn.run does: the service manager must see a failed start
