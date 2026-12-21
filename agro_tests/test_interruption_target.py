"""25c: адресат по снимку. Адаптация QA Б к строковым ходам основной базы."""
import unittest
from dataclasses import FrozenInstanceError, astuple

A = ('s1', '7', 'r1', 3)
B = ('s2', '7', 'r1', 3)
NEXT = ('s1', '7', 'r1', 4)


class InterruptionTargetTests(unittest.TestCase):
    def setUp(self):
        try:
            from agrobot import interruption_target as api
        except ImportError as error:
            self.fail(str(error))
        self.api = api
        self.key = api.PlaybackKey

    def check_event(self, active, event, reason, first=False):
        before = None if active is None else astuple(active)
        incoming = astuple(event)
        if first:
            accepted = self.api.accepts_event(active, event)
        result = self.api.resolve_interruption(active, event)
        if not first:
            accepted = self.api.accepts_event(active, event)
        self.assertIsInstance(result, self.api.TargetDecision)
        self.assertEqual(result.reason, reason)
        self.assertEqual(result.target, active if reason == 'match' else None)
        self.assertIs(accepted, reason == 'match')
        self.assertEqual(astuple(event), incoming)
        if active is not None:
            self.assertEqual(astuple(active), before)

    def test_match_and_zero_boundary(self):
        for values in (A, ('01', '0', '02', 0), ('a', 'ход-1', 'r', 7)):
            with self.subTest(values=values):
                active = self.key(*values)
                self.assertEqual(astuple(active), values)
                self.check_event(active, self.key(*values), 'match')
                self.check_event(active, active, 'match', True)
                for name in ('session_id', 'turn_id', 'response_id', 'playback_epoch'):
                    with self.assertRaises((FrozenInstanceError, AttributeError)):
                        setattr(active, name, getattr(active, name))

    def test_rejection_and_first_applicable_reason(self):
        cases = {
            'no_active': (A, B),
            'foreign_session': (B, ('s2', '6', 'r1', 3), ('s2', '8', 'r2', 4),
                                ('S1', '7', 'r1', 3), ('s1 ', '7', 'r1', 3)),
            'wrong_turn': (('s1', '07', 'r1', 3), ('s1', '8', 'r1', 3),
                           ('s1', '6', 'r2', 2), ('s1', '8', 'r2', 4)),
            'wrong_response': (('s1', '7', 'r2', 3), ('s1', '7', 'R1', 3),
                               ('s1', '7', 'r1 ', 3), ('s1', '7', 'r2', 2),
                               ('s1', '7', 'r2', 4)),
            'stale_epoch': (('s1', '7', 'r1', 2), ('s1', '7', 'r1', 0)),
            'future_epoch': (NEXT, ('s1', '7', 'r1', 9)),
        }
        for reason, events in cases.items():
            for values in events:
                for first in (False, True):
                    with self.subTest(reason=reason, event=values, accepts_first=first):
                        active = None if reason == 'no_active' else self.key(*A)
                        self.check_event(active, self.key(*values), reason, first)

    def test_switch_and_restore_snapshot(self):
        for left, right, reason in ((A, B, 'foreign_session'), (B, A, 'foreign_session'),
                                    (A, NEXT, 'stale_epoch')):
            for own_first in (True, False):
                with self.subTest(left=left, right=right, own_first=own_first):
                    own, other = self.key(*left), self.key(*right)
                    calls = ((own, 'match'), (other, reason))
                    for active, expected in calls if own_first else reversed(calls):
                        self.check_event(active, self.key(*left), expected)
                    self.check_event(other, self.key(*right), 'match')
                    self.check_event(other, self.key(*left), reason)
                    self.check_event(None, self.key(*right), 'no_active')
                    self.check_event(own, self.key(*left), 'match')

    def test_invalid_key(self):
        identifiers = ('', ' ', None, 7, True, b'id')
        numbers = (-1, False, True, 0.0, 1.5, '7', None)
        for index, invalid in enumerate((identifiers, identifiers, identifiers, numbers)):
            for value in invalid:
                with self.subTest(index=index, value=value):
                    fields = list(A)
                    fields[index] = value
                    with self.assertRaises(ValueError):
                        self.key(*fields)
