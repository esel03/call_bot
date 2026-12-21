"""П1–П2 версии 1.2. Настоящие SQLite, публикация и резервирование.

Приёмник изолированной отправки наблюдает байты и разрыв соединения. Он
никогда не возвращает вымышленные ответы или результаты внешней модели.
"""
from datetime import datetime, timezone, timedelta
from copy import deepcopy
from uuid import uuid4
import json
import unittest

from agrobot import commands, dual_plan, resources, storage
from agrobot.dual import Dual
from dual_support import synthetic
import test_dual_plan as original


class Admission12(unittest.TestCase):
    setUp = original.Planning.setUp
    start = original.Planning.start
    reserve = original.Planning.reserve
    clock = original.Planning.clock
    prepare = original.Planning.prepare
    provider = original.Planning.provider
    assert_released = original.Planning.assert_released
    denied_dispatch = original.Planning.denied_dispatch

    def receive(self, observe, *, required=False, allow=None):
        config = synthetic(self.queue.owner, self.cid, purposes=['call_plan'],
                           required=['call_plan'] if required else [], extra=['stock'])
        if allow is not None:
            config['campaigns'][self.cid]['call_plan']['fields'] = allow
        self.captured = []

        def accept(envelope, instruction, *, control):
            self.captured.append(envelope)
            self.assertFalse(self.db.in_transaction)
            observe(control)
            raise ConnectionResetError('end of isolated recording')

        return Dual(self.path, self.queue.owner, config=config, transport=accept)

    def test_expiry_limits_request_from_creation(self):
        stop = (datetime.now(timezone.utc)+timedelta(days=1)).replace(
            hour=9, minute=0, second=2, microsecond=0)
        self.start(ends_at=stop.isoformat())
        budgets = []

        def expire(control):
            budgets.append(control.remaining())
            self.instant += timedelta(seconds=2)

        result = self.prepare(self.receive(expire, required=True))
        self.assertEqual(len(budgets), 1)
        self.assertGreater(budgets[0], 0)
        self.assertLessEqual(budgets[0], 2)
        self.assertEqual((result['status'], result['reason']), ('held', 'plan_expired'))
        self.assert_released()

    def test_authorized_projection_excludes_known_fields_and_private_binding(self):
        self.start('vat')
        result = self.prepare(self.receive(lambda control: control.remaining(), allow=['offers.vat']))
        self.assertEqual(len(self.captured), 1)
        raw = json.dumps(self.captured[0], ensure_ascii=False)
        for word in ('ячмень', '12100', '230', 'самовывоз', 'offers.price', 'offers.product',
                     self.generation['reservation_id'], self.jid, self.snapshot['snapshot_id']):
            # Случайные псевдонимы могут содержать короткие последовательности цифр.
            if word.isdigit():
                self.assertNotIn(': ' + word, raw)
            else:
                self.assertNotIn(word, raw)
        self.assertEqual([q['path'] for q in result['plan']['questions']], ['offers.vat'])
        fields = self.captured[0]['data']['fields']
        self.assertEqual([f['field'] for f in fields], ['offers.vat'])
        job = self.db.execute('SELECT binding FROM dual_jobs').fetchone()
        binding = json.loads(job['binding'])['binding']
        for k, v in dict(self.generation, job_id=self.jid, publication=self.snapshot['config_version'],
                         snapshot_id=self.snapshot['snapshot_id'], revision=1, plan_version=1).items():
            self.assertEqual(binding[k], v)
        self.assertEqual(binding['schema'], dual_plan._digest(self.snapshot['blocks']['schema']))
        self.assertEqual(binding['run_id'], self.scope['run_id'])

    def test_value_mentioned_inside_a_question_is_protected(self):
        local = dual_plan.build_map(self.view, dual_plan.training_example('vat'))
        local['questions'][0]['text'] = 'Какие условия НДС для ячменя по 12100 рублей?'
        with self.assertRaisesRegex(ValueError, 'export_denied'):
            dual_plan._payload(local, ['offers.vat'], uuid4().hex)
        local['questions'][0]['text'] = 'НДС по условиям самовывоз?'
        with self.assertRaisesRegex(ValueError, 'export_denied'):
            dual_plan._payload(local, ['offers.vat'], uuid4().hex)

    def test_old_generation_cannot_steal_another_reservation(self):
        self.start()
        previous = dict(self.generation)
        first = self.contact

        def reassign(control):
            with self.db:
                storage.begin_write(self.db)
                run = self.store._run(self.scope)
                job = self.db.execute('SELECT * FROM attempt_jobs WHERE job_id=?', (self.jid,)).fetchone()
                self.assertEqual(resources.release(self.db, run, job, previous['reservation_id'],
                                                   previous['claim_version'], self.instant), 'applied')
            self.reserve()

        result = self.prepare(self.receive(reassign))
        self.assertEqual(result['status'], 'stale')
        self.assertNotEqual(previous['reservation_id'], self.generation['reservation_id'])
        self.assertNotEqual(previous['admission_version'], self.generation['admission_version'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT reservation_id FROM reservations WHERE released_at IS NULL')
                         .fetchone()[0], self.generation['reservation_id'])
        self.assertEqual(self.db.execute('SELECT status FROM dialog_plan_checked WHERE reservation_id=?',
                                         (previous['reservation_id'],)).fetchone()[0], 'stale')
        follow = self.prepare(self.provider())
        self.assertEqual(follow['status'], 'ready')
        self.assertEqual(follow['plan']['questions'][0]['path'], 'offers.price' if first==self.contact else 'offers.vat')

    def test_blocked_during_outbound_never_dials(self):
        self.start()
        def ban(control):
            with self.db:
                commands.cancel_plans(self.db, commands._contact(self.db, self.scope, self.contact),
                                      now=commands.utc(self.instant))

        self.assertEqual(self.prepare(self.receive(ban, required=True))['status'], 'stale')
        self.assert_released()

    def test_mandatory_transport_failure_releases(self):
        self.start()
        result = self.prepare(self.receive(lambda control: control.remaining(), required=True))
        self.assertEqual(len(self.captured),1)
        self.assertEqual(result['status'],'held')
        self.assertTrue(result['reason'].endswith(':individual_required'))
        self.assert_released()

    def test_hidden_answer_is_not_a_gap(self):
        self.start('vat')
        dual = self.receive(lambda control: control.remaining(), required=True, allow=['offers.volume'])
        self.assertEqual(self.prepare(dual)['reason'], 'no_allowed_questions:individual_required')
        self.assertFalse(self.captured)
        self.assert_released()

    def test_publication_controls_grouping_and_conditional_questions(self):
        q = self.queue
        c = q.campaign(self.cid)
        blocks = c['blocks']
        fields = next(f['fields'] for f in blocks['schema']['fields'] if f['key']=='offers')
        fields.append(dict(key='next_load',label='Срок отгрузки',type='string',
                           ask_in_call=True,required_for_completion=False,question='Когда сможете отгрузить?'))
        d = blocks['dialogue']
        d['confirmation_groups'] = [['offers.price','offers.vat']]
        d['optional_questions'] = [dict(path='offers.next_load',text='Когда сможете отгрузить?',
                                        priority=88,trigger_terms=['попозже','позже'])]
        q.edit_campaign(self.cid, c['version'], c['name'], blocks)
        c = q.campaign(self.cid)
        q.publish(self.cid, q.preview(self.cid, c['version'], c['manager_version'])['token'], uuid4().hex)
        c = q.campaign(self.cid)
        plan = dual_plan.training_map(q,self.cid,c['published_version'],dual_plan.training_example('repeat'))
        self.assertEqual(plan['confirmation_groups'],d['confirmation_groups'])
        self.assertEqual(plan['optional_questions'],d['optional_questions'])
        self.assertNotIn('offers.next_load',[q['path'] for q in plan['questions']])

    def test_invalid_optional_or_combined_questions_denied(self):
        data = dual_plan.training_example('repeat')
        for patch in (dict(confirmation_groups=[['stock','offers.volume']]),
                      dict(confirmation_groups=[['offers.price','offers.price']]),
                      dict(confirmation_groups=[['offers.price','offers.quality']]),
                      dict(optional_questions=[dict(path='offers.price',text='Уточните цену?',
                              priority=80,trigger_terms=['потом'])]),
                      dict(optional_questions=[dict(path='missing',text='Когда сможете отгрузить?',
                              priority=80,trigger_terms=['потом'])])):
            view = deepcopy(self.view)
            view['blocks']['dialogue'].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                dual_plan.build_map(view, data)

    def test_empty_form_does_not_authorize_an_agreed_call(self):
        sample = dual_plan.training_example('vat')
        sample['offers'][0]['vat'] = 'включён'
        sample['facts']['offers/P1/vat'] = dict(value='включён',confirmation='confirmed',source='проверка')
        view = deepcopy(self.view)
        d = view['blocks']['dialogue']
        self.assertTrue(dual_plan._finished(dual_plan.build_map(view,sample)))
        d['plan_purpose']='free'
        self.assertFalse(dual_plan._finished(dual_plan.build_map(view,sample)))
        d['plan_purpose']='agreed'
        self.assertTrue(dual_plan._finished(dual_plan.build_map(view,sample)))
        with self.assertRaises(ValueError):
            d['plan_purpose']='unexpected'
            dual_plan.build_map(view,sample)

    def test_denied_mandatory_access_holds_before_outbound(self):
        self.start()
        dual = self.provider(required=['call_plan'])
        dual.rollback()
        result = self.prepare(dual)
        self.assertEqual((result['status'], result['reason']), ('held', 'access_closed:individual_required'))
        self.assert_released()

    def test_reserved_free_purpose_does_not_collect_fields(self):
        q = self.queue
        c = q.campaign(self.cid)
        c['blocks']['dialogue'].update(plan_purpose='free')
        q.edit_campaign(self.cid, c['version'], c['name'], c['blocks'])
        c = q.campaign(self.cid)
        q.publish(self.cid, q.preview(self.cid, c['version'], c['manager_version'])['token'], uuid4().hex)
        self.start()
        result = self.prepare(self.provider())
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['plan']['individual']['purpose_kind'], 'free')
        self.assertFalse(result['plan']['questions'])

    def test_training_group_never_overrides_publication(self):
        q = self.queue
        c = q.campaign(self.cid)
        self.assertFalse(dual_plan.build_map(self.view, dual_plan.training_example('repeat'))['confirmation_groups'])
        paired = dual_plan.training_map(q, self.cid, 1, 'repeat')
        self.assertEqual(paired['confirmation_groups'], [['offers.price', 'offers.vat']])
        c['blocks']['dialogue']['confirmation_groups'] = []
        q.edit_campaign(self.cid, c['version'], c['name'], c['blocks'])
        c = q.campaign(self.cid)
        q.publish(self.cid, q.preview(self.cid, c['version'], c['manager_version'])['token'], uuid4().hex)
        self.assertFalse(dual_plan.training_map(q, self.cid, q.campaign(self.cid)['published_version'],
                                                'repeat')['confirmation_groups'])

    def test_training_request_checks_live_publication(self):
        self.start()
        dual = self.receive(lambda control: control.remaining())
        mapping = dual_plan.training_map(self.queue, self.cid, 1, 'repeat', dual=dual)
        self.assertEqual(len(self.captured), 1)
        self.assertEqual(mapping['source'], 'local_card')

    def test_non_interview_column_cannot_leak_through_another_prompt(self):
        card = dual_plan.training_example('vat')
        card['harvest_date'] = 'Голубика'
        plan = dual_plan.build_map(self.view, card)
        self.assertNotIn('harvest_date', plan['card'])
        private = dual_plan._private_values(self.view, card)
        for text in ('Какой НДС, если Голубика?', 'НДС и offers.price?', 'НДС за контактное лицо?'):
            plan['questions'][0]['text'] = text
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'export_denied'):
                dual_plan._payload(plan, ['offers.vat'], uuid4().hex, private=private)
