"""Private AudioSocket switch for local-only browser calls. No SIP dial target."""
import asyncio
import os
import pwd
import socket
import struct
from contextlib import suppress
from pathlib import Path

CONTROL = Path('/run/agrobot-handsets/control')
PORTS = {b'P': 19054, b'B': 19055}
PAIRS = {}
OWNER = pwd.getpwnam('agrobot').pw_uid


class Pair:
    def __init__(self):
        self.ends = {}
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()

    def close(self):
        for _, writer in self.ends.values():
            writer.close()
        self.closed.set()


async def pump(reader, writer):
    while data := await reader.read(8192):
        writer.write(data)
        await asyncio.wait_for(writer.drain(), 2)


async def start(key, pair):
    copies = []
    try:
        # Only the random 128-bit identifier is ever supplied to the PBX.
        ext = key.hex()
        cmd = f'channel originate Local/{ext}@agrobot-web-subscriber/n extension {ext}@agrobot-web-robot'
        process = await asyncio.create_subprocess_exec(
            '/usr/sbin/asterisk', '-C', '/etc/agrobot-sip/asterisk.conf', '-rx', cmd,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL)
        try:
            if await asyncio.wait_for(process.wait(), 5):
                return
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        await asyncio.wait_for(pair.ready.wait(), 8)
        for role in PORTS:
            client, pbx = pair.ends[role], pair.ends[b'A'+role]
            client[1].write(b'K')
            for reader, writer in ((client[0], pbx[1]), (pbx[0], client[1])):
                copies.append(asyncio.create_task(pump(reader, writer)))
        await asyncio.wait(copies, timeout=305, return_when=asyncio.FIRST_COMPLETED)
    except (TimeoutError, OSError):
        print('Browser phone: PBX connection failed', flush=True)
    finally:
        pair.close()
        for task in copies:
            task.cancel()
        await asyncio.gather(*copies, return_exceptions=True)


async def accept(reader, writer, pbx_role=None):
    pair = None
    try:
        async with asyncio.timeout(4):
            if pbx_role is None:
                cred = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                if struct.unpack('3i', cred)[1] != OWNER:
                    return
                role = await reader.readexactly(1)
                if role not in PORTS:
                    return
            else:
                if await reader.readexactly(3) != b'\x01\x00\x10':
                    return
                role = b'A'+pbx_role
            key = await reader.readexactly(16)
        if key not in PAIRS:
            if pbx_role is not None or len(PAIRS) >= 3:
                return
            PAIRS[key] = Pair()
        candidate = PAIRS[key]
        if (role in candidate.ends or candidate.closed.is_set()
                or pbx_role and not PORTS.keys() <= candidate.ends.keys()):
            return
        pair = candidate
        pair.ends[role] = reader, writer
        if len(pair.ends) == 4:
            pair.ready.set()
        if len(pair.ends) == 2:
            await start(key, pair)
        else:
            if len(pair.ends) == 1:
                await asyncio.wait_for(pair.ready.wait(), 22)
            await asyncio.wait_for(pair.closed.wait(), 315)
    except (TimeoutError, asyncio.IncompleteReadError, OSError):
        pass
    finally:
        if pair:
            pair.close()
            if PAIRS.get(key) is pair:
                del PAIRS[key]
        writer.close()


async def main():
    if CONTROL.is_socket():
        CONTROL.unlink()
    ports = [await asyncio.start_server(lambda r, w, side=role: accept(r, w, side),
                                        '127.0.0.1', port, limit=16384)
             for role, port in PORTS.items()]
    async with await asyncio.start_unix_server(accept, CONTROL, limit=16384) as control:
        CONTROL.chmod(0o660)
        await asyncio.gather(*(s.serve_forever() for s in [control, *ports]))


if __name__ == '__main__':
    asyncio.run(main())
