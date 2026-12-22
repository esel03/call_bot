"""R-014/032–035/046–048. Только локальная интерпретация, не постановка job."""

import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path


class DraftFunnelTests(unittest.TestCase):
    def test_duplicate_stage_rejected_before_save_and_fixed_retry(self):
        from agrobot.drafts import DraftStore
        from test_drafts import PROFILE, blocks

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp, \
                closing(DraftStore(str(Path(tmp) / 'draft.db'))) as store:
            store.create_manager('A', 'M', deepcopy(PROFILE))
            bad = blocks()
            bad['funnel']['stages'].append('start')
            with self.assertRaises(ValueError):
                store.create_campaign('A', 'C', 'M', bad)
            saved = store.create_campaign('A', 'C', 'M', blocks())
            self.assertEqual(saved['version'], 1)
            self.assertEqual(store.get_campaign('A', 'C')['blocks'], blocks())


def eq(field, value=True):
    return dict(op='eq', field=field, value=value)


def rule(key, when, stage):
    return dict(rule_id=key, when=when, stage=stage)


def slot(day='2026-12-18', utc='2026-12-18T15:40:00Z'):
    return dict(confirmed=True, allowed=True, agreed_local_date='2026-12-18',
                local_date=day, callback_at=utc)


class FunnelTests(unittest.TestCase):
    @property
    def api(self):
        from agrobot import funnel
        return funnel

    def setUp(self):
        self.schema = {'fields': [
            dict(key='stock', type='string'), dict(key='busy', type='boolean'),
            dict(key='offers', type='array<object>', fields=[
                dict(key='x', type='number'), dict(key='vat', type='boolean')])]}
        self.card = dict(stock=None, busy=False, offers=[])
        self.config = dict(
            stages=['Старт', 'Вне профиля', 'Нет', 'Позже', 'Занят', 'Партии', 'Уточнить'],
            rules=[rule('goods', eq('stock', 'yes'), 'Партии'),
                   rule('occupied', eq('busy'), 'Занят'),
                   rule('later', eq('stock', 'later'), 'Позже'),
                   rule('none', eq('stock', 'no'), 'Нет')],
            triggers=[dict(rule_id='defer', when=eq('stock', 'later'),
                           next_action='schedule_date')],
            refusal_routes={
                'non_target': dict(rule_id='local', stage='Вне профиля', scope='campaign'),
                'do_not_call': dict(rule_id='ban', stage=None, scope='owner')})

    def test_schema_keeps_zero_false_and_unknown_separate(self):
        from agrobot.schema import validate_card
        self.assertEqual(validate_card(self.schema, self.card)['card'], self.card)
        self.card['offers'] = [dict(item_id='a', x=0, vat=False),
                               dict(item_id='b', x=None, vat=None)]
        rows = validate_card(self.schema, self.card)['card']['offers']
        self.assertEqual(rows, self.card['offers'])
        self.assertIs(type(rows[0]['x']), int)
        self.assertIs(rows[0]['vat'], False)

    def check(self, expected_stage, action, *, line='answered', refusal='active', **ctx):
        context = dict(stage='Старт', technical_status=line, next_action=None,
                       refusal_status='active', retry_allowed=False)
        context.update(ctx)
        args = self.schema, self.config, self.card, context
        before = deepcopy(args)
        out = self.api.preview(*args)
        self.assertEqual(args, before)
        self.assertEqual(out, self.api.preview(*args))
        self.assertEqual(args, before)
        self.assertTrue({'rule_id', 'plan', 'reason', 'urgent', 'scope'} <= out.keys())
        self.assertEqual((out['technical_status'], out['stage'], out['next_action'],
                          out['refusal_status']), (line, expected_stage, action, refusal))
        if action in ('complete', 'manager_review'):
            self.assertIsNone(out['plan'])
        else:
            self.assertIsInstance(out['plan'], dict)
            self.assertEqual(out['plan']['next_action'], action)
            if action != 'retry':
                self.assertEqual(out['plan']['callback_at'], context['slot']['callback_at'])
        return out

    def test_valid_config_and_invalid_references(self):
        original = deepcopy((self.schema, self.config))
        self.assertIsNone(self.api.validate_funnel(self.schema, self.config))
        self.assertEqual((self.schema, self.config), original)
        for stages in ([], [''], ['A', 'A'], [1]):
            with self.subTest(stages=stages), self.assertRaises(ValueError):
                self.api.validate_funnel(self.schema, dict(self.config, stages=stages, rules=[],
                                                          triggers=[], refusal_routes={}))
        for change in (dict(rule_id='occupied'), dict(rule_id='defer'), dict(rule_id='ban'),
                       dict(stage='удалён'), dict(when=eq('unknown')),
                       dict(when=eq('busy', 0)), dict(when=eq('stock', True)),
                       dict(when=dict(op='eval', field='busy', value='1+1')),
                       dict(when=dict(op='any_null', field='offers.gone')),
                       dict(when=dict(op='any_null', field='stock')),
                       dict(when=dict(op='empty_array', field='busy'))):
            bad = deepcopy(self.config)
            bad['rules'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.api.validate_funnel(self.schema, bad)
        for section, key, change in [('triggers', 0, dict(next_action='dial')),
                                     ('triggers', 0, dict(when=eq('deleted'))),
                                     ('refusal_routes', 'non_target', dict(stage='gone')),
                                     ('refusal_routes', 'do_not_call', dict(scope='public'))]:
            bad = deepcopy(self.config)
            bad[section][key].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.api.validate_funnel(self.schema, bad)

    def test_null_in_second_row_not_zero_false_or_empty_array(self):
        self.config['rules'] = [rule('weight', dict(op='any_null', field='offers.x'), 'Уточнить'),
                                rule('tax', dict(op='any_null', field='offers.vat'), 'Позже')]
        self.card['stock'] = 'no'
        self.check('Старт', 'complete')
        self.config['rules'].append(rule('empty', dict(op='empty_array', field='offers'), 'Нет'))
        self.assertEqual(self.check('Нет', 'complete')['rule_id'], 'empty')
        row = dict(item_id='a', x=1, vat=True)
        self.card['offers'] = [row, dict(item_id='b', x=0, vat=False)]
        self.check('Старт', 'complete')
        for key, stage, rid in [('x', 'Уточнить', 'weight'), ('vat', 'Позже', 'tax')]:
            with self.subTest(key=key):
                self.card['offers'][1] = dict(row, item_id='b', **{key: None})
                self.assertEqual(self.check(stage, 'complete')['rule_id'], rid)
        self.schema['fields'][2]['fields'].pop()
        with self.assertRaises(ValueError):
            self.api.validate_funnel(self.schema, self.config)

    def test_scalar_null_and_visible_order(self):
        rules = self.config['rules']
        rules.insert(0, rule('unknown', dict(op='is_null', field='stock'), 'Уточнить'))
        self.assertEqual(self.check('Уточнить', 'complete')['rule_id'], 'unknown')
        self.card['stock'] = 'no'
        rules.insert(0, rule('custom', eq('stock', 'no'), 'Уточнить'))
        self.assertEqual(self.check('Уточнить', 'complete')['rule_id'], 'custom')
        rules.append(rules.pop(0))
        self.assertEqual(self.check('Нет', 'complete')['rule_id'], 'none')

    def test_manual_change_preserves_other_axes_and_plan(self):
        state = self.check('Нет', 'retry', line='busy', stage='Нет', retry_allowed=True)
        before = deepcopy((self.config, state))
        changed = self.api.change_stage(self.config, state, 'Позже')
        self.assertEqual(changed, dict(state, stage='Позже'))
        with self.assertRaises(ValueError):
            self.api.change_stage(self.config, state, 'gone')
        self.assertEqual((self.config, state), before)

    def test_line_outcomes_are_not_spoken_refusals(self):
        self.check('Нет', 'retry', line='no_answer', stage='Нет', retry_allowed=True)
        for line in ('busy', 'no_answer', 'failed', 'rejected'):
            for allowed in (False, True):
                with self.subTest(line=line, allowed=allowed):
                    retry = allowed and line in ('busy', 'no_answer')
                    self.check('Нет', 'retry' if retry else 'manager_review', line=line,
                               stage='Нет', retry_allowed=allowed)

    def test_trigger_needs_agreement_and_uses_local_dates(self):
        self.card['stock'] = 'later'
        self.check('Позже', 'manager_review', retry_allowed=True)
        for flag in ('allowed', 'confirmed'):
            self.check('Позже', 'manager_review', slot=dict(slot(), **{flag: False}))
        self.check('Позже', 'callback_evening', slot=slot(), retry_allowed=True)
        self.check('Позже', 'schedule_date', slot=slot('2026-12-19', '2026-12-18T21:02:00Z'))
        out = self.check('Позже', 'manager_review', slot=slot(), mandatory_review=True,
                         retry_allowed=True)
        self.assertIs(out['urgent'], True)

    def test_trigger_condition_controls_review(self):
        self.card['stock'] = 'no'
        self.config['triggers'] = [dict(rule_id='audit', when=eq('busy', False),
                                        next_action='manager_review')]
        self.check('Нет', 'manager_review')
        self.config['triggers'][0]['when'] = eq('busy', True)
        self.check('Нет', 'complete')

    def test_silence_busy_and_confirmed_goods(self):
        self.config['positions_field'] = 'offers'
        self.config['busy_rule_id'] = 'occupied'
        self.check('Старт', 'manager_review', silence=True)
        self.card['busy'] = True
        out = self.check('Занят', 'manager_review', hangup=True)
        self.assertEqual(out['reason'], 'busy_without_agreed_time')
        self.assertIs(out['urgent'], True)
        self.check('Занят', 'callback_evening', slot=slot())
        self.card['offers'] = [dict(item_id='a', x=20, vat=True)]
        self.check('Партии', 'callback_evening', stage='Партии', slot=slot())
        self.card.update(stock='yes', busy=False)
        self.assertEqual(self.check('Партии', 'complete')['rule_id'], 'goods')
        self.card['offers'][0]['vat'] = None
        for failures in (0, 1):
            with self.subTest(failures=failures):
                ctx = dict(hangup=True, open_question='offers/a/vat', failures=failures)
                self.check('Партии', 'manager_review', **ctx)
                self.check('Партии', 'callback_evening', slot=slot(), **ctx)

    def test_rule_rename_cannot_imply_busy(self):
        self.card['stock'] = 'no'
        self.config['rules'] = [rule('normal', eq('stock', 'no'), 'Нет')]
        baseline = self.check('Нет', 'complete')
        self.assertEqual(baseline['rule_id'], 'normal')
        self.config['rules'][0]['rule_id'] = 'occupied'
        self.assertEqual(self.check('Нет', 'complete'), dict(baseline, rule_id='occupied'))

    def test_explicit_busy_binding_survives_rename_and_preserves_positions(self):
        self.config['positions_field'] = 'offers'
        self.schema['fields'][1]['key'] = 'in_meeting'
        del self.card['busy']
        self.card['in_meeting'] = True
        self.config['rules'][1] = rule('r17', eq('in_meeting'), 'Занят')
        self.config['busy_rule_id'] = 'r17'
        out = self.check('Занят', 'manager_review', hangup=True, retry_allowed=True)
        self.assertEqual((out['rule_id'], out['reason']), ('r17', 'busy_without_agreed_time'))
        self.assertIs(out['urgent'], True)
        self.card['offers'] = [dict(item_id='a', x=20, vat=True),
                               dict(item_id='b', x=5, vat=False)]
        self.check('Партии', 'callback_evening', stage='Партии', slot=slot())
        with self.assertRaises(ValueError):
            self.api.validate_funnel(self.schema, dict(self.config, busy_rule_id='deleted'))

    def test_owner_ban_route_rejects_every_non_null_stage(self):
        for stage in [*self.config['stages'], 'gone', '', False, 0]:
            with self.subTest(stage=stage):
                bad = deepcopy(self.config)
                bad['refusal_routes']['do_not_call']['stage'] = stage
                with self.assertRaises(ValueError):
                    self.api.validate_funnel(self.schema, bad)
        self.config['refusal_routes']['non_target']['stage'] = None
        with self.assertRaises(ValueError):
            self.api.validate_funnel(self.schema, self.config)

    def test_owner_ban_keeps_previous_stage_or_first_confirmed_goods(self):
        self.config['positions_field'] = 'offers'
        for stock, offers, expected in [('no', [], 'Позже'),
                                        ('yes', [dict(item_id='a', x=10, vat=False)], 'Партии')]:
            with self.subTest(stock=stock):
                self.card.update(stock=stock, offers=offers)
                out = self.check(expected, 'manager_review', stage='Позже', slot=slot(),
                                 refusal='refused_do_not_call', refusal_reason='do_not_call',
                                 retry_allowed=True)
                self.assertEqual((out['scope'], out['rule_id'], out['reason']),
                                 ('owner', 'ban', 'do_not_call'))

    def add_contacts(self):
        self.schema['fields'].append(dict(key='contacts', type='array<object>',
                                          fields=[dict(key='name', type='string')]))
        self.card.update(stock='no', contacts=[dict(item_id='c', name='Тест')])

    def check_owner_ban(self, expected_stage):
        out = self.check(expected_stage, 'manager_review', stage='Позже', slot=slot(),
                         refusal='refused_do_not_call', refusal_reason='do_not_call',
                         retry_allowed=True)
        self.assertEqual((out['scope'], out['rule_id'], out['reason']),
                         ('owner', 'ban', 'do_not_call'))

    def test_only_contacts_table_is_not_goods(self):
        self.schema['fields'].pop(2)
        del self.card['offers']
        self.add_contacts()
        self.check_owner_ban('Позже')

    def test_contacts_do_not_override_empty_offers(self):
        self.add_contacts()
        self.check_owner_ban('Позже')
        self.config['positions_field'] = 'offers'
        self.check_owner_ban('Позже')

    def test_renamed_positions_require_updated_binding(self):
        self.card.update(stock='yes', offers=[dict(item_id='a', x=10, vat=False)])
        self.check_owner_ban('Позже')
        self.config['positions_field'] = 'offers'
        self.schema['fields'][2]['key'] = 'lots'
        self.card['lots'] = self.card.pop('offers')
        with self.assertRaises(ValueError):
            self.api.validate_funnel(self.schema, self.config)
        self.config['positions_field'] = 'lots'
        self.check_owner_ban('Партии')

    def test_positions_field_requires_top_level_table(self):
        for field in ('missing', 'stock', 'offers.x', 'x', 1, ['offers']):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.api.validate_funnel(self.schema, dict(self.config, positions_field=field))

    def test_answered_cannot_retry_even_with_matching_trigger(self):
        self.card['stock'] = 'no'
        self.check('Нет', 'complete', retry_allowed=True)
        self.config['triggers'] = [dict(rule_id='again', when=eq('stock', 'no'),
                                        next_action='retry')]
        self.check('Нет', 'manager_review', retry_allowed=True)

    def test_refusal_scope_priority_and_no_reactivation(self):
        ctx = dict(slot=slot(), retry_allowed=True, mandatory_review=True)
        out = self.check('Вне профиля', 'manager_review', refusal='refused_non_target',
                         refusal_reason='non_target', **ctx)
        self.assertEqual((out['scope'], out['rule_id']), ('campaign', 'local'))
        out = self.check('Нет', 'manager_review', stage='Нет', refusal='refused_do_not_call',
                         refusal_status='refused_non_target', refusal_reason='do_not_call', **ctx)
        self.assertEqual((out['scope'], out['rule_id']), ('owner', 'ban'))
        self.check('Нет', 'manager_review', stage='Нет', refusal='refused_do_not_call',
                   refusal_status='refused_do_not_call', slot=slot())
