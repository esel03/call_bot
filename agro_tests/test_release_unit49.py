"""Развёртывание карты проверок без зачёта покрытия по одному документу."""

import unittest
from agrobot.release_matrix import expand, group, rows, scenarios, SPECIAL


class RegistryContract(unittest.TestCase):
    def test_expansion_preserves_cyrillic_t(self):
        self.assertEqual(expand('A07'), 'AC-F-07')
        self.assertEqual(expand('P19'), 'AC-MP-19')
        self.assertEqual(expand('VТ2'), 'VТ2')
        self.assertNotEqual(expand('VT2'), expand('VТ2'))

    def test_duplicate_register_entry_is_an_error(self):
        with self.assertRaises(ValueError):
            rows('|R-001|one|\n|R-001|two|', r'R-\d+')

    def test_document_coordinates_preserve_header_and_empty_lines(self):
        result = rows('Требования\n\n|R-002|два|\n|R-010|десять|', r'R-\d+')
        self.assertEqual(result['R-002'], (3, ['R-002', 'два']))
        self.assertEqual(result['R-010'][0], 4)

    def test_scope_keeps_dual_bonus_and_boundaries_separate(self):
        self.assertEqual(group('R-010'), 'dual')
        self.assertEqual(group('R-136'), 'bonus')
        self.assertEqual(group('R-138'), 'bonus')
        self.assertEqual(group('M-02'), 'boundaries')
        self.assertEqual(group('R-148'), 'boundaries')
        self.assertEqual(group('R-149'), 'MVP')
        self.assertEqual(group('V-28'), 'extensions')

    def test_parallel_and_rest_recovery_require_separate_evidence(self):
        self.assertEqual(SPECIAL['R-137'], {'restart-plan', 'restart-dial'})
        self.assertEqual(SPECIAL['R-138'], {'restart-effect'})
        grouped = {k for k in scenarios() if '.AC-F-21.' in k}
        self.assertEqual(grouped, {'UI.AC-F-21.restart-plan', 'UI.AC-F-21.restart-dial',
                                   'T.AC-F-21.restart-dial', 'L.AC-F-21.restart-dial',
                                   'R.AC-F-21.restart-effect'})

    def test_branch_and_replacement_scenarios_are_addressable(self):
        cases = scenarios()
        for key in ('UI.AC-F-15.E17-before', 'UI.AC-F-14.E18', 'UI.AC-F-16.E19',
                    'UI.AC-F-06.E20', 'UI.NТ4.E21-default', 'UI.AC-MP-11.E22-after',
                    'UI.AC-MP-09.E23', 'UI.AC-F-18.rental', 'R.AC-F-12.replace'):
            self.assertIn(key, cases)
        self.assertTrue({f'UI.AC-F-16.Б{i}' for i in range(1, 6)} <= cases.keys())

    def test_route_program_has_61_probes_without_aliasing(self):
        cases = scenarios()
        for key, case in cases.items():
            self.assertEqual(key, '.'.join((case['route'], case['probe'], case['variant'])))
        self.assertEqual(len({case['probe'] for case in cases.values()}), 61)
