"""ASGI request boundary. Requires the optional FastAPI and httpx test environment."""

import asyncio
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest

from test_web_reports import history


@unittest.skipUnless(find_spec('fastapi') and find_spec('httpx'), 'Требуется окружение веб-интерфейса')
class StatisticsHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_route_guards_and_validation(self):
        import httpx
        from agrobot.web import create_app

        async def get(url, **options):
            # Bound the in-process request even on hosts that restrict event-loop wakeup sockets.
            task = asyncio.create_task(client.get(url, **options))
            try:
                for _ in range(100):
                    done, _ = await asyncio.wait({task}, timeout=0.05)
                    if done:
                        return task.result()
                self.fail('Запрос статистики не завершился за 5 секунд')
            finally:
                task.cancel()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'api.db'
            reports, cid, _, _ = history(path)
            route = f'/api/campaigns/{cid}/statistics'
            transport = httpx.ASGITransport(app=create_app(path))
            async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1') as client:
                response = await get(route, params={'days': 7})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['days'], 7)
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertEqual((await get(route.replace(cid, 'missing'))).status_code, 404)
                self.assertEqual((await get(route, headers={'origin': 'https://example.org'})).status_code, 403)
                for query in ('days=2', 'days=7&days=7', 'days=07', 'end=2026-02-29', 'end=9999-12-31',
                              'end=0001-01-03', 'end=20260101', 'owner_id=local', 'manager_id=other',
                              'snapshot=true', 'goal_stage=', 'goal_stage=gone', 'end='):
                    with self.subTest(query=query):
                        bad = await get(route + '?' + query)
                        self.assertEqual(bad.status_code, 422)
                        if query.startswith('goal_stage'):
                            self.assertEqual(bad.json()['detail']['path'], 'goal_stage')
                with reports.db(True) as db:
                    db.execute("UPDATE evidence_results SET body='private-marker' WHERE attempt_id='latest'")
                error = await get(route)
                self.assertEqual(error.status_code, 422)
                self.assertNotIn('private-marker', error.text)
            other = httpx.ASGITransport(app=create_app(path, owner_id='other'))
            async with httpx.AsyncClient(transport=other, base_url='http://127.0.0.1') as client:
                self.assertEqual((await get(route)).status_code, 404)
