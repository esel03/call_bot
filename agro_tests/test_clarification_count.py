"""27.4–5: нормализованные исходы одной попытки (адаптация проб Б)."""
from copy import deepcopy
import unittest


class ClarificationCountTests(unittest.TestCase):
    def setUp(self):
        try:
            from agrobot.clarification_count import ClarificationEvent, count_clarifications
        except ModuleNotFoundError as error:
            if error.name != 'agrobot.clarification_count':
                raise
            self.fail('Нет agrobot/clarification_count.py: нужен подсчёт уточнений')
        self.Event = ClarificationEvent
        self.calculate = count_clarifications

    def event(self, qid, outcome='failed', kind='retry', position='offers/P2', field='vat'):
        return self.Event(question_id=qid, position=position, field=field,
                          kind=kind, outcome=outcome)

    def check_count(self, events, count, position='offers/P2', field='vat'):
        result = self.calculate(events, position=position, field=field)
        self.assertIs(type(result.count), int)
        self.assertEqual(result.count, count)
        self.assertIs(result.threshold_reached, count >= 2)

    def test_initial_and_incomplete(self):
        self.check_count([], 0)
        for kind in ('initial', 'retry'):
            for outcome in ('interrupted', 'pending', 'answered', 'failed'):
                for n in (0, 1, 2):
                    with self.subTest(kind=kind, outcome=outcome, previous=n):
                        events = [self.event(f'Q{i}') for i in range(n)]
                        events.append(self.event('next', outcome, kind))
                        self.check_count(events, n + int(kind == 'retry' and outcome == 'failed'))

    def test_unique_threshold(self):
        for ids, count in [(('Q1', 'Q1'), 1), (('Q1', 'Q1', 'Q2'), 2),
                           (('Q2', 'Q1', 'Q2'), 2), (('Q3', 'Q1', 'Q2') * 2, 3)]:
            with self.subTest(ids=ids):
                events = [self.event(q) for q in ids]
                before = deepcopy(events)
                self.check_count(events, count)
                self.check_count([], 0)
                self.check_count(iter(events), count)
                self.assertEqual(events, before)

    def test_pending_and_failed_same_question(self):
        for outcomes in (('pending', 'failed'), ('failed', 'pending')):
            with self.subTest(outcomes=outcomes):
                self.check_count([self.event('Q1', o) for o in outcomes], 1)

    def test_exact_address(self):
        neighbors = (('offers/P1', 'vat'), ('offers/P2', 'price'),
                     ('requests/P2', 'vat'), ('offers/P20', 'vat'),
                     ('offers/P2', 'vat_rate'), ('offers/P2', 'VAT'))
        for position, field in neighbors:
            with self.subTest(position=position, field=field):
                events = [self.event(f'Q{i}', position=p, field=f)
                          for i, (p, f) in enumerate(neighbors)]
                self.check_count(events, 0)
                self.check_count(events, 1, position, field)
                events.extend([self.event('A'), self.event('B')])
                self.check_count(events, 2)
                self.check_count(events, 1, position, field)
