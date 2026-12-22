"""29.04–06. Классификатор Б с областью текущей QuestionSession и таблицей."""
from copy import deepcopy
from dataclasses import replace
import unittest

from test_facts27 import SCOPE


class DraftProposalTests(unittest.TestCase):
    def setUp(self):
        try:
            from agrobot.draft_proposal import Address, Proposal, Request, Snapshot, classify_proposal
        except ModuleNotFoundError as e:
            if e.name != 'agrobot.draft_proposal':
                raise
            self.fail('Нет agrobot.draft_proposal.classify_proposal')
        self.classify = classify_proposal
        self.a = Address(**SCOPE, owner_id='O', request_id='r', turn_id='U4', revision=2,
                         table_key='offers', item_id='P2', field='price', draft_version=1)
        self.r = Request(self.a, 'Цена 14500 рублей.', int)
        self.p = Proposal(self.a, 14500, 5, 10, '14500')
        self.s = Snapshot(self.a, None, False, False, frozenset())

    def check(self, code, r=None, p=None, s=None):
        args = r or self.r, p or self.p, s or self.s
        before = deepcopy(args)
        for _ in range(2):
            self.assertEqual(self.classify(*args), code)
            self.assertEqual(args, before)

    def test_owner_and_version(self):
        self.check('eligible')
        for k, v in dict(owner_id='other', campaign_id='C2', contact_id='other', attempt_id='A2',
                         session_id='S2', line_id='L2', table_key='delivery_rates', item_id='P1',
                         field='volume', request_id='new', turn_id='U5', revision=3, draft_version=2).items():
            with self.subTest(key=k):
                other = replace(self.a, **{k: v})
                self.check('foreign', p=replace(self.p, address=other))
                stale = k in ('request_id', 'turn_id', 'revision', 'draft_version')
                self.check('stale' if stale else 'foreign', s=replace(self.s, address=other))

    def test_original_and_type(self):
        for change in (dict(value=True), dict(value='14500'), dict(value=14500.0), dict(value=None),
                       dict(value=12000), dict(quote='12000'), dict(quote=''), dict(source_start=-13),
                       dict(source_end=19), dict(source_end=5), dict(source_start=5.0),
                       dict(source_end=None), dict(source_start=0, source_end=5, quote='Цена ')):
            with self.subTest(change=change):
                self.check('invalid', p=replace(self.p, **change))
        self.check('eligible', r=replace(self.r, fragment='0'),
                   p=replace(self.p, quote='0', value=0, source_start=0, source_end=1))

    def test_orders_repeat_and_conflict(self):
        newer = replace(self.a, request_id='next', draft_version=2)
        active = replace(self.s, address=newer)
        latest = replace(self.p, address=newer)
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                events = [('stale', self.r, self.p), ('eligible', replace(self.r, address=newer), latest)]
                s = active
                for code, r, p in reversed(events) if reverse else events:
                    self.check(code, r, p, s)
                    if code == 'eligible':
                        s = replace(s, seen=frozenset({deepcopy(p)}))
                self.check('duplicate', replace(self.r, address=newer), latest, s)
        for confirmed, value, code in ((True, 14000, 'conflict'), (False, 14000, 'eligible'),
                                        (True, 14500, 'eligible')):
            with self.subTest(confirmed=confirmed, value=value):
                self.check(code, s=replace(self.s, confirmed=confirmed, current_value=value))
        ended = replace(active, ended=True)
        self.check('ended', s=ended)
        self.check('foreign', p=latest, s=ended)
        self.check('duplicate', s=replace(ended, seen=frozenset({self.p})))
        self.check('eligible')
