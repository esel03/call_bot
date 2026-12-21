"""Three real internal calls on a disposable campaign. No SIP destination."""
import asyncio
import json
import os
from pathlib import Path
import urllib.error
import urllib.request
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

ORIGIN = 'http://127.0.0.1:8765'
WS = 'ws://127.0.0.1:8765/phone-test/ws'
NUMBERS = ['+12025550103', '+12025550104', '+12025550105']


async def main():
    key = Path(os.environ['TEST_ENTRY']).read_text().strip()
    assert key.startswith('cookie:')
    base = '/api/campaigns/'+os.environ['TEST_CAMPAIGN']+'/browser-phone'
    csrf = ''

    def api(path, body=None, expected=200):
        headers = {'Origin': ORIGIN, 'Cookie': 'agrobot_owner_session='+key[7:],
                   'X-CSRF-Token': csrf, 'Content-Type': 'application/json'}
        data = json.dumps(body).encode() if body is not None else None
        try:
            with urllib.request.urlopen(urllib.request.Request(ORIGIN+path, data, headers), timeout=12) as res:
                assert res.status == expected
                return json.load(res)
        except urllib.error.HTTPError as error:
            assert error.code == expected, error.code

    csrf = api('/api/tree')['csrf']
    for origin in [None, 'https://unauthorized.invalid']:
        try:
            async with connect(WS, origin=origin, proxy=None):
                raise AssertionError('Invalid Origin accepted')
        except InvalidStatus as denied:
            assert denied.response.status_code == 403
    clients = []
    try:
        for i, number in enumerate(NUMBERS):
            client = await connect(WS, origin=ORIGIN, proxy=None, compression=None, max_queue=512)
            clients.append(client)
            raw = '+1 (202) 555-0103' if not i else number
            await client.send(json.dumps(dict(op='register', number=raw)))
            event = json.loads(await client.recv())
            assert event['state'] == 'ready' and event['number'] == number
        before = api(base)
        targets = {v['phone']: v['contact_id'] for v in before['contacts'] if v['status'] == 'ready'}
        assert set(targets) == set(NUMBERS)
        body = dict(command_id=uuid4().hex, confirm=True, contact_ids=[targets[n] for n in NUMBERS],
                    config_version=before['config_version'], manager_version=before['manager_version'])
        api(base, dict(body, confirm=False), 422)
        api(base, dict(body, config_version=-1), 409)
        api(base, dict(body, contact_ids=[targets[NUMBERS[0]]]*2), 422)
        api(base, dict(body, contact_ids=[-99]), 409)
        first = api(base, body)
        assert len(first['calls']) == len(before['calls'])+3
        assert api(base, body)['calls'] == first['calls']
        api(base, dict(body, command_id=uuid4().hex), 409)
        rings = [json.loads(await client.recv()) for client in clients]
        assert [x['number'] for x in rings] == NUMBERS and len({x['call_id'] for x in rings}) == 3
        await clients[0].send(json.dumps(dict(op='reject', call_id=rings[1]['call_id'])))
        for client, ring in zip(clients, rings):
            await client.send(json.dumps(dict(op='answer', call_id=ring['call_id'])))
            assert json.loads(await client.recv())['state'] == 'connected'

        async def hear(client):
            n = 0
            while n < 20:
                packet = await client.recv()
                assert type(packet) == bytes and len(packet) == 320, 'Missing voice'
                n += int(any(packet))
            return n

        counts = await asyncio.wait_for(asyncio.gather(*(hear(c) for c in clients)), 28)
        assert sum(x['active'] for x in api(base)['calls']) == 3
        await clients[0].close()
        await asyncio.sleep(.8)
        status = {x['call_id']: x['status'] for x in api(base)['calls']}
        assert [status[x['call_id']] for x in rings] == ['disconnected', 'connected', 'connected']
        for c, ring in zip(clients[1:], rings[1:]):
            await c.send(json.dumps(dict(op='hangup', call_id=ring['call_id'])))
        await asyncio.sleep(.8)
        assert not any(x['active'] for x in api(base)['calls'])
        print(json.dumps(dict(simultaneous=3, voiced_packets=counts, idempotent=True,
                              isolated=True, wrong_origin_denied=True, validation=True)))
    finally:
        await asyncio.gather(*(c.close() for c in clients))


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(main(), 65))
