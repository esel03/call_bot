"""Этап 34. Синтетические карточки, реальная публикация и решения без набора."""

import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agrobot.agro_funnel_template import build_agro_funnel
from agrobot.agro_template import build_agro_blocks
from agrobot.drafts import DraftStore
from agrobot.facts import fact_result
from agrobot.funnel import preview
from agrobot.knowledge import KnowledgeStore
from agrobot.lot_fields import correct_lot_field
from agrobot.promises import build_promise, confirmed_revision
from agrobot.publication import PublicationStore
from agrobot.schema import validate_card
from agrobot.tools import available_tools


def crops():
    return dict(enterprise='Агро-Юг', stock='есть', offers=[
        dict(item_id='W', product='пшеница', volume=40, price=15000, vat='включён',
             quality='фуражная', shipment='самовывоз'),
        dict(item_id='B', product='ячмень', volume=12, price=12500, vat='без НДС',
             quality='фуражный', shipment='доставка'),
    ])


def evening():
    return dict(confirmed=True, allowed=True, agreed_local_date='2026-12-18',
                local_date='2026-12-18', callback_at='2026-12-18T15:40:00Z')


class AgroTemplateTests(unittest.TestCase):
    def test_publish_rebind_and_rename_without_changing_original_snapshot(self):
        blocks = build_agro_blocks()
        self.assertEqual(blocks['funnel'], build_agro_funnel())
        self.assertEqual(blocks['funnel']['stages'], ['Б1', 'Б2', 'Б3', 'Б4', 'Б5'])
        self.assertCountEqual(blocks['dialogue']['branches'], blocks['funnel']['stages'])
        profile = dict(identity=dict(name='Мира', organization='Пример', position='Менеджер'),
                       role='Закупщик', voice='local', language='ru', timezone='Europe/Moscow',
                       knowledge_base='', limit=1, skills=['prices'], dids=['+12025550101', '+12025550102'])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = str(Path(tmp) / 'publication.db')
            with closing(KnowledgeStore(path)) as kb:
                prices = dict(id='prices', format='csv', commercial=True,
                              content='resource,period,unit,price\nЯчмень,май,₽/т,12100')
                versions = {'M': kb.publish('manager', 'M', 0, []),
                            'AG': kb.publish('campaign', 'AG', 0, [prices])}
            live = dict(skills=profile['skills'], dids=profile['dids'], blocked=False, kb_versions=versions)
            with closing(DraftStore(path)) as drafts:
                manager = drafts.create_manager('O', 'M', profile)
                draft = drafts.create_campaign('O', 'AG', 'M', blocks)
            with closing(PublicationStore(path)) as store:
                edit = dict(manager_id='M', expected_version=0, blocks=draft['blocks'])
                changes = dict(managers={'M': dict(expected_version=0, profile=manager['profile'])},
                               campaigns={'AG': edit})
                self.assertIsNone(store.preview('O', changes, dict(live, skills=[]))['token'])
                plan = store.preview('O', changes, live)
                self.assertEqual(plan['errors'], [])
                receipt = store.publish('O', 'create', plan['token'], live)
                self.assertEqual(receipt['status'], 'config_published')
                self.assertEqual(store.publish('O', 'create', plan['token'], live), receipt)
                saved = store.confirm(store.reserve('O', 'AG', live), live)
                self.assertEqual(saved['blocks'], blocks)
                self.assertEqual((saved['delivery']['line_id'], saved['did']), ('local-1', '+12025550101'))
                self.assertEqual(saved['source_id'], 'prices')
                with closing(KnowledgeStore(path)) as kb:
                    hit, = kb.search('ячмень', manager_id='M', manager_version=saved['kb_versions']['M'],
                                     campaign_id='AG', campaign_version=saved['kb_versions']['AG'],
                                     commercial=True, source_id=saved['source_id'])
                    self.assertEqual(hit['csv_fields']['price'], '12100')
                tools = saved['blocks']['actions']['tools']
                self.assertEqual(tools, [{'skill': 'prices'}])
                self.assertEqual(available_tools(profile['skills'], tools), [])

                changed = build_agro_blocks()
                changed['delivery'].update(line_id='local-2', did='+12025550102')
                stock = next(f for f in changed['schema']['fields'] if f['key'] == 'stock')
                stock['key'] = 'availability'
                edit.update(expected_version=1, blocks=changed, field_mapping={'stock': 'availability'})
                changes['managers'] = {}
                self.assertIsNone(store.preview('O', changes, live)['token'])
                for section in ('rules', 'triggers'):
                    for rule in changed['funnel'][section]:
                        if rule['when']['field'] == 'stock':
                            rule['when']['field'] = 'availability'
                second = store.preview('O', changes, live)
                self.assertEqual(second['errors'], [])
                self.assertEqual(store.publish('O', 'edit', second['token'], live)['status'], 'config_published')
            with closing(PublicationStore(path)) as store:
                current = store.current('O', 'AG')
                self.assertEqual((current['config_version'], current['delivery']['line_id'], current['did']),
                                 (2, 'local-2', '+12025550102'))
                self.assertEqual(store.snapshot('O', saved['snapshot_id']), saved)
                self.assertEqual(saved['blocks'], build_agro_blocks())
                published = current['blocks']
                result = preview(published['schema'], published['funnel'],
                                 dict(enterprise='Поле', availability='позже', offers=[]),
                                 dict(stage='Б2', technical_status='answered'))
                self.assertEqual((result['stage'], result['next_action'], result['plan']),
                                 ('Б3', 'manager_review', None))

    def test_non_target_is_local_but_owner_ban_wins_even_with_goods_and_slot(self):
        blocks = build_agro_blocks()
        ctx = dict(stage='Б2', technical_status='answered', busy=True, slot=evening(),
                   refusal_reason='non_target')
        local = preview(blocks['schema'], blocks['funnel'], dict(enterprise='Пример', offers=[]), ctx)
        self.assertEqual((local['technical_status'], local['stage'], local['refusal_status'],
                          local['scope'], local['next_action'], local['rule_id'], local['plan']),
                         ('answered', 'Б1', 'refused_non_target', 'campaign', 'manager_review',
                          'not_agricultural', None))
        ban = preview(blocks['schema'], blocks['funnel'], crops(), dict(ctx, refusal_status='refused_do_not_call'))
        self.assertEqual((ban['stage'], ban['refusal_status'], ban['scope'], ban['next_action'], ban['plan']),
                         ('Б5', 'refused_do_not_call', 'owner', 'manager_review', None))
        late = preview(blocks['schema'], blocks['funnel'], dict(enterprise='Нива', offers=[]),
                       dict(ctx, refusal_reason='do_not_call'))
        self.assertEqual((late['stage'], late['refusal_status'], late['plan']), ('Б2', 'refused_do_not_call', None))

    def test_no_goods_vs_later_requires_contact_not_harvest(self):
        blocks = build_agro_blocks()
        schema, funnel = blocks['schema'], blocks['funnel']
        ctx = dict(stage='Б4', technical_status='answered')
        card = dict(enterprise='Поле', stock='нет', offers=[])
        self.assertFalse(validate_card(schema, dict(card, enterprise='  '))['can_call'])
        empty = fact_result(dict(card=card, facts={}, questions=[], attempt_id='A'),
                            schema=schema, funnel=funnel, context=ctx)
        self.assertEqual((empty['stage'], empty['next_action'], empty['refusal_status'], empty['plan'],
                          empty['card']['offers'], empty['questions']), ('Б2', 'complete', 'active', None, [], []))
        later = dict(card, stock='позже', harvest_date='2027-08-25')
        with self.assertRaises(ValueError):
            validate_card(schema, dict(later, contact_at='2027-08-25'))
        future = dict(evening(), local_date='2027-08-15', callback_at='2027-08-15T07:00:00Z')
        for extra in ({}, dict(slot=dict(future, allowed=False)), dict(slot=dict(future, confirmed=False))):
            result = preview(schema, funnel, later, dict(ctx, **extra))
            self.assertEqual((result['stage'], result['next_action'], result['plan']), ('Б3', 'manager_review', None))
        scheduled = preview(schema, funnel, later, dict(ctx, slot=future))
        self.assertEqual(scheduled['stage'], 'Б3')
        self.assertEqual(scheduled['plan'], dict(next_action='schedule_date', callback_at='2027-08-15T07:00:00Z'))
        today = preview(schema, funnel, later, dict(ctx, slot=evening()))
        self.assertEqual((today['stage'], today['next_action']), ('Б3', 'callback_evening'))

    def test_busy_before_goods_ignores_empty_editor_rows(self):
        blocks = build_agro_blocks()
        context = dict(stage='Б1', technical_status='answered')
        card = dict(enterprise='Поле', busy_reported=True, offers=[])
        def decide(**changes):
            return preview(blocks['schema'], blocks['funnel'], dict(card, **changes), context)
        blank = [dict(item_id='new', product=None, volume=None)]
        result = decide(offers=blank)
        self.assertEqual(result, decide())
        self.assertEqual((result['stage'], result['reason'], result['urgent'], result['plan']),
                         ('Б4', 'busy_without_agreed_time', True, None))
        self.assertEqual(decide(offers=blank, stock='есть')['stage'], 'Б5')

    def test_e19_spoken_busy_is_not_silence_or_line_busy(self):
        blocks = build_agro_blocks()
        schema, funnel = blocks['schema'], blocks['funnel']
        card = dict(enterprise='Нива', busy_reported=True, offers=[])
        ctx = dict(stage='Б2', technical_status='answered', hangup=True, retry_allowed=True)
        result = preview(schema, funnel, card, ctx)
        self.assertEqual(result, dict(technical_status='answered', stage='Б4', refusal_status='active',
                                      next_action='manager_review', rule_id='busy_before_goods', scope=None,
                                      reason='busy_without_agreed_time', urgent=True, plan=None))
        silent = preview(schema, funnel, dict(card, busy_reported=False), dict(ctx, silence=True))
        self.assertEqual((silent['stage'], silent['next_action'], silent['plan']), ('Б2', 'manager_review', None))
        line = preview(schema, funnel, card, dict(ctx, technical_status='busy'))
        self.assertEqual((line['stage'], line['plan']), ('Б2', {'next_action': 'retry'}))
        occupied = preview(schema, funnel, dict(card, stock='позже'), ctx)
        self.assertEqual(occupied, result)
        prior = crops()
        del prior['stock']
        prior['offers'].reverse()
        retained = preview(schema, funnel, prior, dict(ctx, stage='Б5', busy=True))
        self.assertEqual((retained['stage'], retained['reason'], retained['plan']),
                         ('Б5', 'busy_without_agreed_time', None))

    def test_e20_last_confirmation_or_no_plan(self):
        blocks = build_agro_blocks()
        delivery = blocks['delivery']
        self.assertEqual((delivery['timezone'], delivery['window_start'], delivery['evening_start'],
                          delivery['window_end'], delivery['busy_policy']),
                         ('Europe/Moscow', '09:00', '18:00', '19:00', 'require_confirmation'))
        revisions = [dict(local_date='2026-12-18', local_time='18:30', timezone='Europe/Moscow',
                          repeated=True, confirmed=False, readback_ref='R1'),
                     dict(local_date='2026-12-18', local_time='18:40', timezone='Europe/Moscow',
                          repeated=True, confirmed=True, change_ref='U2', readback_ref='R2', confirmation_ref='U3')]
        for change in ({}, dict(confirmed=False), dict(repeated=False), dict(readback_ref='R1')):
            last = dict(revisions[-1], **change)
            local = datetime.fromisoformat(last['local_date'] + 'T' + last['local_time'])
            agreed = local.replace(tzinfo=ZoneInfo(delivery['timezone']))
            slot = dict(confirmed=confirmed_revision([revisions[0], last]), allowed=True,
                        local_date=last['local_date'], agreed_local_date='2026-12-18',
                        callback_at=agreed.astimezone(UTC).isoformat().replace('+00:00', 'Z'))
            ctx = dict(stage='Б2', technical_status='answered', evening_requested=True, slot=slot)
            for card, stage in [(dict(enterprise='Нива', offers=[]), 'Б4'), (crops(), 'Б5')]:
                result = preview(blocks['schema'], blocks['funnel'], card, ctx)
                self.assertEqual((result['technical_status'], result['stage'], result['refusal_status']),
                                 ('answered', stage, 'active'))
                if change:
                    self.assertEqual((result['next_action'], result['urgent'], result['plan']),
                                     ('manager_review', True, None))
                else:
                    self.assertEqual(result['plan'], dict(next_action='callback_evening',
                                                          callback_at='2026-12-18T15:40:00Z'))

    def test_tomorrow_evening_uses_real_delivery_window_and_budget(self):
        blocks = build_agro_blocks()
        delivery = blocks['delivery']
        zone = ZoneInfo(delivery['timezone'])
        agreed = datetime.now(UTC)
        day = agreed.astimezone(zone).date()
        last = dict(local_date=(day + timedelta(days=1)).isoformat(), local_time='18:40',
                    timezone=zone.key, repeated=True, confirmed=True, readback_ref='R', confirmation_ref='U')
        settings = dict(version=1, values={})
        agreement = dict(agreed_at=agreed, revisions=[last])
        result = build_promise(agreement, delivery, settings, {}, datetime.now(UTC))
        self.assertEqual((result['decision'], result['action']), ('schedule', 'schedule_date'))
        slot = dict(confirmed=True, allowed=True, agreed_local_date=day.isoformat(),
                    local_date=result['local_date'], callback_at=result['T'].isoformat())
        out = preview(blocks['schema'], blocks['funnel'], dict(enterprise='Поле', stock='позже', offers=[]),
                      dict(stage='Б2', technical_status='answered', slot=slot))
        self.assertEqual(out['plan'], dict(next_action='schedule_date', callback_at=result['T'].isoformat()))
        limited = build_promise(agreement, delivery, settings, dict(attempts=delivery['attempt_limit']), datetime.now(UTC))
        self.assertEqual((limited['decision'], limited['reason']), ('review', 'attempt_limit'))
        boundary = dict(agreement, revisions=[dict(last, local_time='19:00')])
        outside = build_promise(boundary, delivery, settings, {}, datetime.now(UTC))
        self.assertEqual((outside['decision'], outside['action']), ('offer', None))

    def test_e17_addressed_price_correction_preserves_wheat_and_history(self):
        blocks = build_agro_blocks()
        card = crops()
        schema = blocks['schema']
        offers = next(f for f in schema['fields'] if f['key'] == 'offers')
        fields = {f['key']: f for f in offers['fields']}
        self.assertEqual((fields['volume']['unit'], fields['price']['unit']), ('т', '₽/т'))
        rows = []
        for row in validate_card(schema, card)['card']['offers']:
            item = row['item_id']
            rows.append(dict(item_id=item))
            for key in fields:
                rows[-1][key] = dict(value=row[key], status='confirmed', source=f'{item}:{key}', history=[])
            rows[-1]['volume']['unit'] = 'т'
            rows[-1]['price'].update(unit='т', currency='₽')
        old_price = rows[1]['price'].copy()
        del old_price['history']
        replacement = dict(old_price, value=13000, source='TR17:U7+U8')
        updated = correct_lot_field({'offers': rows}, table_key='offers', item_id='B', field='price',
                                    replacement=replacement)
        expected = deepcopy(rows)
        expected[1]['price'] = dict(replacement, history=[old_price])
        self.assertEqual(updated['offers'], expected)
        self.assertEqual(rows[1]['price']['value'], 12500)
        self.assertEqual(correct_lot_field(updated, table_key='offers', item_id='B', field='price',
                                           replacement=replacement), updated)

    def test_two_crops_open_vat_and_two_failed_clarifications_on_same_lot(self):
        blocks = build_agro_blocks()
        schema, funnel = blocks['schema'], blocks['funnel']
        card = crops()
        ctx = dict(stage='Б2', technical_status='answered')
        state = dict(card=card, attempt_id='A17', facts={}, questions=[])
        full = fact_result(state, schema=schema, funnel=funnel, context=ctx)
        self.assertEqual((full['stage'], full['next_action'], full['missing']), ('Б5', 'complete', []))
        review = fact_result(state, schema=schema, funnel=funnel, context=dict(ctx, mandatory_review=True, slot=evening()))
        self.assertEqual((review['stage'], review['next_action'], review['plan']), ('Б5', 'manager_review', None))
        wheat = deepcopy(card['offers'][0])
        del card['offers'][1]['vat']
        q = dict(table_key='offers', item_id='B', field='vat', attempt_id='A17', kind='clarification',
                 status='processed', outcome='failed')
        state['questions'] = [dict(q, question_id='cut', status='aborted', outcome='interrupted'),
                              dict(q, question_id='other', item_id='W')]
        for failures in (0, 1, 2):
            if failures:
                state['questions'].append(dict(q, question_id=str(failures)))
            lost = fact_result(state, schema=schema, funnel=funnel, context=dict(ctx, hangup=True))
            self.assertEqual((lost['stage'], lost['next_action'], lost['plan'], lost['refusal_status']),
                             ('Б5', 'manager_review', None, 'active'))
            rescheduled = fact_result(state, schema=schema, funnel=funnel, context=dict(ctx, hangup=True, slot=evening()))
            self.assertEqual(rescheduled['missing'], ['offers/B/vat'])
            self.assertIsNone(rescheduled['card']['offers'][1]['vat'])
            self.assertEqual(rescheduled['card']['offers'][0], wheat)
            if failures < 2:
                self.assertEqual(rescheduled['plan'], dict(next_action='callback_evening', callback_at=evening()['callback_at']))
                self.assertEqual([(v['item_id'], v['field']) for v in rescheduled['questions'] if v['status'] == 'planned'],
                                 [('B', 'vat')])
            else:
                self.assertEqual((rescheduled['next_action'], rescheduled['plan']), ('manager_review', None))
