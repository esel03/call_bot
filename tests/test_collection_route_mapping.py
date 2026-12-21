"""A hidden template route follows the operator's versioned schema mapping."""
from copy import deepcopy
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.config import Settings
from app.session import Services
from integration.contracts import CallScope
from integration.dialogue import DialogueController
from integration.runtime import IntegrationRuntime


def publish(reports, manager, campaign, mapping=None):
    proposed = reports.preview(campaign['id'], campaign['version'], manager['version'], field_mapping=mapping)
    return reports.publish(campaign['id'], proposed['token'], uuid4().hex)


def scope(snapshot, attempt):
    return CallScope(owner_id=snapshot.owner_id, manager_id=snapshot.manager_id, campaign_id=snapshot.campaign_id,
                     snapshot_id=snapshot.snapshot_id, attempt_id=attempt, session_id=uuid4().hex,
                     mode='browser_test', config_version=snapshot.config_version,
                     manager_version=snapshot.manager_version)


class CollectionRouteMapping(unittest.IsolatedAsyncioTestCase):
    async def test_published_key_and_label_rename_uses_explicit_mapping_and_syncs_draft(self):
        with TemporaryDirectory() as work, patch.dict(os.environ, {'CALL_BOT_OWNER':'owner',
                'CALL_BOT_MODE':'observation','CALL_BOT_TEST_DB':str(Path(work)/'test.sqlite'),
                'CALL_BOT_ADMIN_HOSTS':'','CALL_BOT_ADMIN_PASSWORD':'','CALL_BOT_SEED_AGRO':'false',
                'DEEPSEEK_API_KEY':''}):
            runtime = IntegrationRuntime(Path(work)/'live.sqlite', Services(None,None,None),
                                        Settings(stream_audio=True,server_vad=True), lambda: object())
            reports = runtime.reports
            manager = reports.create_manager('Менеджер', 'agro')
            campaign = reports.create_campaign(manager['id'], 'Кампания', 'agro')
            campaign = publish(reports, manager, campaign)
            before = runtime.snapshot(campaign['id'])
            old = DialogueController(before, scope(before, 'old'), initial_card={'enterprise':'Тест'})
            await old.start_call()

            blocks = deepcopy(campaign['blocks'])
            renamed = next(field for field in blocks['schema']['fields'] if field['key'] == 'stock')
            renamed.update(key='availability', label='Текущая доступность', question='Доступен ли товар?')
            for section in ('rules','triggers'):
                for rule in blocks['funnel'][section]:
                    if rule['when']['field'] == 'stock':
                        rule['when']['field'] = 'availability'
            # UI submits unchanged template-specific collection routes. A new
            # unknown route, unlike an unchanged old route, cannot be deferred.
            invalid = deepcopy(blocks)
            invalid['dialogue']['collection_routes'].append({'when':{'field':'unknown','op':'is_null'},'skip_tables':['offers']})
            with self.assertRaises(ValueError):
                reports.edit_campaign(campaign['id'], campaign['version'], campaign['name'], invalid)
            draft = reports.edit_campaign(campaign['id'], campaign['version'], campaign['name'], blocks)
            self.assertEqual(draft['blocks']['dialogue']['collection_routes'][0]['when']['field'], 'stock')
            with self.assertRaises(ValueError):
                reports.preview(draft['id'], draft['version'], manager['version'])
            published = publish(reports, manager, draft, {'stock':'availability'})
            after = runtime.snapshot(draft['id'])
            self.assertEqual(before.blocks['dialogue']['collection_routes'][0]['when']['field'], 'stock')
            self.assertEqual(after.blocks['dialogue']['collection_routes'][0]['when']['field'], 'availability')
            self.assertEqual(published['blocks']['dialogue']['collection_routes'][0]['when']['field'], 'availability')
            self.assertNotEqual(before.config_version, after.config_version)

            current = DialogueController(after, scope(after, 'new'), initial_card={'enterprise':'Тест'})
            opening = await current.start_call()
            self.assertIn('Доступен ли товар?', opening.text)
            await current.on_delivery(opening.response_id)
            await current.on_final('нет')
            self.assertEqual(current.card['availability'], 'нет')
            self.assertEqual(current.card['offers'], [])
            self.assertIn('stock', old.card)
            self.assertNotIn('availability', old.card)
