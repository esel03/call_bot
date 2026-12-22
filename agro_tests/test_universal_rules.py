"""Published dialogue and callback policy on independent campaign schemas."""
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from agrobot.agro_template import build_agro_blocks, upgrade_agro_blocks
from agrobot.data_policy import filter_outbound
from agrobot.dialog_plan import field_descriptor, validate_dialog_plan
from agrobot.funnel import preview, validate_funnel
from agrobot.promises import build_promise


class UniversalRules(unittest.TestCase):
    def setUp(self):
        self.scope = dict(owner_id='owner', campaign_id='workshop', run_id='run')
        self.schema = dict(fields=[
            dict(key='service', type='string', branch_values=['шиномонтаж', 'диагностика'],
                 label='услуга', question='Какая услуга нужна?', ask_in_call=True, required_for_completion=True),
            dict(key='branch', type='enum', options=['Юг', 'Север'], ask_in_call=True),
            dict(key='later', type='boolean'),
        ])
        self.funnel = dict(stages=['Есть окно', 'Перезвонить'], rules=[])
        self.blocks = dict(schema=self.schema, funnel=self.funnel)
        self.context = dict(stage='Есть окно', technical_status='answered', busy=True)

    def test_voice_busy_preserves_current_stage_without_agreement(self):
        data = dict(service='шиномонтаж', later=True)
        result = preview(self.schema, self.funnel, data, self.context)
        self.assertEqual((result['stage'], result['next_action'], result['plan'], result['urgent']),
                         ('Есть окно', 'manager_review', None, True))
        time = datetime.now(UTC)
        for extra in ({}, dict(funnel=self.funnel)):
            facts = dict(stage='Есть окно', busy=True, **extra)
            decision = build_promise({}, {}, {}, facts, time)
            self.assertEqual((decision['stage'], decision['decision']), ('Есть окно', 'review'))
            self.assertNotIn('T', decision)

    def test_busy_rule_selects_published_stage_and_does_not_apply_to_a_busy_line(self):
        self.funnel.update(busy_rule_id='return', rules=[
            dict(rule_id='return', when=dict(field='later', op='eq', value=True), stage='Перезвонить')])
        voice = preview(self.schema, self.funnel, {}, self.context)
        self.assertEqual((voice['stage'], voice['plan']), ('Перезвонить', None))
        line = preview(self.schema, self.funnel, dict(later=True),
                       dict(self.context, technical_status='busy', retry_allowed=True))
        self.assertEqual((line['stage'], line['next_action']), ('Есть окно', 'retry'))
        for status, expected in [('answered', 'Перезвонить'), ('busy', 'Есть окно')]:
            facts = dict(self.context, technical_status=status, funnel=self.funnel)
            decision = build_promise({}, {}, {}, facts, datetime.now(UTC))
            self.assertEqual(decision['stage'], expected)
            renamed = dict(facts, busy=False, card=dict(later=True))
            self.assertEqual(build_promise({}, {}, {}, renamed, datetime.now(UTC))['stage'], expected)

    def test_agro_ordered_rule_and_explicit_migration(self):
        blocks = build_agro_blocks()
        columns = blocks['schema']['fields'][-1]['fields']
        for field in columns:
            for key in ('question', 'branch_values', 'confirmation', 'unit_aliases'):
                field.pop(key, None)
        columns[0]['label'] = 'Своя подпись'
        before = deepcopy(blocks)
        migrated = upgrade_agro_blocks(blocks)
        self.assertEqual(blocks, before)
        self.assertEqual(migrated, upgrade_agro_blocks(migrated))
        self.assertEqual(migrated['schema']['fields'][-1]['fields'][0]['label'], 'Своя подпись')
        for current, expected in (('Б2', 'Б4'), ('Б5', 'Б5')):
            facts = dict(funnel=migrated['funnel'], busy=True, stage=current)
            self.assertEqual(build_promise({}, {}, {}, facts, datetime.now(UTC))['stage'], expected)
            self.assertEqual(preview(migrated['schema'], migrated['funnel'], {},
                                     dict(self.context, stage=current))['stage'], expected)

    def test_visit_date_is_not_callback_time(self):
        now = datetime.now(UTC)
        target = (now + timedelta(days=1)).date().isoformat()
        delivery = dict(days=list(range(1, 8)), timezone='UTC', window_start='09:00',
                        window_end='19:00', evening_start='18:00', attempt_limit=3,
                        busy_minutes=15, no_answer_minutes=30, weight=1, limit=1)
        facts = dict(self.context, funnel=self.funnel, card=dict(visit_time=target+'T16:00:00Z'))
        missing = build_promise({}, delivery, {}, facts, now)
        self.assertEqual(missing['decision'], 'review')
        agreement = dict(agreed_at=now, revisions=[dict(local_date=target, local_time='14:00',
            repeated=True, confirmed=True, readback_ref='r', confirmation_ref='c')])
        decision = build_promise(agreement, delivery, dict(version=1, values={}), facts, now)
        self.assertEqual((decision['stage'], decision['decision'], decision['T'].hour), ('Есть окно', 'schedule', 14))

    def test_branch_values_are_scoped_and_questions_come_from_schema(self):
        snapshot = dict(self.scope, blocks=self.blocks)
        def checked(key, value):
            fact = dict(path='service', type='string', required=True,
                        branches=[dict(field=key, op='eq', value=value)])
            return validate_dialog_plan(dict(scope=self.scope, revision=1, facts=[fact]), snapshot,
                                        scope=self.scope, revision=1)
        self.assertEqual(checked('service', 'шиномонтаж')['questions'][0]['text'], 'Какая услуга нужна?')
        self.assertEqual(checked('branch', 'Юг')['questions'][1]['path'], 'branch')
        for key, value in (('service', 'пшеница'), ('service', 'Юг'), ('branch', 'шиномонтаж')):
            with self.assertRaises(ValueError):
                checked(key, value)
        self.schema['fields'][0].pop('branch_values')
        with self.assertRaises(ValueError):
            checked('service', 'шиномонтаж')

    def test_invalid_funnel_reference_and_foreign_disclosure_are_rejected(self):
        field = self.schema['fields'][0]
        self.funnel['rules'] = [dict(rule_id='work', when=dict(field='service', op='eq', value='ремонт'),
                                     stage='Есть окно')]
        with self.assertRaises(ValueError):
            validate_funnel(self.schema, self.funnel)
        projection = field_descriptor(field)
        projection['branch_values'].append('ремонт')
        self.assertNotIn('ремонт', field['branch_values'])
        denied = filter_outbound('CLOUD_SYNTHETIC', 'dialog_check',
                                dict(fragment='шиномонтаж', lot='A', revision=1),
                                permissions=dict(provider=True, fields=True),
                                provenance=dict(synthetic=True, actual_input=True))
        self.assertEqual((denied['allowed'], denied['payload']), (False, {}))
