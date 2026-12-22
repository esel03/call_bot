"""Local-only app. The HTTP listener lives on an isolated loopback interface."""
import asyncio
import fcntl
import os
from pathlib import Path
from .isolated import check_network

import uvicorn

from agrobot.web import create_app
from .relay import PORT, SOCKET, proxy

DB = Path("/state/session.sqlite")


def application():
    check_network()
    if DB.is_symlink():
        raise RuntimeError("Unexpected database symlink")
    mode = os.environ.get("AGROBOT_RUNTIME", "web")
    studio = None
    if mode == "voice":
        from .voice import load_studio
        if not Path("/handsets/control").is_socket():
            raise RuntimeError("Internal PBX socket is missing")
        studio = load_studio("/models")
    elif mode != "web":
        raise RuntimeError("Invalid AGROBOT_RUNTIME")
    return create_app(DB, owner_id="local", studio=studio, executor=None,
                      allow_training=bool(studio), allow_stock=bool(studio),
                      dual_config={"mode": "LOCAL_ONLY"})


async def main():
    os.umask(0o077)
    async def connect(reader, writer):
        await proxy(reader, writer, lambda: asyncio.open_connection("127.0.0.1", PORT))

    with open("/state/app.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        api = uvicorn.Server(uvicorn.Config(
            application(), host="127.0.0.1", port=PORT, proxy_headers=False,
            access_log=False, ws="websockets-sansio", ws_max_size=2048,
            ws_max_queue=16, ws_per_message_deflate=False, limit_concurrency=128,
            timeout_graceful_shutdown=6))
        path = Path(SOCKET)
        if path.is_socket() and not path.is_symlink():
            path.unlink()
        async with await asyncio.start_unix_server(connect, path=SOCKET):
            await api.serve()


if __name__ == "__main__":
    asyncio.run(main())
