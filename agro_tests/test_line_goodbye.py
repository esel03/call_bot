"""One-way busy close. A later prohibition must still immediately reach storage."""
from unittest import TestCase
from uuid import uuid4

from agrobot.dual_free import GOODBYE
import test_dual_line_flow as fixtures


class BusyClose(TestCase):
    def setUp(self):
        run = self.run_case = fixtures.LineFlowTests()
        self.addCleanup(run.doCleanups)
        run.setUp()
        run.admit()
        self.line = run.line
        self.d = self.line.dialogue
        self.busy = dict(self.line.address, kind='final',turn_id='driver',revision=2,playback_epoch=3,
                         text='Я сейчас за рулём, говорить неудобно.')
        self.stop = dict(self.busy,turn_id='stop',revision=3,playback_epoch=4,
                         text='Пожалуйста, нам больше не звоните!')
        self.closing = dict(self.line.address,kind='goodbye',turn_id='driver',question_id=None,
                            response_id=uuid4().hex,playback_epoch=3,references=[],text=GOODBYE)

    def test_once_no_callback_or_question(self):
        self.assertTrue(self.line.final(self.busy))
        self.assertTrue(self.line.closing('driver'))
        self.assertFalse(self.line.final(self.busy))
        self.assertFalse(self.line.frame(dict(self.closing,text='А когда перезвонить?')))
        self.assertFalse(self.line.frame(dict(self.closing,turn_id='foreign')))
        self.assertTrue(self.line.frame(self.closing))
        self.assertFalse(self.line.frame(self.closing))
        ident = self.closing['response_id']
        for k in ('playback_started','playback_done'):
            self.assertTrue(self.d.playback(k,ident,ident,generation=3))
        self.assertFalse(self.line.frame(dict(self.closing,response_id=uuid4().hex)))
        self.assertFalse(self.d.changes or self.d.jobs or self.line.row)
        self.assertEqual(self.d.stopped,'busy')
        self.assertTrue(all(not r['path'] and not r['fields'] for r in self.d.deliveries))

    def test_dnc_interrupts_closing_durably(self):
        self.assertTrue(self.line.final(self.busy))
        self.assertTrue(self.line.frame(self.closing))
        ident=self.closing['response_id']
        self.assertTrue(self.d.playback('playback_started',ident,ident,generation=3))
        self.assertTrue(self.line.final(self.stop))
        self.assertFalse(self.line.final(self.stop))
        self.assertFalse(self.d.playback('playback_done',ident,ident,generation=3))
        self.assertEqual(self.d.stopped,'do_not_call')
        self.assertEqual(self.d.deliveries[-1]['kind'],'playback_aborted')
        self.assertEqual([t['turn_id'] for t in self.d.turns],['driver','stop'])
        self.assertEqual(self.run_case.db.execute(
            "SELECT count(*) FROM refusal_events WHERE kind='ban_applied'").fetchone()[0],1)
        self.assertFalse(self.d.changes or self.d.jobs or self.line.row)

    def test_dnc_alone_never_speaks(self):
        self.assertTrue(self.line.final(self.stop))
        self.assertFalse(self.line.closing('stop'))
        self.assertFalse(self.line.frame(dict(self.closing,turn_id='stop')))
        self.assertFalse(self.d.deliveries or self.d.jobs or self.line.row)
        self.assertEqual(self.d.stopped,'do_not_call')

    def test_late_statement_after_busy_cannot_reopen_survey(self):
        self.assertTrue(self.line.final(self.busy))
        self.assertTrue(self.line.final(dict(self.stop,text='Пятнадцать тысяч рублей за тонну.')))
        self.assertFalse(self.line.closing('driver') or self.line.closing('stop'))
        self.assertEqual(self.d.stopped,'busy')
        self.assertFalse(self.d.changes or self.d.jobs or self.line.row)


class CompletedSurvey(TestCase):
    def setUp(self):
        self.run_case = fixtures.LineFlowTests()
        self.addCleanup(self.run_case.doCleanups)
        self.run_case.setUp()

    def ask(self,final):
        self.run_case.turns(('15 000 рублей за тонну без НДС',final))
        self.line = self.run_case.line
        self.d = self.line.dialogue
        self.closing = dict(self.line.address,kind='goodbye',turn_id='1',question_id=None,
                            response_id=uuid4().hex,playback_epoch=1,references=[],text=GOODBYE)

    def test_complete_requires_this_turn_and_full_delivery(self):
        self.ask('Да, верно')
        self.assertTrue(self.d.completed_survey('1'))
        self.assertFalse(self.d.completed_survey('0'))
        self.assertFalse(self.line.frame(dict(self.closing,turn_id='0')))
        self.assertFalse(self.line.frame(dict(self.closing,text='Можно вам перезвонить?')))
        self.assertFalse(self.line.update(dict(can_speak=False))['can_speak'])
        self.assertTrue(self.line.update(dict(can_speak=True))['can_speak'])
        self.assertTrue(self.line.frame(self.closing))
        self.assertTrue(self.line.closing('1'))
        token = self.closing['response_id']
        for k in ('playback_started','playback_done'):
            self.assertTrue(self.d.playback(k,token,token,generation=1))
        self.assertFalse(self.line.frame(dict(self.closing,response_id=uuid4().hex)))
        self.assertEqual(len([s for s in self.d.changes if s['status']=='confirmed']),2)
        self.assertFalse(self.d.stopped)

    def test_do_not_call_during_farewell(self):
        self.ask('Да, верно')
        self.assertTrue(self.line.frame(self.closing))
        token = self.closing['response_id']
        self.assertTrue(self.d.playback('playback_started',token,token,generation=1))
        stop=dict(self.line.address, kind='final',turn_id='2',revision=0,playback_epoch=2,
                  text='Больше нам не звоните.')
        self.assertTrue(self.line.final(stop))
        self.assertEqual(self.d.stopped,'do_not_call')
        self.assertEqual(self.d.deliveries[-1]['kind'],'playback_aborted')
        self.assertFalse(self.line.closing('2') or self.line.closing('1'))
        self.assertEqual(self.run_case.db.execute(
            "SELECT count(*) FROM refusal_events WHERE kind='ban_applied'").fetchone()[0],1)

    def test_negation_or_unresolved_value_keeps_survey_open(self):
        self.ask('Нет')
        self.assertFalse(self.d.completed_survey('1'))
        self.assertFalse(self.line.closing('1'))
        self.assertFalse(self.line.frame(self.closing))

    def test_short_yes_after_cut_does_not_close(self):
        self.run_case.admit()
        line=self.run_case.line
        first=dict(line.address,kind='final',turn_id='0',revision=2,playback_epoch=1,
                   text='15 000 рублей за тонну без НДС')
        line.final(first)
        q=line.row
        self.assertTrue(line.frame(dict(q,response_id='r',playback_epoch=1)))
        self.assertTrue(line.dialogue.playback('playback_started',q['question_id'],'r',generation=1))
        line.dialogue.interrupt()
        line.final(dict(first,turn_id='1',text='Да, верно',playback_epoch=2))
        self.assertFalse(line.closing('1'))
        self.assertFalse(any(c.get('confirmation') for c in line.dialogue.changes))
