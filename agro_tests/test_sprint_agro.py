"""R-094/104–111/150. Опубликованный шаблон → общий preview, без модели."""

import unittest
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from agrobot.agro_funnel_template import build_agro_funnel
from agrobot.agro_template import build_agro_blocks
from agrobot.funnel import preview
from agrobot.promises import build_promise, confirmed_revision
from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from agrobot.schema import validate_card


from agrobot.registry import _now as now


class SprintAgro(unittest.TestCase):
    def setUp(self):
        blocks = build_agro_blocks()
        self.assertEqual(blocks['funnel'], build_agro_funnel())
        delivery = blocks['delivery']
        did = delivery['did']
        skills = sorted({tool['skill'] for tool in blocks['actions']['tools']})
        profile = dict(identity=dict(name='Анна', organization='Зерно', position='Закупщик'),
                       role='Закупщик', language='ru', voice='local', timezone='Europe/Moscow',
                       skills=skills, knowledge_base='', dids=[did], default_did=did,
                       limit=delivery.get('limit', 1))
        self.live = dict(dids=[did], skills=skills, blocked=False, attempts={}, jobs={},
                         kb_versions={'buyer': 1, 'grain': 1})
        folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.path = Path(folder) / 'template.sqlite'
        self.store = self.enterContext(closing(PublicationStore(self.path)))
        self.publish(blocks, 0, {'buyer': dict(expected_version=0, profile=profile)})
        snapshot = self.store.confirm(self.store.reserve('A', 'grain', self.live), self.live)
        self.sid = snapshot['snapshot_id']
        self.blocks = self.store.snapshot('A', self.sid)['blocks']
        self.assertEqual(self.blocks, blocks)
        self.schema = self.blocks['schema']
        self.funnel = self.blocks['funnel']
        self.b1, self.b2, self.b3, self.b4, self.b5 = ('Б1', 'Б2', 'Б3', 'Б4', 'Б5')
        self.assertCountEqual(self.funnel['stages'], ('Б1', 'Б2', 'Б3', 'Б4', 'Б5'))
        self.assertEqual(delivery['busy_policy'], 'require_confirmation')
        self.assertEqual(self.funnel['positions_field'], 'offers')

    def publish(self, blocks, version, managers):
        edit = dict(manager_id='buyer', expected_version=version, field_mapping={}, blocks=blocks)
        changes = dict(managers=managers, campaigns={'grain': edit})
        check = self.store.preview('A', changes, self.live)
        self.assertEqual(check['errors'], [])
        result = self.store.publish('A', f'publish-{version}', check['token'], self.live)
        self.assertEqual(result['status'], 'config_published', result)

    def decide(self, card, **context):
        ctx = dict(stage=self.b2, technical_status='answered', refusal_status='active')
        ctx.update(context)
        return preview(self.schema, self.funnel, card, ctx)

    def axes(self, result, stage, action, refusal='active'):
        self.assertEqual((result['technical_status'], result['stage'], result['next_action'],
                          result['refusal_status']), ('answered', stage, action, refusal))
        if action in ('complete', 'manager_review'):
            self.assertIsNone(result['plan'])

    def rule_id(self, stage):
        return next(r['rule_id'] for r in self.funnel['rules'] if r['stage'] == stage)

    def test_refusal_scope_overrides_an_agreed_slot(self):
        slot = dict(local_date='2026-12-18', agreed_local_date='2026-12-18',
                    callback_at='2026-12-18T15:40:00Z', allowed=True, confirmed=True)
        for reason, stage, scope in [('non_target', self.b1, 'campaign'),
                                     ('do_not_call', self.b2, 'owner')]:
            with self.subTest(reason=reason):
                result = self.decide({}, refusal_reason=reason, slot=slot)
                self.axes(result, stage, 'manager_review', 'refused_' + reason)
                route = self.funnel['refusal_routes'][reason]
                self.assertEqual((route['scope'], result['scope']), (scope, scope))
                self.assertEqual(result['rule_id'], route['rule_id'])

    def test_empty_stock_and_future_sale_do_not_authorize_contact(self):
        empty = dict(enterprise='Поле', stock='нет', offers=[])
        result = self.decide(empty, stage=self.b3)
        self.axes(result, self.b2, 'complete')
        self.assertEqual(result['rule_id'], self.rule_id(self.b2))
        unknown = dict(empty, stock=None)
        gaps = validate_card(self.schema, unknown)
        self.assertIn('stock', gaps['missing'])
        self.axes(self.decide(gaps['card'], stage=self.b3, open_question=not gaps['complete']),
                  self.b3, 'manager_review')
        later = dict(empty, stock='позже', harvest_date='2027-08-01')
        pending = self.decide(later)
        self.axes(pending, self.b3, 'manager_review')
        self.assertEqual(pending['rule_id'], self.rule_id(self.b3))
        self.assertEqual(self.decide(dict(later, harvest_date='2027-08-15')), pending)
        slot = dict(local_date='2027-08-15', agreed_local_date='2026-12-18',
                    callback_at='2027-08-15T07:00:00Z', confirmed=True, allowed=True)
        scheduled = self.decide(later, slot=slot)
        self.axes(scheduled, self.b3, 'schedule_date')
        self.assertEqual(scheduled['plan'], dict(next_action='schedule_date', callback_at=slot['callback_at']))
        self.assertEqual(later['offers'], [])

    def test_e19_busy_is_not_silence_and_rule_is_pinned(self):
        ctx = dict(technical_status='answered', stage=self.b3, hangup=True)
        card = dict(offers=[], busy_reported=False)
        silent = self.decide(card, **ctx)
        self.axes(silent, self.b3, 'manager_review')
        self.assertFalse(silent['urgent'])
        with self.assertRaises(ValueError):
            self.decide(dict(card, busy_reported=1), **ctx)
        busy = self.decide(dict(card, busy_reported=True), **ctx)
        ctx['busy'] = True
        self.assertEqual(self.decide({}, **ctx), busy)
        self.axes(busy, self.b4, 'manager_review')
        self.assertIs(busy['urgent'], True)
        self.assertEqual(busy['reason'], 'busy_without_agreed_time')
        self.assertEqual(busy['rule_id'], self.funnel['busy_rule_id'])
        changed = deepcopy(self.blocks)
        funnel = changed['funnel']
        rule = next(r for r in funnel['rules'] if r['rule_id'] == funnel['busy_rule_id'])
        rule['rule_id'] = funnel['busy_rule_id'] = 'edited-busy'
        self.publish(changed, 1, {})
        current = self.store.current('A', 'grain')['blocks']
        self.assertEqual(preview(current['schema'], current['funnel'], {}, ctx)['rule_id'], 'edited-busy')
        pinned = self.store.snapshot('A', self.sid)['blocks']
        self.assertEqual(preview(pinned['schema'], pinned['funnel'], {}, ctx), busy)
        self.assertEqual(build_agro_funnel(), self.funnel)

    def test_e20_last_revision_needs_both_readback_and_consent(self):
        first = dict(local_date='2026-12-18', timezone='Europe/Moscow', local_time='18:30',
                     repeated=True, confirmed=False, readback_ref='R1')
        last = dict(first, local_time='18:40', change_ref='U2', readback_ref='R2',
                    confirmation_ref='U3', confirmed=True)
        for edit in ({}, {'repeated': False}, {'confirmed': False}, {'readback_ref': 'R1'}):
            with self.subTest(edit=edit):
                proof = confirmed_revision([first, dict(last, **edit)])
                self.assertIs(proof, not edit)
                slot = dict(agreed_local_date='2026-12-18', local_date=last['local_date'],
                            allowed=True, confirmed=proof, callback_at='2026-12-18T15:40:00Z')
                decision = self.decide({}, evening_requested=True, slot=slot)
                if edit:
                    self.axes(decision, self.b4, 'manager_review')
                    self.assertIs(decision['urgent'], True)
                else:
                    self.axes(decision, self.b4, 'callback_evening')
                    self.assertEqual(decision['plan'], dict(next_action='callback_evening',
                                                            callback_at='2026-12-18T15:40:00Z'))

    def test_two_lots_busy_and_vat_failure_threshold(self):
        wheat = dict(item_id='W', product='пшеница', volume=40, price=15000,
                     vat='включён', quality='фуражная', shipment='самовывоз')
        barley = dict(item_id='B', product='ячмень', volume=12, price=13000,
                      vat=None, quality='фуражный', shipment='доставка')
        facts = dict(enterprise='Агро-Юг', stock='есть', offers=[wheat, barley])
        full = validate_card(self.schema, dict(facts, offers=[wheat, dict(barley, vat='без НДС')]))
        self.assertTrue(full['complete'])
        self.axes(self.decide(full['card']), self.b5, 'complete')
        partial = validate_card(self.schema, facts)
        self.assertEqual(partial['missing'], ['offers/B/vat'])
        checked = partial['card']
        self.assertEqual([(r['item_id'], r['price']) for r in checked['offers']], [('W', 15000), ('B', 13000)])
        self.assertIsNone(checked['offers'][1]['vat'])
        slot = dict(local_date='2026-12-18', agreed_local_date='2026-12-18',
                    callback_at='2026-12-18T15:40:00Z', confirmed=True, allowed=True)
        for failures in (0, 1, 2):
            with self.subTest(failures=failures):
                context = dict(failures=failures, busy=True, open_question=not partial['complete'])
                self.axes(self.decide(checked, **context), self.b5, 'manager_review')
                result = self.decide(checked, slot=slot, **context)
                self.axes(result, self.b5, 'callback_evening' if failures < 2 else 'manager_review')
                self.assertEqual(result['rule_id'], self.rule_id(self.b5))
                if failures < 2:
                    self.assertEqual(result['plan']['callback_at'], slot['callback_at'])
                else:
                    self.assertEqual(result['reason'], 'mandatory_review')
        for invalid in (dict(barley, price=True), dict(barley, item_id='W')):
            with self.assertRaises(ValueError):
                self.decide(dict(facts, offers=[wheat, invalid]), slot=slot)
