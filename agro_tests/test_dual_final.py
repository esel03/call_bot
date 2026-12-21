"""Finalization, sealed observations, partial transcripts, operator edits and replay."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from agrobot import dual_final, post_call
from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_plan import training_map
from agrobot.dual_quotes import source
from dual_support import synthetic
from test_dual_dialogue import DIALOGUE
import test_post_call33_06 as existing


def training(path, key=None, *, shadow=False, active=False):
    q = Reports(path)
    mid = q.create_manager('Илья', 'agro')['id']
    cid = q.create_campaign(mid, 'Проверка', 'agro')['id']
    q.publish(cid, q.preview(cid, 1, 1)['token'], uuid4().hex)
    ops = ['call_review'] if not active else ['call_plan','turn_review','call_review']
    dual = Dual(path, 'local', config=synthetic('local', cid, key, purposes=ops, extra=['stock'],
                                               shadow=['call_review'] if shadow else ()))
    scope = dict(campaign=cid, contact='training', attempt=uuid4().hex, profile=1, card=1, plan=1)
    mapping = training_map(q, cid, 1, 'repeat', dual=dual, session_id=scope['attempt'])
    session = DualDialogue(mapping, scope=scope, dual=dual)
    for n, phrase in enumerate(DIALOGUE):
        question = session.final(phrase, turn_id=f'line-{n}', revision=0)
        if question:
            if session.before_audio():
                question = session.selected
            response = uuid4().hex
            assert session.sent(question['id'], response)
            assert session.playback('playback_started', question['id'], response)
            assert session.playback('playback_done', question['id'], response)
    return dual, scope, session.close()


def work(case, key=None, required=False, confirmed=False):
    # Reuse the production publication, reservation, queue and completion path.
    case.start(rows=[dict(existing.P1, price=None, shipment=None)], stage=existing.GOODS)
    dual = Dual(case.path, 'cooperative', config=synthetic('cooperative', 'grain', key,
                purposes=['call_review'], required=['call_review'] if required else []))
    scope = dict(campaign='grain', contact=str(case.cid), attempt=case.key['attempt_id'], profile=case.cfg['manager_version'],
                 card=5, plan=1)
    turns = []
    changes, deliveries = [], []
    def say(text):
        n = len(turns)+1
        turn = dict(number=n, turn_id=str(n), revision=1, role='subscriber', text=text)
        case.say(str(n), text)
        turns.append(turn)
        return source(turn, 0, len(text))
    change = dict(table_id='offers', item_id='P1', previous=None, unit=None, confirmation=None)
    price = dict(change, field='offers.price', value=15200, version=6, status='pending', source=say('15200'))
    changes.append(price)
    if confirmed:
        for kind in ('playback_started','playback_done'):
            deliveries.append(dict(kind=kind, question_id='check', response_id='spoken', text='Цена 15200, верно?',
                turn_number=1, fields=[{k:price[k] for k in ('field','item_id','unit','version','value')}]))
        price.update(confirmation=dict(say('Да, верно'), question_id='check', response_id='spoken'), status='confirmed')
    shipment = dict(change, field='offers.shipment', value='самовывоз', version=7, status='accepted',
                    source=say('самовывоз'))
    changes.append(shipment)
    snap = dict(schema=case.cfg['blocks']['schema'], initial_card=deepcopy(case.base), card=deepcopy(case.base),
                turns=turns, changes=changes, deliveries=deliveries, open=[], review=[], stopped=None, late=[],
                profile_version=scope['profile'], card_version=5, plan_revision=1)
    snap['card']['offers'][0]['shipment'] = 'самовывоз'
    if confirmed:
        snap['card']['offers'][0]['price'] = 15200
    dual_final.capture(case.db, dual, scope, snap)
    case.close_line()
    return dual, scope, snap, case.take()


class FinalReview(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.path = Path(self.home)/'school.db'

    def case(self):
        case = existing.Finalize()
        self.addCleanup(case.doCleanups)
        return case

    def test_training_is_isolated(self):
        dual, scope, snap = training(self.path)
        with closing(dual.connect()) as db:
            def data():
                return {name:list(db.execute('SELECT * FROM "' + name + '"')) for name, in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'dual_%'")}
            before = data()
            result = dual_final.training_report(dual, scope, snap)
            self.assertEqual(before, data())
            self.assertEqual(db.execute('SELECT count(*) FROM dual_outcomes').fetchone()[0], 0)
        a,b = result['card']['offers']
        self.assertEqual((a['price'], a['volume'], a['vat']), (15200,500,'без НДС'))
        self.assertEqual((b['product'], b.get('price')), ('ячмень', None))
        self.assertFalse(result['automatic_callback'])
        self.assertEqual(result['verification']['state'], 'no_key')

    def test_invalid_confirmation_and_quote(self):
        dual, scope, snap = training(self.path)
        for key in ('quote','revision','turn_id','role','end'):
            attack = deepcopy(snap)
            price = next(c for c in attack['changes'] if c['field']=='offers.price' and c['value']==15200)
            price['source'][key] = 'invalid'
            result = dual_final.training_report(None, scope, attack)
            self.assertEqual(result['card']['offers'][0]['price'],14800)
        for d in snap['deliveries']:
            if d['kind']=='playback_done':
                d['kind'] = 'playback_aborted'
        self.assertEqual(dual_final.training_report(None, scope, snap)['card']['offers'][0]['price'],14800)

    def test_replay_and_immutable_bundle(self):
        case = self.case()
        dual, scope, snap, packet = work(case)
        dual_final.capture(case.db, dual, scope, snap)
        with self.assertRaises(ValueError):
            dual_final.capture(case.db, dual, scope, dict(snap,stopped='other'))
        before = deepcopy(packet)
        case.db.close()
        case.reopen()
        first = post_call.finalize(case.db, existing.ACTOR, packet, dual=dual)
        case.db.close()
        case.reopen()
        self.assertEqual(first, post_call.finalize(case.db, existing.ACTOR, packet, dual=dual))
        self.assertEqual(packet,before)
        self.assertEqual(len(case.jobs(case.cid)),1)
        self.assertEqual(case.db.execute('SELECT count(*) FROM dual_outcomes').fetchone()[0],1)
        card = case.card(case.cid)
        self.assertEqual(card['offers'][0]['shipment'],'самовывоз')
        self.assertIsNone(card['offers'][0]['price'])
        self.assertEqual(card['facts']['offers/P1/shipment']['source']['quote'],'самовывоз')

    def test_required_failure(self):
        case = self.case()
        dual, scope, snap, packet = work(case, required=True)
        event = post_call.finalize(case.db,existing.ACTOR,packet,dual=dual)
        self.assertEqual(event['axes']['next_action'], 'manager_review')
        self.assertEqual(len(case.jobs(case.cid)),1)
        self.assertEqual(case.card(case.cid)['offers'][0]['shipment'],'самовывоз')

    def test_operator_edit_independent_sibling(self):
        case = self.case()
        dual, scope, snap, packet = work(case, confirmed=True)
        with case.db as db:
            db.execute("""UPDATE attempt_cards SET card=json_set(card,'$.offers[0].price',18450,'$.card_version',6)
                          WHERE contact_id=?""", (case.cid,))
        first = post_call.finalize(case.db,existing.ACTOR,packet,dual=dual)
        self.assertEqual(first['axes']['next_action'],'manager_review')
        card = case.card(case.cid)
        self.assertEqual((card['offers'][0]['price'], card['offers'][0]['shipment']), (18450,'самовывоз'))
        report = json.loads(case.db.execute('SELECT report FROM dual_outcomes').fetchone()[0])
        change = report['changes'][0]
        self.assertEqual((change['decision'], change['current'], change['value']),('conflict',18450,15200))
        self.assertEqual(len(case.jobs(case.cid)),1)
