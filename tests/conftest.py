from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
import trustme
from hypercorn.asyncio import serve
from hypercorn.config import Config


@pytest.fixture
def serve_app(tmp_path):
    @asynccontextmanager
    async def start(app, *, tls=False):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        config = Config()
        config.bind = [f"127.0.0.1:{port}"]
        config.accesslog = None
        config.errorlog = None
        config.graceful_timeout = 1
        if tls:
            ca = trustme.CA()
            cert = ca.issue_cert("localhost")
            ca.cert_pem.write_to_path(tmp_path / "ca.pem")
            cert.cert_chain_pems[0].write_to_path(tmp_path / "server.pem")
            cert.private_key_pem.write_to_path(tmp_path / "server.key")
            config.certfile = str(tmp_path / "server.pem")
            config.keyfile = str(tmp_path / "server.key")
        stop = asyncio.Event()
        task = asyncio.create_task(serve(app, config, shutdown_trigger=stop.wait))
        try:
            for _ in range(100):
                if task.done():
                    await task
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    await writer.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.01)
            else:
                raise RuntimeError("The test server did not start.")
            scheme = "https" if tls else "http"
            yield f"{scheme}://localhost:{port}"
        finally:
            stop.set()
            await asyncio.wait_for(task, 5)

    return start
