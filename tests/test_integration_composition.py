"""Integrated entrypoint, pinned publication and management access regressions."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.main import create_app
from app.session import Services
from integration.contracts import CallScope
from integration.dialogue import DialogueController
from integration.runtime import IntegrationRuntime


SETTINGS = Settings(stream_audio=True, server_vad=True, llm_model='gigachat4', tts_provider='qwen')
SERVICES = Services(None, None, None)


def environment(path, **extra):
    return dict(CALL_BOT_DB=str(path / 'live.sqlite'), CALL_BOT_TEST_DB=str(path / 'test.sqlite'),
                CALL_BOT_OWNER='owner', CALL_BOT_MODE='observation', CALL_BOT_ADMIN_HOSTS='',
                CALL_BOT_ADMIN_PASSWORD='', CALL_BOT_ADMIN_USER='admin', CALL_BOT_PUBLIC_DEMO='false',
                CALL_BOT_SEED_AGRO='false',
                DEEPSEEK_API_KEY='', **extra)


def scope_for(snapshot, attempt):
    return CallScope(owner_id=snapshot.owner_id, manager_id=snapshot.manager_id, campaign_id=snapshot.campaign_id,
                     snapshot_id=snapshot.snapshot_id, attempt_id=attempt, session_id=uuid4().hex,
                     mode='browser_test', config_version=snapshot.config_version,
                     manager_version=snapshot.manager_version)


def publish(reports, manager, campaign):
    preview = reports.preview(campaign['id'], campaign['version'], manager['version'])
    return reports.publish(campaign['id'], preview['token'], uuid4().hex)


class CompositionTests(unittest.TestCase):
    def test_selected_entrypoint_does_not_import_legacy_voice_or_register_old_routes(self):
        """Use clean interpreters so independent legacy compatibility tests do not alter sys.modules."""
        code = '''
import asyncio, json, os, sys
from pathlib import Path
from app.config import Settings
from app.session import Services
from integration.runtime import IntegrationRuntime
settings = Settings(stream_audio=True, server_vad=True, llm_model='gigachat4', tts_provider='qwen')
async def main():
    runtime = IntegrationRuntime(Path(os.environ['CALL_BOT_DB']), Services(None, None, None), settings, lambda: object())
    forbidden = {
        'agrobot.qwen','agrobot.qwen_batch','agrobot.qwen_schedule','agrobot.line_piper',
        'agrobot.voice_experiment_models','agrobot.local_dialogue','agrobot.speech',
        'agrobot.line_session_voice','agrobot.voice_completion','agrobot.audio_pipeline',
        'agrobot.dual','agrobot.dual_line','agrobot.dual_plan','agrobot.dual_dialogue',
        'agrobot.api_studio','agrobot.api_studio_prices','agrobot.api_studio_stock',
        'agrobot.line_speed','agrobot.speed_settings','agrobot.live_prefix','agrobot.early_synthesis',
    }
    assert not (forbidden & set(sys.modules)), sorted(forbidden & set(sys.modules))
    routes = {route.path for route in runtime.management.routes if hasattr(route,'path')}
    assert '/api/tree' in routes
    assert not any('/dual' in p or '/speed' in p or '/transcribe' in p or '/dialogue' in p or '/training' in p or '/stock' in p for p in routes)
    assert runtime.reports.dual is None
    if runtime.live is not None:
        assert runtime.live.executor._unified_plan and runtime.live.executor._dual is None
        assert callable(runtime.live.executor._finish_one)
    print(json.dumps({'mode':runtime.mode,'legacy_modules':[],'legacy_routes':[],'routes':len(routes)}))
asyncio.run(main())
'''
        for mode in ('observation', 'live'):
            with self.subTest(mode=mode), TemporaryDirectory() as work:
                env = dict(os.environ, **environment(Path(work)))
                env.update(CALL_BOT_MODE=mode, CALL_BOT_ARI_URL='http://127.0.0.1:8088/ari',
                           CALL_BOT_ARI_APP='call-bot', CALL_BOT_ARI_TRUNK='fixture',
                           CALL_BOT_ARI_USER='fixture', CALL_BOT_ARI_PASSWORD='fixture',
                           CALL_BOT_ALLOWED_TARGETS='+12025550123')
                result = subprocess.run([sys.executable, '-c', code], env=env,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['mode'], mode)

    def test_unified_admission_no_legacy_individual_model_or_nonempty_plan_required(self):
        from agrobot.autonomous import _policy
        from agrobot.dialog_plan import _prepare
        scope = {'owner_id':'o','campaign_id':'c','run_id':'r'}
        snapshot = {'campaign_id':'c', 'blocks': {'dialogue': {'individual_required': True}, 'schema': {'fields': []}}}
        gate = {'allowed':False, 'reason':'local_only'}
        legacy = _prepare(gate, _policy(scope, snapshot), None, scope, snapshot, 1)
        self.assertEqual(legacy['status'], 'held')
        unified = _prepare(gate, _policy(scope, snapshot, unified=True), None, scope, snapshot, 1)
        self.assertEqual(unified['status'], 'ready')
        self.assertEqual(unified['plan'], {'facts':[], 'questions':[], 'unified_controller':True})

    def test_legacy_optional_web_assets_and_compatibility_remain_available(self):
        from agrobot.line_session import LineFlow, VoiceCompletion
        from agrobot.web import create_app as legacy_app
        self.assertEqual(LineFlow.__name__, 'LineFlow')
        self.assertEqual(VoiceCompletion.__name__, 'VoiceCompletion')
        with TemporaryDirectory() as work:
            app = legacy_app(Path(work) / 'legacy.sqlite')
            with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 12345)) as client:
                self.assertEqual(client.get('/static/dual_profile.js').status_code, 200)
                self.assertEqual(client.get('/static/speed_settings.js').status_code, 200)
                self.assertIn('/api/campaigns/{cid}/dialogue', {route.path for route in app.routes})

    def test_integrated_management_auth_origin_csrf_and_scoped_socket(self):
        with TemporaryDirectory() as work, patch.dict(os.environ, environment(Path(work))):
            with patch.dict(os.environ, {'CALL_BOT_ADMIN_HOSTS':'manager.example', 'CALL_BOT_ADMIN_PASSWORD':'fixture-pass'}):
                app = create_app(SETTINGS, SERVICES, lambda: object())
                with TestClient(app, base_url='https://manager.example', client=('127.0.0.1', 12345)) as client:
                    self.assertEqual(client.get('/health').status_code, 200)
                    self.assertEqual(client.get('/').status_code, 200)  # Original Wiki UI.
                    self.assertEqual(client.get('/manager').status_code, 401)
                    self.assertEqual(client.get('/api/diagnostics').status_code, 401)
                    async def diagnostics():
                        return {'providers': {'llm': 'ready'}, 'queue': {'mode': 'observation'}}
                    app.state.integration.diagnostics = diagnostics
                    auth = ('admin','fixture-pass')
                    manager_page = client.get('/manager', auth=auth)
                    self.assertEqual(manager_page.status_code, 200)
                    navigation = {'sec-fetch-site':'cross-site', 'sec-fetch-mode':'navigate',
                                  'sec-fetch-dest':'document'}
                    self.assertEqual(client.get('/manager', auth=auth, headers=navigation).status_code, 200)
                    self.assertEqual(client.get('/api/tree', auth=auth, headers=navigation).status_code, 403)
                    self.assertEqual(client.get('/manager', auth=auth,
                        headers={**navigation, 'sec-fetch-dest':'iframe'}).status_code, 403)
                    diagnostic = client.get('/api/diagnostics', auth=auth)
                    self.assertEqual(diagnostic.status_code, 200)
                    self.assertEqual(set(diagnostic.json()), {'providers','queue'})
                    self.assertIn('/static/app.js', manager_page.text)
                    self.assertEqual(client.get('/static/app.js', auth=auth).status_code, 200)
                    self.assertEqual(client.get('/static/geist-cyrillic-wght-normal.woff2', auth=auth).status_code, 200)
                    self.assertEqual(client.get('/static/dual_profile.js', auth=auth).status_code, 404)
                    tree = client.get('/api/tree', auth=auth).json()
                    csrf = {'x-csrf-token':tree['csrf']}
                    body = {'name':'Тест','template':'agro'}
                    self.assertEqual(client.post('/api/managers', auth=auth, json=body).status_code, 403)
                    self.assertEqual(client.post('/api/managers', auth=auth, json=body, headers={**csrf,'origin':'https://foreign.example'}).status_code, 403)
                    created = client.post('/api/managers', auth=auth, json=body, headers={**csrf,'origin':'https://manager.example'})
                    self.assertEqual(created.status_code, 200, created.text)
                    mid = created.json()['id']
                    campaign = client.post(f'/api/managers/{mid}/campaigns', auth=auth,
                        json={'name':'Тест','template':'agro'},headers=csrf).json()
                    with self.assertRaises(WebSocketDisconnect) as denied:
                        with client.websocket_connect(f'/ws/campaign/{campaign["id"]}', headers={'origin':'https://foreign.example'}):
                            pass
                    self.assertEqual(denied.exception.code, 1008)
                    with self.assertRaises(WebSocketDisconnect) as denied:
                        with client.websocket_connect('/ws/campaign/nonexistent', headers={'origin':'https://manager.example'}):
                            pass
                    self.assertEqual(denied.exception.code, 1008)
                    routes = {route.path for route in app.routes}
                    self.assertTrue({'/ws','/ws/v2','/ws/v3','/ws/campaign/{cid}'} <= routes)

    def test_explicit_public_demo_supports_anonymous_management_and_preserves_origin_checks(self):
        with TemporaryDirectory() as work, patch.dict(os.environ, environment(Path(work))):
            with patch.dict(os.environ, {'CALL_BOT_ADMIN_HOSTS':'manager.example',
                                         'CALL_BOT_PUBLIC_DEMO':'true', 'CALL_BOT_ADMIN_PASSWORD':'fixture-pass'}):
                app = create_app(SETTINGS, SERVICES, lambda: object())
                with TestClient(app, base_url='https://manager.example', client=('127.0.0.1', 12345)) as client:
                    page = client.get('/manager', headers={'sec-fetch-site':'cross-site',
                                      'sec-fetch-mode':'navigate', 'sec-fetch-dest':'document'})
                    self.assertEqual(page.status_code, 200)
                    self.assertNotIn('set-cookie', page.headers)
                    self.assertEqual(client.get('/static/app.js').status_code, 200)
                    self.assertEqual(client.get('/campaign-test').status_code, 200)
                    tree = client.get('/api/tree').json()
                    body = {'name':'Публичный тест','template':'agro'}
                    self.assertEqual(client.post('/api/managers', json=body).status_code, 403)
                    csrf = {'x-csrf-token':tree['csrf']}
                    self.assertEqual(client.post('/api/managers', json=body,
                        headers={**csrf,'origin':'https://foreign.example'}).status_code, 403)
                    self.assertEqual(client.post('/api/managers', json=body,
                        headers={**csrf,'origin':'https://manager.example'}).status_code, 200)
                    self.assertEqual(client.get('/api/tree', headers={'host':'foreign.example'}).status_code, 401)


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_during_call_preserves_snapshot_and_kb_across_two_campaigns(self):
        with TemporaryDirectory() as work, patch.dict(os.environ, environment(Path(work))):
            runtime = IntegrationRuntime(Path(work) / 'live.sqlite', SERVICES, SETTINGS, lambda: object())
            reports = runtime.reports
            manager = reports.create_manager('Первый менеджер', 'agro')
            campaign = reports.create_campaign(manager['id'], 'Кампания', 'agro')
            reports.save_knowledge(campaign['id'], campaign['knowledge_version'],
                [{'id':'doc','format':'markdown','content':'Регламент содержит старую версию инструкции.','commercial':False}])
            campaign = publish(reports, manager, reports.campaign(campaign['id']))
            old = runtime.snapshot(campaign['id'])
            old_scope = scope_for(old, 'first')
            controller = DialogueController(old, old_scope, effects=runtime.action_port(old_scope, old),
                                            initial_card={'enterprise':'Тест'})
            opening = await controller.start_call()
            self.assertIn('Что есть в продаже сейчас?', opening.text)
            await controller.on_delivery(opening.response_id)

            second_campaign = reports.create_campaign(manager['id'], 'Другая кампания', 'agro')
            second_campaign = publish(reports, manager, second_campaign)
            other = runtime.snapshot(second_campaign['id'])
            other_scope = scope_for(other, 'other')
            other_controller = DialogueController(other, other_scope, effects=runtime.action_port(other_scope, other),
                                                  initial_card={'enterprise':'Другой контакт'})
            await other_controller.on_delivery((await other_controller.start_call()).response_id)

            edited = reports.campaign(campaign['id'])
            next(field for field in edited['blocks']['schema']['fields'] if field['key'] == 'stock')['question'] = 'Какая продукция имеется сейчас?'
            edited = reports.edit_campaign(edited['id'], edited['version'], edited['name'], edited['blocks'])
            reports.save_knowledge(edited['id'], edited['knowledge_version'],
                [{'id':'doc','format':'markdown','content':'Регламент содержит новую версию инструкции.','commercial':False}])
            current_campaign = publish(reports, manager, reports.campaign(edited['id']))
            new = runtime.snapshot(current_campaign['id'])
            new_scope = scope_for(new, 'new')
            new_controller = DialogueController(new, new_scope, effects=runtime.action_port(new_scope, new),
                                               initial_card={'enterprise':'Новый контакт'})
            new_opening = await new_controller.start_call()
            self.assertIn('Какая продукция имеется сейчас?', new_opening.text)
            self.assertNotEqual(old.config_version, new.config_version)
            self.assertNotEqual(old.kb_versions[old.campaign_id], new.kb_versions[new.campaign_id])
            old_reply, new_reply, other_reply = await asyncio.gather(
                controller.on_final('Подскажите регламент'), new_controller.on_final('Подскажите регламент'),
                other_controller.on_final('Подскажите регламент'))
            self.assertIn('старую версию', old_reply.text)
            self.assertIn('новую версию', new_reply.text)
            self.assertNotIn('старую версию', other_reply.text)
            self.assertNotIn('новую версию', other_reply.text)
            await controller.on_delivery(old_reply.response_id)
            await controller.on_final('нет')
            self.assertEqual(controller.card['stock'], 'нет')
            self.assertIsNone(new_controller.card['stock'])
            self.assertIsNone(other_controller.card['stock'])
            self.assertNotEqual(runtime.path, runtime.test_path)
            with self.assertRaises(ValueError):
                DialogueController(new, old_scope)
            with patch.dict(os.environ, {'CALL_BOT_OWNER':'foreign'}):
                foreign = IntegrationRuntime(Path(work) / 'live.sqlite', SERVICES, SETTINGS, lambda: object())
            with self.assertRaises(KeyError):
                foreign.snapshot(campaign['id'])
            with self.assertRaises(PermissionError):
                foreign.reports.campaign(campaign['id'])


if __name__ == '__main__':
    unittest.main()
