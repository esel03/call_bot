"""Send synthetic PCM across both Local legs of the PBX, without SIP or real numbers."""
import asyncio
import math
import os
from pathlib import Path
import secrets
import struct
import sys

PORT = '/handsets/control' if Path('/handsets').is_dir() else '/run/agrobot-handsets/control'
HEADER = b'\x10\x01\x40'
SAMPLES = 160
FREQ = {'P': 600, 'B': 1050}


def tone(hz):
    return struct.pack('<160h', *(round(5400 * math.sin(2 * math.pi * hz * i / 8000))
                                  for i in range(SAMPLES)))


def energy(block, hz):
    values = struct.unpack('<160h', block)
    angle = 2 * math.pi * hz / 8000
    return abs(sum(value * complex(math.cos(angle*i), math.sin(angle*i))
                   for i, value in enumerate(values))) / SAMPLES


async def answer(side, uid, seen, both):
    reader, writer = await asyncio.open_unix_connection(PORT)
    send_task = None
    other = 'B' if side == 'P' else 'P'

    async def send():
        frame = HEADER + tone(FREQ[side])
        while True:
            writer.write(frame)
            await writer.drain()
            await asyncio.sleep(.020)

    try:
        writer.write(side.encode('ascii') + uid)
        await writer.drain()
        if await reader.readexactly(1) != b'K':
            raise RuntimeError('No paired PBX connections')
        send_task = asyncio.create_task(send())
        pcm = bytearray()
        while seen[side] < 8:
            typ, size = struct.unpack('!BH', await reader.readexactly(3))
            if typ != 16 or not 0 < size <= 4096 or size % 2:
                raise RuntimeError(f'Unexpected AudioSocket frame {typ}, size {size}')
            pcm.extend(await reader.readexactly(size))
            while len(pcm) >= 320:
                block = pcm[:320]
                del pcm[:320]
                incoming = energy(block, FREQ[other])
                if incoming > 600 and incoming > 5 * energy(block, FREQ[side]):
                    seen[side] += 1
        # Keep each transmitter alive until both receivers verified the other tone.
        if min(seen.values()) >= 8:
            both.set()
        await both.wait()
    finally:
        if send_task:
            send_task.cancel()
            await asyncio.gather(send_task, return_exceptions=True)
        writer.close()
        await asyncio.gather(writer.wait_closed(), return_exceptions=True)


async def main():
    if len(sys.argv) != 1:
        raise SystemExit('This probe accepts no dial targets and no arguments')
    if os.getuid() == 0:
        raise SystemExit('Run this probe as the configured app user')
    if not Path(PORT).is_socket():
        raise SystemExit('Missing handsets/control socket')
    uid, seen, both = secrets.token_bytes(16), {'P': 0, 'B': 0}, asyncio.Event()
    async with asyncio.timeout(16):
        await asyncio.gather(*(answer(side, uid, seen, both) for side in seen))
    if min(seen.values()) < 8:
        raise SystemExit('Bidirectional PCM not confirmed')
    print('PASS Local / AudioSocket / 8000 Hz / PCM16 LE, received frames:', seen)


if __name__ == '__main__':
    asyncio.run(main())
