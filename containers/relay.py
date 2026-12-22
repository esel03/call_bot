"""Relay a private HTTP/WebSocket stream without rewriting Host or Origin."""
import asyncio
from contextlib import suppress

SOCKET = "/ipc/web.sock"
PORT = 18787


async def pipe(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def proxy(reader, writer, connect):
    outgoing = None
    try:
        source, outgoing = await asyncio.wait_for(connect(), 4)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(pipe(reader, outgoing))
            tasks.create_task(pipe(source, writer))
    except* (OSError, TimeoutError):
        pass
    finally:
        for stream in (outgoing, writer):
            if stream is not None:
                stream.close()
                with suppress(OSError, TimeoutError):
                    await asyncio.wait_for(stream.wait_closed(), 2)


async def gateway():
    async def accept(reader, writer):
        await proxy(reader, writer, lambda: asyncio.open_unix_connection(SOCKET))
    async with await asyncio.start_server(accept, "0.0.0.0", PORT) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(gateway())
