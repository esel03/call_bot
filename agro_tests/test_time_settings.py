"""TIME: N-08/09, NТ4/E21, временная часть AC-F-05/06 и AC-MP-13."""

import unittest
import warnings
from copy import deepcopy
from datetime import UTC, datetime, timedelta


DEFAULTS = dict(pause_minutes=3, recheck_minutes=15, cross_campaign_minutes=60,
                lateness_minutes=5, protection_minutes=2, stale_seconds=60,
                asr_final_seconds=3)


def at(hour, minute=0, second=0, day=18):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


class TimeTests(unittest.TestCase):
    def setUp(self):
        from agrobot import delivery
        self.api = delivery
        self.settings = {'version': 4, 'values': DEFAULTS.copy()}
        self.delivery = dict(line_id='line-test', did='+120****0101', timezone='UTC',
                             days=[1, 2, 3, 4, 5], window_start='09:00', window_end='19:00',
                             evening_start='18:00', attempt_limit=2, busy_minutes=5,
                             no_answer_minutes=9, weight=1, limit=2)

    def test_defaults_partial_and_both_zero_pauses(self):
        blank = {}
        values = self.api.validate_time(blank)
        self.assertEqual(blank, {})
        self.assertEqual(values, DEFAULTS)
        values.clear()
        changes = dict(pause_minutes=0, cross_campaign_minutes=0)
        self.assertEqual(self.api.validate_time(changes), dict(DEFAULTS, **changes))

    def test_invalid_field_does_not_partially_update_snapshot(self):
        for field in [*DEFAULTS, 'unknown']:
            invalid = [-1, 1.5, True, '3', None]
            if field not in ('pause_minutes', 'cross_campaign_minutes'):
                invalid.append(0)
            if field == 'unknown':
                invalid.append(1)
            for value in invalid:
                with self.subTest(field=field, value=value):
                    changes = {'recheck_minutes': 8, field: value}
                    before = deepcopy((self.settings, changes))
                    with self.assertRaisesRegex(ValueError, field):
                        self.api.validate_time(changes)
                    with self.assertRaisesRegex(ValueError, field):
                        self.api.update_time(self.settings, changes, 4)
                    self.assertEqual((self.settings, changes), before)

    def test_heartbeat_warning_not_rejection(self):
        for seconds in (1, 10, 11):
            with self.subTest(seconds=seconds), warnings.catch_warnings(record=True) as seen:
                warnings.simplefilter('always')
                result = self.api.validate_time({'stale_seconds': seconds})
                self.assertEqual(result, dict(DEFAULTS, stale_seconds=seconds))
                self.assertEqual(bool(seen), seconds <= 10)

    def test_all_seven_mutable_stale_writer_rejected(self):
        changes = dict(pause_minutes=1, recheck_minutes=2, cross_campaign_minutes=3,
                       lateness_minutes=4, protection_minutes=5, stale_seconds=11,
                       asr_final_seconds=7)
        before = deepcopy(changes)
        updated = self.api.update_time(self.settings, changes, 4)
        self.assertEqual(changes, before)
        changes.clear()
        with self.assertRaisesRegex(ValueError, 'version'):
            self.api.update_time(updated, {'pause_minutes': 9}, 4)
        self.assertEqual(updated, {'version': 5, 'values': before})
        self.assertEqual(self.settings, {'version': 4, 'values': DEFAULTS})

    def timing(self, now, facts, dial, check=None):
        args = self.delivery, self.settings, facts, now
        before = deepcopy(args)
        result = self.api.calculate_timing(*args)
        self.assertEqual(args, before)
        self.assertEqual(result['version'], self.settings['version'])
        for key, expected in [('next_check_at', check), ('dial_not_before', dial)]:
            self.assertEqual(result[key], expected, key)
            if expected is not None:
                self.assertEqual(result[key].utcoffset(), timedelta(0))
        self.assertIn('reason', result)
        if dial is None:
            self.assertIsInstance(result['reason'], str)
            self.assertTrue(result['reason'].strip())

    def test_e21_recompute_from_original_events_not_previous_deadlines(self):
        facts = dict(conflict_at=at(12), ended_at=at(12, 5), cross_campaign_ended_at=at(12, 5))
        self.timing(at(12, 6), facts, at(13, 5), at(12, 15))
        changes = dict(pause_minutes=5, recheck_minutes=7, cross_campaign_minutes=30)
        self.settings = self.api.update_time(self.settings, changes, 4)
        self.assertEqual(self.settings, {'version': 5, 'values': dict(DEFAULTS, **changes)})
        self.timing(at(12, 6), facts, at(12, 35), at(12, 7))
        self.timing(at(12, 6), dict(facts, forbidden=True), None)

    def test_repeated_conflict_check_is_itself_a_lower_bound(self):
        self.timing(at(12, 16), dict(conflict_at=at(12, 16)), at(12, 31), at(12, 31))

    def test_retry_uses_end_not_now_and_stops_at_two(self):
        for outcome, due in [('busy', at(12, 5)), ('no_answer', at(12, 9))]:
            with self.subTest(outcome=outcome):
                facts = dict(attempts=1, outcome=outcome, ended_at=at(12))
                self.timing(at(12, 1), facts, due)
                self.timing(at(12, 1), dict(facts, attempts=2), None)
                self.timing(at(12, 1), dict(facts, ended_at=None), None)
                self.timing(at(12, 1), dict(facts, cross_campaign_ended_at=at(11, 40)), at(12, 40))

    def test_general_pause_and_latest_constraint_win_without_addition(self):
        facts = dict(ended_at=at(12))
        self.timing(at(12, 1), facts, at(12, 3))
        for key in ('run_start', 'due_at', 'released_at'):
            with self.subTest(key=key):
                self.timing(at(12, 1), dict(facts, **{key: at(12, 20)}), at(12, 20))

    def test_contact_window_friday_to_monday_check_not_postponed(self):
        facts = dict(contact_timezone='Europe/Moscow', conflict_at=at(15, 45))
        self.timing(at(15, 46), facts, at(6, day=21), at(16))
        self.timing(at(15, 46), dict(facts, run_end=at(6, day=21)), None, at(16))
        self.timing(at(6), dict(contact_timezone='Europe/Moscow'), at(6))
        self.timing(at(16), dict(contact_timezone='Europe/Moscow'), at(6, day=21))
        self.delivery['timezone'] = None
        self.timing(at(12), {}, None)

    def test_mp13_promise_before_inside_and_at_exclusive_end(self):
        self.settings['values']['lateness_minutes'] = 2
        self.delivery['window_end'] = '18:41'
        facts = dict(contact_timezone='Europe/Moscow', promised_at=at(15, 40))
        self.timing(at(15, 39, 59), facts, at(15, 40))
        self.timing(at(15, 40), facts, at(15, 40))
        self.timing(at(15, 40, 59), facts, at(15, 40, 59))
        self.timing(at(15, 41), facts, None)
        shorter = dict(facts, run_end=at(15, 40, 30))
        self.timing(at(15, 40, 29), shorter, at(15, 40, 29))
        self.timing(at(15, 40, 30), shorter, None)
        self.delivery['window_end'] = '19:00'
        self.timing(at(15, 41, 59), facts, at(15, 41, 59))
        self.timing(at(15, 42), facts, None)
