"""Полная доставка R-040–044/054; отдельные предложения M-10/11."""

import unittest
from copy import deepcopy
from zoneinfo import ZoneInfo


A, B = '+120****0101', '+120****0102'


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        from agrobot import delivery
        self.api = delivery
        self.profile = dict(dids=[A, B], default_did=B, limit=2, timezone='UTC')
        self.available = [B, A]
        self.data = dict(line_id='line-test', did=A, timezone='Europe/Moscow',
                         days=[1, 5], window_start='09:00', window_end='19:00',
                         evening_start='18:00', attempt_limit=2, busy_minutes=5,
                         no_answer_minutes=9, weight=1, limit=2)

    def check_delivery(self, data, error=None):
        args = data, self.profile, self.available
        before = deepcopy(args)
        if error:
            with self.assertRaisesRegex(ValueError, error):
                self.api.validate_delivery(*args)
            result = None
        else:
            result = self.api.validate_delivery(*args)
        self.assertEqual(args, before)
        return result

    def test_explicit_did_and_profile_ceiling_independent_snapshot(self):
        result = self.check_delivery(self.data)
        self.assertEqual({key: result[key] for key in self.data}, self.data)
        self.data['days'].clear()
        self.assertEqual(result['days'], [1, 5])

    def test_m10_explicit_inheritance_only(self):
        data = self.data.copy()
        del data['did']
        self.check_delivery(data, 'did')
        data['inherit_did'] = True
        self.assertEqual(self.check_delivery(data)['did'], B)
        self.available.remove(B)
        self.check_delivery(data, 'did')
        self.available.append(B)
        self.profile['dids'].remove(B)
        self.check_delivery(data, 'did')

    def test_either_revocation_blocks_even_with_alternative(self):
        for manager, line in (([B], [A, B]), ([A, B], [B]), ([], [A]), ([A], [])):
            with self.subTest(manager=manager, line=line):
                self.profile['dids'], self.available = manager, line
                self.check_delivery(self.data, 'did')

    def test_line_zone_days_and_local_clock_errors(self):
        cases = {'line_id': [None, '', '  '], 'did': ['', '+120****0999'],
                 'timezone': ['Mars/Test', '+03:00'], 'days': [[], [0], [8], [True], ['1']],
                 'window_start': ['9:00', '09:60', '19:00', '20:00'],
                 'window_end': ['24:00', '19:00:00'],
                 'evening_start': ['08:59', '19:00', '18:60']}
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.check_delivery(dict(self.data, **{key: value}),
                                        'window' if key.startswith('window') else key)

    def test_positive_integers_and_profile_limit(self):
        for key in ('attempt_limit', 'busy_minutes', 'no_answer_minutes', 'weight', 'limit'):
            for value in (0, -1, 1.5, True, '1'):
                with self.subTest(key=key, value=value):
                    self.check_delivery(dict(self.data, **{key: value}), key)
        self.check_delivery(dict(self.data, limit=3), 'limit')
        self.assertEqual(self.check_delivery(dict(self.data, days=[7], limit=1))['days'], [7])

    def test_m11_zone_precedence_and_no_silent_fallback(self):
        resolve = self.api.resolve_timezone
        for contact in ('Asia/Tokyo', None):
            result = resolve(contact, 'Europe/Moscow')
            self.assertIsInstance(result, ZoneInfo)
            self.assertEqual(result.key, contact or 'Europe/Moscow')
        for pair in ((None, None), (None, 'Mars/Test'), ('Mars/Test', 'UTC')):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, 'timezone'):
                resolve(*pair)
