"""26б–ж. Переходы по PRD 271–277; соглашения эффектов кандидата Б."""
from copy import deepcopy
import unittest


def api(case):
    try:
        import agrobot.question_state as q
    except ModuleNotFoundError as e:
        if e.name != 'agrobot.question_state':
            raise
        case.fail('Нет agrobot/question_state.py')
    return q


class QuestionStateTests(unittest.TestCase):
    def setUp(self):
        self.q = api(self)
        self.effect = self.q.Effect

    def question(self, key):
        clarify = key in ('unit', 'weight', 'recap')
        return self.q.Question(key, 'grain', 'B' if key == 'other' else 'A',
                               key if clarify else 'price', 'local', 't1',
                               'clarification' if clarify else 'base')

    def send(self, state, kind, key=None, pair=(None, None), *, effects=(),
             allowed=True, human=False, robot=False, resolved=(), facts=(), expired=False):
        question = self.question(key) if kind == 'enqueue' else None
        event = self.q.Event(kind, question, None if question else key, *pair)
        ctx = self.q.Context(allowed, human, robot, set(resolved), facts, expired)
        before = deepcopy((state, event, ctx))
        result = self.q.step(state, event, ctx)
        self.assertEqual((state, event, ctx), before)
        self.assertIsInstance(result, tuple)
        new, actual = result
        self.assertIsInstance(new, self.q.State)
        if effects is None:
            effects = (self.effect('recap', new.active.question_id, facts),)
        self.assertEqual(actual, effects, kind)
        return new

    def ignored(self, state, *args, **kwargs):
        self.assertEqual(self.send(state, *args, **kwargs), state)

    def queued(self, *keys):
        state = self.q.State()
        for key in keys:
            state = self.send(state, 'enqueue', key)
            self.assertEqual(state.statuses[key], 'planned')
        return state

    def select(self, state, key='base', **ctx):
        state = self.send(state, 'select', effects=(self.effect('selected', key),), **ctx)
        self.assertEqual((state.active.question_id, state.statuses[key]), (key, 'selected'))
        return state

    def commit(self, state, key='base', pair=('r', 1), facts=()):
        state = self.send(state, 'commit', key, pair, facts=facts,
                          effects=(self.effect('play', key, facts),))
        a = state.active
        self.assertEqual((a.question_id, a.response_id, a.generation, state.statuses[key]),
                         (key, *pair, 'committed'))
        return state

    def playing(self, key='base'):
        state = self.commit(self.select(self.queued(key), key), key)
        return self.send(state, 'playback_started', key, ('r', 1))

    def waiting(self, state, key='base'):
        state = self.send(state, 'playback_done', key, ('r', 1),
                          effects=(self.effect('wait_answer', key),))
        self.assertEqual(state.statuses[key], 'waiting')
        return state

    def closed(self, state, incomplete=False):
        self.assertTrue(state.finished)
        self.assertEqual(state.incomplete, incomplete)
        self.assertIsNone(state.active)
        self.assertFalse(state.queue)
        self.ignored(state, 'finish', facts=('ещё',))
        self.ignored(state, 'select')

    def test_v14_lifecycle(self):
        pair = ('r', 1)
        s = self.queued('base', 'other')
        self.assertEqual(tuple(s.queue), ('base', 'other'))
        self.ignored(s, 'enqueue', 'base')
        s = self.select(s)
        self.ignored(s, 'select')
        s = self.commit(s)
        for event in ('commit', 'processed', 'playback_done'):
            self.ignored(s, event, 'base', pair)
        s = self.send(s, 'playback_started', 'base', pair)
        self.assertEqual(s.statuses['base'], 'playing')
        self.ignored(s, 'playback_started', 'base', pair)
        self.ignored(s, 'select')
        s = self.waiting(s)
        for event in ('playback_done', 'playback_aborted', 'delivery_unknown'):
            self.ignored(s, event, 'base', pair)
        self.ignored(s, 'select')
        s = self.send(s, 'processed', 'base', pair)
        self.assertIsNone(s.active)
        self.assertEqual(s.statuses['base'], 'processed')
        self.assertEqual([a.status for a in s.history], ['processed'])
        self.ignored(s, 'processed', 'base', pair)
        self.select(s, 'other')

    def test_v15_identity(self):
        for key, pair in [('other', ('r', 1)), ('base', ('x', 1)), ('base', ('r', 2))]:
            with self.subTest(key=key, pair=pair):
                s = self.commit(self.select(self.queued('base')))
                self.ignored(s, 'playback_started', key, pair)
                s = self.send(s, 'playback_started', 'base', ('r', 1))
                for event in ('playback_done', 'playback_aborted', 'delivery_unknown'):
                    self.ignored(s, event, key, pair)
                self.ignored(self.waiting(s), 'processed', key, pair)

    def test_v16_reevaluate_fifo(self):
        old, fresh = ('r', 1), ('r', 2)
        for key, other in [('base', 'other'), ('unit', 'weight')]:
            for end, reason in [('playback_aborted', 'aborted'), ('delivery_unknown', 'delivery_unknown')]:
                with self.subTest(key=key, end=end):
                    s = self.send(self.playing(key), 'enqueue', other, robot=True)
                    s = self.send(s, end, key, old)
                    self.assertIsNone(s.active)
                    self.assertEqual(s.statuses[key], reason)
                    self.assertEqual([(a.question_id, a.response_id, a.generation, a.status)
                                      for a in s.history], [(key, *old, reason)])
                    self.assertNotIn(key, s.queue)
                    for event in (end, 'playback_done', 'ack', 'processed'):
                        self.ignored(s, event, key, old)
                    self.ignored(s, 'reevaluate', key, fresh)
                    resolved = self.send(s, 'reevaluate', key, old, resolved=(key,))
                    self.assertNotIn(key, resolved.queue)
                    self.select(resolved, other)
                    retry = self.send(s, 'reevaluate', key, old)
                    self.ignored(retry, 'reevaluate', key, old)
                    self.assertEqual(retry.history, s.history)
                    retry = self.select(retry, key)
                    self.ignored(retry, 'commit', key, old)
                    retry = self.commit(retry, key, fresh)
                    self.assertEqual(tuple(retry.queue), (other,))
                    retry = self.send(retry, 'playback_started', key, fresh)
                    for event in ('playback_done', 'delivery_unknown', 'playback_aborted', 'processed'):
                        self.ignored(retry, event, key, old)
                    retry = self.send(retry, end, key, fresh)
                    self.ignored(retry, 'reevaluate', key, old)
                    self.assertEqual([a.generation for a in retry.history], [1, 2])
                    self.select(self.send(retry, 'reevaluate', key, fresh), key)

    def test_v16_priority(self):
        for block in (dict(human=True), dict(robot=True), dict(allowed=False),
                      dict(allowed=False, human=True)):
            with self.subTest(block=block):
                s = self.queued('base')
                for key in ('unit', 'weight'):
                    s = self.send(s, 'enqueue', key, **block)
                s = self.send(s, 'select', **block)
                self.assertIsNone(s.active)
                self.select(s, 'unit')
                self.select(s, 'weight', resolved=('unit',))
                s = self.select(s, resolved=('unit', 'weight'))
                self.assertFalse(set(s.queue) & {'unit', 'weight'})

    def test_v16_commit_rechecks(self):
        for ctx, next_key in [(dict(human=True), 'base'), (dict(robot=True), 'base'),
                              (dict(allowed=False), 'base'), (dict(resolved=('base',)), 'other'),
                              ({}, 'unit'), (dict(allowed=False), 'unit')]:
            with self.subTest(ctx=ctx, next_key=next_key):
                s = self.select(self.queued('base', 'other'))
                if next_key == 'unit':
                    s = self.send(s, 'enqueue', 'unit')
                s = self.send(s, 'commit', 'base', ('r', 1), **ctx)
                self.assertIsNone(s.active)
                self.assertEqual(s.statuses['other'], 'planned')
                self.assertIn('other', s.queue)
                self.assertEqual(s.history[-1].status, 'cancelled')
                self.ignored(s, 'commit', 'base', ('r', 1))
                s = self.select(s, next_key)
                self.ignored(s, 'commit', 'base', ('r', 1))
                self.commit(s, next_key, ('r', 2))

    def test_v17_recap_once(self):
        facts = ('ячмень', '14 800')
        self.ignored(self.queued('base'), 'finish', facts=facts)
        for end in ('empty', 'playback_aborted', 'delivery_unknown', 'playback_done'):
            with self.subTest(end=end):
                s = self.q.State()
                if end != 'empty':
                    s = self.send(s, 'finish', facts=facts, effects=None)
                    self.assertFalse(s.recap_used)
                    self.ignored(s, 'finish', facts=facts)
                    key = s.active.question_id
                    s = self.commit(s, key, facts=facts)
                    s = self.send(s, 'playback_started', key, ('r', 1))
                    if end == 'playback_done':
                        s = self.send(self.waiting(s, key), 'processed', key, ('r', 1))
                    else:
                        s = self.send(s, end, key, ('r', 1))
                        for event in ('playback_done', 'ack'):
                            self.ignored(s, event, key, ('r', 1))
                    self.assertTrue(s.recap_used)
                s = self.send(s, 'finish', facts=() if end == 'empty' else ('новое',),
                              effects=(self.effect('finish'),))
                self.closed(s)
                s = self.send(s, 'enqueue', 'unit', effects=(self.effect('post_call', 'unit'),))
                self.assertEqual(tuple(s.post_call), ('unit',))
                self.ignored(s, 'enqueue', 'unit')
                self.closed(s)

    def test_v17_recap_id_collision(self):
        facts = ('ячмень',)
        for phase in ('external_first', 'selected', 'committed', 'closed'):
            with self.subTest(phase=phase):
                s = self.q.State()
                if phase == 'external_first':
                    s = self.send(self.waiting(self.playing('recap'), 'recap'),
                                  'processed', 'recap', ('r', 1))
                s = self.send(s, 'finish', facts=facts, effects=None)
                key = s.active.question_id
                if phase == 'selected':
                    s = self.send(s, 'enqueue', 'recap')
                    s = self.send(s, 'commit', key, ('x', 3), facts=facts)
                    self.assertFalse(s.recap_used)
                    self.assertIsNone(s.active)
                    self.select(s, 'recap')
                    continue
                s = self.commit(s, key, ('x', 3), facts)
                if phase == 'committed':
                    s = self.send(s, 'enqueue', 'recap')
                s = self.send(s, 'playback_started', key, ('x', 3))
                s = self.send(s, 'playback_aborted', key, ('x', 3))
                self.assertTrue(s.recap_used)
                if phase == 'external_first':
                    self.assertNotEqual(key, 'recap')
                    self.assertEqual([(a.question_id, a.status) for a in s.history],
                                     [('recap', 'processed'), (key, 'aborted')])
                elif phase == 'committed':
                    self.commit(self.select(s, 'recap'), 'recap')
                else:
                    s = self.send(s, 'finish', facts=facts, effects=(self.effect('finish'),))
                    s = self.send(s, 'enqueue', 'recap', effects=(self.effect('post_call', 'recap'),))
                    self.assertEqual(tuple(s.post_call), ('recap',))
                    self.ignored(s, 'enqueue', 'recap')

    def test_v17_budget(self):
        for phase in ('empty', 'commit', 'before_done', 'on_done', 'waiting'):
            with self.subTest(phase=phase):
                args = ('finish',)
                if phase == 'empty':
                    s = self.q.State()
                elif phase == 'commit':
                    s = self.select(self.queued('base'))
                    args = ('commit', 'base', ('r', 1))
                elif phase == 'waiting':
                    s = self.waiting(self.playing())
                else:
                    s = self.playing()
                    if phase == 'before_done':
                        s = self.send(s, 'finish', robot=True, expired=True)
                        self.assertFalse(s.finished)
                    args = ('playback_done', 'base', ('r', 1))
                s = self.send(s, *args, expired=phase != 'before_done', facts=('ячмень',),
                              effects=(self.effect('finish_incomplete'),))
                self.assertTrue(s.expired)
                self.closed(s, True)
                self.ignored(s, *args)

    def test_v17_answer_pause(self):
        for first in ('finish', 'enqueue', 'pause', 'resolved'):
            with self.subTest(first=first):
                s = self.waiting(self.playing())
                if first in ('finish', 'pause'):
                    s = self.send(s, 'finish', human=True, expired=first == 'finish')
                s = self.send(s, 'enqueue', 'unit', human=True, expired=first == 'enqueue')
                if first != 'resolved':
                    s = self.send(s, 'enqueue', 'weight', human=True)
                s = self.send(s, 'finish', expired=True, facts=('ячмень',))
                self.assertFalse(s.finished or s.post_call)
                self.assertEqual(s.active.question_id, 'base')
                self.ignored(s, 'finish', expired=True, facts=('ячмень',))
                for key, pair in [('other', ('r', 1)), ('base', ('x', 1)), ('base', ('r', 0))]:
                    self.ignored(s, 'processed', key, pair)
                late = () if first == 'resolved' else ('weight',)
                effects = tuple(self.effect('post_call', k) for k in late)
                s = self.send(s, 'processed', 'base', ('r', 1), resolved=('unit',),
                              effects=effects + (self.effect('finish_incomplete'),))
                self.assertEqual(tuple(s.post_call), late)
                self.assertEqual(s.statuses['base'], 'processed')
                self.closed(s, True)
                self.ignored(s, 'processed', 'base', ('r', 1))
        s = self.send(self.queued('unit'), 'finish', resolved=('unit',), expired=True,
                      effects=(self.effect('finish_incomplete'),))
        self.assertFalse(s.post_call)
        self.closed(s, True)
