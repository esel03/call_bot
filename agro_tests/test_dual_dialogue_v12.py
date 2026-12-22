"""Д1, Д2, ФК-01. In-memory event order, isolated SQLite and an opt-in real model run.

The transport below replays protocol events solely to control order, cancellation,
and malformed data. It is not evidence of provider interpretation or playback.
Real prepared speech and model calls are checked by separate opt-in runs.
"""
from contextlib import closing
from copy import deepcopy
from threading import Event
from uuid import uuid4
import json
import unittest

from agrobot.dual import Dual
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_line import LineQuestions
from agrobot.dual_plan import training_map, training_example
from agrobot.dual_quotes import words
from dual_support import synthetic
import test_dual_dialogue as base

LONG = ('По пшенице сейчас пятнадцать тысяч за тонну, включая НДС, '
        'точнее, пятнадцать двести, тоже с НДС')
LATER = 'Смогу отгрузить попозже'
QUESTION = 'Когда сможете отгрузить?'


def publish_optional(q, cid):
    c = q.campaign(cid)
    fields = next(f['fields'] for f in c['blocks']['schema']['fields'] if f['key']=='offers')
    # This optional-only questionnaire still has a legitimate collection goal.
    for field in [*fields, *c['blocks']['schema']['fields']]:
        if field.get('required_for_completion'):
            field['required_for_completion'] = False
    fields.extend([
        dict(key='next_load',label='Срок отгрузки',type='string',ask_in_call=True,
             required_for_completion=False,question=QUESTION),
        dict(key='container',label='Тара',type='string',ask_in_call=True,
             required_for_completion=False,question='Какую тару используете?')])
    c['blocks']['dialogue'].update(confirmation_groups=[],
        optional_questions=[dict(path='offers.next_load',text=QUESTION,priority=88,
                                 trigger_terms=['попозже','позже'])])
    # No tax survey in this independent logistics-only exercise.
    next(f for f in fields if f['key']=='vat')['ask_in_call'] = False
    q.edit_campaign(cid,c['version'],c['name'],c['blocks'])
    c = q.campaign(cid)
    q.publish(cid,q.preview(cid,c['version'],c['manager_version'])['token'],uuid4().hex)
    return training_map(q,cid,q.campaign(cid)['published_version'],'vat')


class EventOrder:
    def __init__(self, *, paused=False, duplicate=False, bad_alias=False):
        self.started,self.release = Event(),Event()
        self.requests = []
        self.duplicate,self.bad_alias = duplicate,bad_alias
        if not paused:
            self.release.set()

    def __call__(self,envelope,instruction,*,control):
        assert envelope['operation']=='turn_review'
        data = envelope['data']
        self.requests.append(deepcopy(envelope))
        self.started.set()
        if not self.release.wait(control.remaining()):
            raise TimeoutError
        control.remaining()
        actions=[]
        if data['text']==LATER:
            alias = next(k['item_alias'] for k in data['known'] if k['field']=='offers.product')
            item = dict(kind='add_question',item_alias='other' if self.bad_alias else alias,
                        field='offers.next_load',reason='ambiguous',question=QUESTION,
                        source=dict(quote=LATER,start=0,end=len(LATER)))
            actions = [item,item] if self.duplicate else [item]
        return dict(operation='turn_review',schema_version=1,request_alias=envelope['request_alias'],
                    result=dict(actions=actions))


def provider(q,cid,mapping,transport,*,hidden=()):
    from agrobot.dual_dialogue import _specs
    fields = set(dict(_specs(mapping['schema'])))
    cfg=synthetic(q.owner,cid,purposes=['turn_review'],extra=fields)
    cfg['campaigns'][cid]['turn_review']['fields']=sorted(fields-set(hidden)|{'text'})
    return Dual(q.path,q.owner,config=cfg,transport=transport)


def session(mapping,cid,dual=None):
    return DualDialogue(mapping,scope=dict(campaign=cid,contact='school',attempt=uuid4().hex,
                        profile=mapping['manager_version'],plan=mapping['revision'],card=mapping['card_version']),
                        dual=dual)


class Conversations12(unittest.TestCase):
    def setUp(self):
        old = base.DialogueTests()
        self.addCleanup(old.doCleanups)
        old.setUp()
        self.q,self.cid,self.mid,self.map = old.q,old.cid,old.mid,old.map

    def optional(self, *, hidden=(), **delivery):
        mapping = publish_optional(self.q,self.cid)
        self.assertEqual([q['path'] for q in mapping['questions']],['offers.container'])
        self.assertEqual(mapping['optional_questions'][0]['text'],QUESTION)
        order = EventOrder(**delivery)
        self.addCleanup(order.release.set)
        dual = provider(self.q,self.cid,mapping,order,hidden=hidden)
        d = session(mapping,self.cid,dual)
        self.addCleanup(d.close)
        return d,order

    def test_long_correction_same_utterance_collapses_to_last_amount(self):
        for phrase in (LONG,'Цена 17000 рублей за тонну, с НДС, поправка, 17900, тоже с НДС'):
            with self.subTest(phrase=phrase):
                d=session(self.map,self.cid)
                d.final('Здравствуйте')
                base.receive(d)
                q=d.final(phrase)
                expected=15200 if phrase==LONG else 17900
                self.assertEqual([f['value'] for f in q['fields']],[expected,'включён'])
                base.receive(d)
                d.final('Да, всё верно')
                r=d.close()
                self.assertEqual(r['card']['offers'][0]['price'],expected)
                price=[f for f in r['changes'] if f['field']=='offers.price']
                self.assertEqual([f['status'] for f in price],['superseded','confirmed'])
                self.assertEqual(price[-1]['replaces_version'],price[0]['version'])
                self.assertEqual(price[-1]['unit_source'],price[0]['source'])
                for f in price:
                    s=f['source']
                    self.assertEqual(phrase[s['start']:s['end']],s['quote'])

    def test_correction_in_another_schema_has_literal_unit_chain(self):
        cid=self.q.create_campaign(self.mid,'Прокат','rental')['id']
        self.q.publish(cid,self.q.preview(cid,1,1)['token'],uuid4().hex)
        mapping=training_map(self.q,cid,1,dict(items=[dict(item_id='R1',model='Дрель')]))
        d=session(mapping,cid)
        d.final('Алло')
        base.receive(d)
        unit=d.specs['items.days']['unit']
        q=d.final(f'Срок 5 {unit}, точнее, 7')
        self.assertEqual([(v['field'],v['value']) for v in q['fields']],[('items.days',7)])
        base.receive(d)
        d.final('Да')
        changes=d.close()['changes']
        self.assertEqual(changes[-1]['unit_source']['quote'],'5 '+unit)
        self.assertEqual(changes[-1]['source']['quote'],'7')

    def test_uncertain_correction_revokes_prior_candidate(self):
        for phrase in ('Нет, не помню точную сумму', 'Точнее, не знаю', 'Нет, за партию'):
            with self.subTest(phrase=phrase):
                d=session(self.map,self.cid)
                for text in base.DIALOGUE[:2]:
                    d.final(text)
                    base.receive(d)
                q=d.final(phrase)
                self.assertNotIn('15000',q['text'])
                self.assertFalse(any(f['field']=='offers.price' for f in q['fields']))
                base.receive(d)
                d.final('Да')
                self.assertEqual(d.card['offers'][0]['price'],14800)

    def test_busy_variants_do_not_restart_survey(self):
        for phrase in ('Я сейчас за рулём, говорить неудобно','Сейчас неудобно разговаривать',
                       'Сейчас некогда', 'Я не могу сейчас говорить'):
            with self.subTest(phrase=phrase):
                d=session(self.map,self.cid)
                d.final('Алло')
                base.receive(d)
                self.assertIsNone(d.final(phrase))
                self.assertEqual(d.stopped,'busy')
                self.assertNotIn('callback_at',d.card)

    def test_separate_confirmation_when_joint_permission_absent(self):
        for groups in (None,[]):
            mapping=deepcopy(self.map)
            if groups is None:
                mapping.pop('confirmation_groups',None)
            else:
                mapping['confirmation_groups']=groups
            d=session(mapping,self.cid)
            d.final('Алло')
            base.receive(d)
            first=d.final(base.DIALOGUE[1])
            self.assertEqual([f['field'] for f in first['fields']],['offers.price'])
            base.receive(d)
            second=d.final('Да, верно')
            self.assertEqual([f['field'] for f in second['fields']],['offers.vat'])
            self.assertFalse(d.card['offers'][0].get('vat'))
            base.receive(d)
            d.final('Да')
            self.assertEqual(d.card['offers'][0]['vat'],'без НДС')

    def test_generation_proof_cannot_be_replaced_by_response_id(self):
        d=session(self.map,self.cid)
        d.final('Алло')
        base.receive(d)
        q=d.final(base.DIALOGUE[1])
        self.assertTrue(d.sent(q['id'],'clip',generation=11))
        self.assertFalse(d.playback('playback_started',q['id'],'clip',generation=10))
        self.assertTrue(d.playback('playback_started',q['id'],'clip',generation=11))
        self.assertFalse(d.playback('playback_done',q['id'],'clip',generation=12))
        self.assertFalse(d.playback('playback_done',q['id'],'clip'))
        d.final('Да')
        self.assertEqual(d.card['offers'][0]['price'],14800)
        self.assertFalse(d.playback('playback_done',q['id'],'clip',generation=11))

    def test_verified_unit_context_and_entire_group_in_proof(self):
        d=session(self.map,self.cid)
        for text in base.DIALOGUE[:3]:
            q=d.final(text)
            base.receive(d)
        d.final('Да')
        r=d.close()
        verified=[v for v in r['changes'] if v['status']=='confirmed']
        self.assertEqual(len(verified),2)
        for v in verified:
            c=v['confirmation']
            self.assertEqual(c['fields'],q['fields'])
            matching=[e for e in r['deliveries'] if e['response_id']==c['response_id']]
            self.assertEqual([e['generation'] for e in matching],[c['generation']]*2)
            self.assertEqual(c['number'],matching[1]['turn_number']+1)
        price=next(v for v in verified if v['field']=='offers.price')
        self.assertEqual(price['unit_source']['quote'],'15 тысяч за тонну')

    def test_two_aborted_attempts_do_not_consume_clarification_limit(self):
        d=session(self.map,self.cid)
        for _ in range(2):
            d.final('Алло')
            base.receive(d,done=False)
            d.final('Не знаю')
            d.interrupt()
        self.assertNotIn(('offers.price','P1'),d.deferred)
        self.assertFalse(d.attempts)

    def test_hidden_field_excludes_free_text_and_history(self):
        d,order=self.optional(hidden=['offers.price'])
        self.assertIsNotNone(d.final(LATER))
        for _,worker in d.jobs.values():
            worker.result(timeout=3)
        r=d.close()
        self.assertFalse(order.requests)
        with closing(d.dual.connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM dual_jobs').fetchone()[0],0)
        self.assertNotIn('raw',r)

    def test_late_order_and_binding_on_published_optional_field(self):
        d,order=self.optional(paused=True,duplicate=True)
        q=d.final(LATER,turn_id='local_turn',revision=9)
        self.assertEqual(q['path'],'offers.container')
        self.assertTrue(order.started.wait(1))
        base.receive(d)
        order.release.set()
        (ticket,worker),=d.jobs.values()
        worker.result(timeout=3)
        with closing(d.dual.connect()) as db:
            binding=json.loads(db.execute('SELECT binding FROM dual_jobs').fetchone()[0])['binding']
        self.assertEqual((binding['session'],binding['turn'],binding['revision']),
                         (d.session,'local_turn',9))
        self.assertIn(binding['channel'],('studio','engine','browser'))
        self.assertIs(type(binding['queue']),int)
        self.assertNotIn(d.session,json.dumps(order.requests))
        self.assertNotIn('local_turn',json.dumps(order.requests))
        next_q=d.final('Мешки')
        self.assertEqual(next_q['path'],'offers.next_load')
        self.assertIn(QUESTION.lower(),next_q['text'].lower())
        self.assertEqual(len([v for p,v in d.queue.items() if p[0]=='offers.next_load']),1)
        base.receive(d)
        d.final('Завтра')
        self.assertEqual(d.card['offers'][0]['next_load'],'Завтра')
        r=d.close()
        self.assertEqual(len([e for e in r['deliveries'] if e['path']=='offers.next_load'
                              and e['kind']=='playback_done']),1)

    def test_unrelated_alias_does_not_add_question(self):
        d,order=self.optional(bad_alias=True)
        d.final(LATER)
        (_,worker),=d.jobs.values()
        worker.result(timeout=3)
        base.receive(d)
        d.final('Мешки')
        self.assertFalse(any(p=='offers.next_load' for p,i in d.queue))

    def test_no_result_no_wait_and_late_message_cannot_reopen(self):
        d,order=self.optional(paused=True)
        self.assertEqual(d.final(LATER)['path'],'offers.container')
        self.assertTrue(order.started.wait(1))
        base.receive(d)
        snapshot=d.close()
        self.assertEqual([r['field'] for r in snapshot['open']],['offers.container'])
        order.release.set()
        self.assertEqual(d.snapshot(),snapshot)
        self.assertEqual(len(order.requests),1)

    def test_same_section_9_with_early_late_and_absent_checks(self):
        for mode in ('early','late','none'):
            with self.subTest(mode=mode):
                order=EventOrder(paused=mode=='late')
                dual=provider(self.q,self.cid,self.map,order) if mode!='none' else None
                d=session(self.map,self.cid,dual)
                for i,text in enumerate(base.DIALOGUE):
                    q=d.final(text,turn_id='speech'+str(i),revision=7)
                    self.assertIsNone(d.final(text,turn_id='speech'+str(i),revision=7))
                    if q is None:
                        break
                    jobs=list(d.jobs.values())
                    if mode=='early':
                        for _,worker in jobs:
                            worker.result(timeout=3)
                    base.receive(d)
                    if mode=='late':
                        order.release.set()
                        for _,worker in jobs:
                            worker.result(timeout=3)
                        order.release.clear()
                r=d.close()
                self.assertEqual(len(order.requests),0 if mode=='none' else 4)
                a,b=r['card']['offers']
                self.assertEqual((a['price'],a['volume'],a['vat']),(15200,500,'без НДС'))
                self.assertEqual((b['product'],b.get('volume')),('ячмень',None))
                self.assertEqual([e['path'] for e in r['deliveries'] if e['kind']=='playback_done'],
                    ['offers.price','offers.price','offers.price','offers.volume'])
