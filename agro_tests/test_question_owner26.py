"""26е–ж: обработанное прерывание не владеет следующей репликой."""
import unittest

from agrobot.question_state import Context, Effect, Event, State, step


class Owner26(unittest.TestCase):
    def test_interrupted_owner_reuse(self):
        facts = ('ячмень',)
        for end, status in (('playback_aborted', 'aborted'), ('delivery_unknown', 'delivery_unknown')):
            for expired in (False, True):
                with self.subTest(end=end, expired=expired):
                    state = State()

                    def send(kind, key=None, *, human=False, timeout=False):
                        nonlocal state
                        event = Event(kind) if key is None else Event(kind, None, key, 'r', 7)
                        context = Context(True, human, False, set(), facts, timeout)
                        state, effects = step(state, event, context)
                        return effects

                    recap, = send('finish')
                    key = recap.question_id
                    self.assertEqual(recap, Effect('recap', key, facts))
                    self.assertEqual(send('commit', key), (Effect('play', key, facts),))
                    self.assertEqual(send('playback_started', key), ())
                    self.assertEqual(send(end, key, human=True), ())
                    self.assertEqual(send('processed', key), ())
                    history = state.history
                    self.assertEqual([(a.question_id, a.response_id, a.generation, a.status)
                                      for a in history], [(key, 'r', 7, status)])
                    self.assertTrue(state.recap_used)
                    self.assertIsNone(state.active)

                    self.assertEqual(send('ack', human=True), ())
                    self.assertEqual(send('finish', timeout=expired), ())
                    self.assertFalse(state.finished)
                    self.assertEqual(send('processed', key), ())
                    self.assertEqual(send('finish'), ())
                    self.assertFalse(state.finished)

                    terminal = (Effect('finish_incomplete' if expired else 'finish'),)
                    self.assertEqual(send('processed'), terminal if expired else ())
                    self.assertEqual(send('finish'), () if expired else terminal)
                    self.assertTrue(state.finished)
                    self.assertEqual(state.incomplete, expired)
                    self.assertEqual(send('processed', key), ())
                    self.assertEqual(send('finish'), ())
                    self.assertEqual(state.history, history)
