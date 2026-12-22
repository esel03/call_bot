"""Private SQLite through real plan admission, ASR and delivery events and Post-Call.

This exercises the data path. No network, model substitution, calls or audio
transport. The admission test ends at the committed intent before any dial.
"""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import json
from threading import Lock
import unittest
from uuid import uuid4

from agrobot import (attempts, autonomous, autonomous_live, commands, completion,
                     dispatch, dual_plan, operation_input, post_call, storage)
from agrobot.dual_line import LineQuestions
from agrobot.line_session import _plan
from agrobot.line_session_policy import LineIdentity
from agrobot.question_session import QuestionSession
from agrobot.question_state import Event, Context
from test_dual_dialogue import DIALOGUE
import test_dual_plan as planning


def now():
    return datetime.now(timezone.utc)


class LineFlowTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = planning.Planning()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        q = fixture.queue
        # The registered source is the current clock. Give the isolated campaign
        # a valid window at any hour; do not override the production clock.
        campaign = q.campaign(fixture.cid)
        # §9 authorizes a joint readback on the published training campaign.
        # Neither the contact card nor the utterance can grant this permission.
        campaign['blocks']['dialogue']['confirmation_groups'] = [['offers.price', 'offers.vat']]
        zone = 'UTC' if 1 <= now().hour <= 22 else 'Asia/Tokyo'
        campaign['blocks']['delivery'].update(timezone=zone, window_start='00:00', window_end='23:59')
        q.edit_campaign(fixture.cid, campaign['version'], campaign['name'], campaign['blocks'])
        c = q.campaign(fixture.cid)
        q.publish(fixture.cid, q.preview(fixture.cid, c['version'], c['manager_version'])['token'], uuid4().hex)
        fixture.instant = now() - timedelta(seconds=5)
        command = dict(kind='start', version=0, command_id=uuid4().hex, contact_ids=fixture.contacts,
                       starts_at=fixture.instant.isoformat())
        receipt = q.command(fixture.cid, command)
        fixture.scope = dict(q.actor(fixture.cid), run_id=receipt['run_id'])
        fixture.db = self.db = db = storage.connect(fixture.path)
        self.addCleanup(db.close)
        fixture.store = store = attempts.AttemptStore(db, now)
        run = store._run(fixture.scope)
        with db:
            storage.begin_write(db)
            params = json.loads(run['settings'])
            self.route = {k: params[k] for k in ('profile_id', 'source')}
            fixture.snapshot = json.loads(db.execute('SELECT body FROM config_snapshots WHERE snapshot_id=?',
                                                       (params['snapshot_id'],)).fetchone()[0])
            limits = {entry['resource_key']: 2 for entry in autonomous.resources.balances(db, run['id'])
                      if entry['kind'] in autonomous_live._SHARED}
            self.assertTrue(autonomous_live._limits(db, run, limits, fixture.instant))
            fixture.contacts = [r[0] for r in db.execute('SELECT contact_id FROM attempt_jobs ORDER BY due_at,job_id')]
            for cid, sample in zip(fixture.contacts, ('repeat', 'vat')):
                row = db.execute('SELECT card FROM attempt_cards WHERE run=? AND contact_id=?',
                                 (run['id'], cid)).fetchone()
                card = json.loads(row[0])
                card.update(dual_plan.training_example(sample))
                db.execute('UPDATE attempt_cards SET card=? WHERE run=? AND contact_id=?',
                           (json.dumps(card), run['id'], cid))
        fixture.instant = now()
        fixture.reserve()

    def send(self, kind, **fields):
        event = dict(self.key, kind=kind, event_id=uuid4().hex, occurred_at=commands.utc(now()), **fields)
        result = completion.apply(self.db, self.actor, event)
        self.assertEqual(result['outcome'], 'applied', (kind, result))

    def admit(self, individual=True):
        t, db = self.fixture, self.db
        dual = self.dual = t.provider() if individual else None
        result = t.prepare(dual)
        self.assertEqual((result['status'], result['source']), ('ready', 'local_card' if individual else 'local_template'))
        live = dispatch.LiveRights()
        with t.queue.db() as other:
            rights = t.queue.live(other, t.queue.campaign(t.cid, other), published=True)
        self.assertTrue(live.replace(t.scope, 1, rights))
        data = dict(t.generation, job_id=t.jid, plan_version=1, revision=1, snapshot_id=t.snapshot['snapshot_id'])
        cmd = dict(scope=t.scope, command_id=uuid4().hex, expected_version=data['admission_version'],
                   kind='dispatch', occurred_at=commands.utc(now()), payload=data)
        self.actor = dict(owner_id=t.queue.owner, campaign_id=t.cid)
        # No adapter. Execute only the production intent writer, never .dispatch / .dial.
        with closing(dispatch.DispatchStore(t.path, now, None, live, dual=dual)) as gateway:
            with gateway._db as tx:
                storage.begin_write(tx)
                receipt, _ = gateway._prepare(cmd, json.dumps(cmd, sort_keys=True), commands.utc(now()), None)
                self.assertEqual(receipt['outcome'], 'applied')
            line = uuid4().hex
            gateway._ack(tx, receipt, dict(line_id=line, result='accepted'))
        aid = receipt['attempt_id']
        self.key = dict(scope=t.scope, job_id=t.jid, **t.generation, attempt_id=aid, line_id=line)
        self.send('line', status='dial_started', **self.route)
        self.send('line', status='answered', **self.route)
        record = operation_input.origin(db, self.actor, dict(t.scope, attempt_id=aid))
        self.assertEqual(operation_input.active_card(db, record)['card_version'], 1)
        revision, plan = _plan(db, record, receipt['event_id'])
        sid = uuid4().hex
        full = dict(record, contact_id=str(record['contact_id']), session_id=sid, bridge_id='bridge',
                    media_id='media-'+sid, dispatch_id=receipt['event_id'], revision=revision)
        who = self.who = LineIdentity(**{k: full[k] for k in LineIdentity.__dataclass_fields__})
        mapping = dual_plan.session_map(plan, who=who)
        with db:
            storage.begin_write(db)
            db.execute('UPDATE reservation_progress SET media_session_id=? WHERE reservation_id=?',
                       (sid, who.reservation_id))
        if not individual:
            self.assertIsNone(mapping)
            self.questions = QuestionSession(**self.actor, contact_id=who.contact_id,
                attempt_id=aid, line_id=line, session_id=sid)
            return
        self.line = LineQuestions(who, mapping, dual, db=db, actor=self.actor, script=t.snapshot['blocks']['dialogue'])
        self.questions = self.line.questions

    def turns(self, utterances):
        self.admit()
        line = self.line
        sources = []
        for n, text in enumerate(utterances):
            event = dict(line.address, kind='final', turn_id=str(n), revision=0, playback_epoch=n, text=text)
            self.assertTrue(line.final(event))
            sources.append((str(n), 0, n, text, True))
            q = line.row
            if not q:
                self.assertEqual(n, len(utterances)-1)
                break
            pair = uuid4().hex, n
            selected = line.questions.select(set()).active
            gate = Lock()
            self.assertTrue(line.questions.commit_audio(selected, pair, set(), gate.acquire,
                                                        text=q['text'], card_version=1))
            gate.release()
            self.assertTrue(line.frame(dict(q, response_id=pair[0], playback_epoch=pair[1])))
            for kind in ('playback_started', 'playback_done'):
                line.questions.apply(Event(kind, None, q['question_id'], *pair),
                                     Context(False, False, False, set(), (), False), **line.address)
                self.assertTrue(line.dialogue.playback(kind, q['question_id'], pair[0], generation=pair[1]))
        return sources

    def finish(self, sources, *, tail=None):
        db, who = self.db, self.who
        if self.dual:
            self.line.capture(tuple(sources))
            self.assertEqual(db.execute('SELECT count(*) FROM dual_snapshots').fetchone()[0], 1)
        view = dict(self.actor, contact_id=who.contact_id, attempt_id=who.attempt_id, line_id=who.line_id,
                    session_id=who.session_id, run_id=who.run_id, call_id=who.call_id, snapshot_id=who.snapshot_id,
                    manager_id=who.manager_id, card_version=1, plan_version=who.plan_version)
        saved = completion.capture(db, self.actor, self.key, view=view, questions=self.questions)
        self.assertEqual(saved['outcome'], 'applied')
        turn, revision, epoch, text, _ = tail or sources[-1]
        address = dict(call_id=who.call_id, session_id=who.session_id, turn_id=turn, playback_epoch=epoch)
        self.send('input_closed', state='speech', last_sequence=350, **address)
        self.send('final', text=text, revision=revision, **address)
        self.send('line', status='line_ended', end_reason='remote_hangup', **self.route)
        self.send('voice_drained', call_id=who.call_id, session_id=who.session_id)
        packet = completion.take(db, self.actor, self.fixture.scope)
        self.assertEqual((packet['asr'], packet['technical_status'], packet['card_version']), ('received', 'answered', 1))
        self.assertEqual(packet['final']['text'], text)
        first = post_call.finalize(db, self.actor, packet, dual=self.dual)
        self.assertEqual(first, post_call.finalize(db, self.actor, packet, dual=self.dual))
        self.assertEqual(db.execute('SELECT count(*) FROM post_call_results').fetchone()[0], 1)
        self.assertIsNone(first['plan_ref'])
        card = json.loads(db.execute('SELECT card FROM attempt_cards WHERE contact_id=?',
                                     (self.fixture.contact,)).fetchone()[0])
        self.assertEqual(card['card_version'], 2)
        if not self.dual:
            return card, None
        self.assertEqual(db.execute('SELECT count(*) FROM dual_outcomes').fetchone()[0], 1)
        self.assertEqual(db.execute('SELECT coalesce(sum(sent),0) FROM dual_audit').fetchone()[0], 0)
        report = json.loads(db.execute('SELECT report FROM dual_outcomes').fetchone()[0])
        return card, report

    def test_legacy_template_has_no_second_circuit(self):
        self.admit(individual=False)
        card, _ = self.finish([('greeting', 0, 0, 'Алло', True)])
        self.assertEqual(card['offers'][0]['price'], 14800)
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='dual_snapshots'").fetchone())

    def test_repeat_to_final_card(self):
        card, report = self.finish(self.turns(DIALOGUE))
        self.assertEqual((card['stage'], card['action']), ('Б5', 'manager_review'))
        a, b = card['offers']
        self.assertEqual((a['price'], a['volume'], a['vat']), (15200, 500, 'без НДС'))
        self.assertEqual((b['product'], b.get('price'), b.get('volume')), ('ячмень', None, None))
        self.assertEqual(report['stopped'], 'busy')
        self.assertEqual(card['facts']['offers/P1/price']['verification']['quote'], 'Да, верно')

    def check_hold(self, sources, reason, tail=None):
        card, report = self.finish(sources, tail=tail)
        self.assertEqual(card['offers'][0]['price'], 14800)
        self.assertIsNone(card['offers'][0].get('vat'))
        self.assertEqual(card['action'], 'manager_review')
        self.assertTrue(report['mandatory'])
        self.assertTrue(any(note['reason'] == reason for note in report['review']))
        self.assertFalse(any(c['decision'] == 'verified' for c in report['changes']))

    def test_correction_in_last_audio_after_freeze(self):
        sources = self.turns((DIALOGUE[0], 'Цена 17200 рублей за тонну, без НДС', 'Да, верно'))
        self.check_hold(sources, 'asr_tail_mismatch', ('after-stop', 0, 3, 'Нет, с НДС.', True))

    def test_last_revision_changed_after_freeze(self):
        sources = self.turns(DIALOGUE)
        self.check_hold(sources, 'asr_tail_mismatch', ('4', 1, 4, 'Сейчас некогда', True))

    def test_unprocessed_turn_is_not_hidden_by_matching_last_turn(self):
        sources = self.turns(DIALOGUE)
        sources.insert(3, ('extra', 0, 2, 'Партии перепутаны', True))
        self.check_hold(sources, 'asr_sequence_gap')

    def test_turn_different_text_same_revision(self):
        sources = self.turns(DIALOGUE)
        sources[1] = ('1', 0, 1, 'НДС включён', True)
        self.check_hold(sources, 'asr_source_mismatch')

    def test_intermediate_revision_not_intact(self):
        sources = self.turns(DIALOGUE)
        sources[1] = ('1', 1, 1, DIALOGUE[1], True)
        self.check_hold(sources, 'asr_source_mismatch')

    def test_corrupted_recognition_at_confirmation(self):
        sources = self.turns(DIALOGUE)
        sources[3] = (*sources[3][:-1], False)
        self.check_hold(sources, 'asr_source_mismatch')
