"""Контракт границ поставки. Анализ реального архива выполняется отдельно."""

import unittest

from agrobot.release_contract import EXCLUSIONS, forbidden, asset_names, module_imports


class AccessoryBoundaries(unittest.TestCase):
    def test_platform_exclusions_are_independent(self):
        names = ('Billing', 'pricing_plans', 'ROI', 'role_based_access', 'MultiTenant',
                 '1С', 'Telegram', 'industrial_qa', 'BpmnEditor')
        for number, name in enumerate(names, 140):
            with self.subTest(name=name):
                self.assertEqual(forbidden([name]), {f'R-{number}': [name]})

    def test_deferred_features_do_not_hide_each_other(self):
        features = dict(duration='predict_duration', scale='AutoScaler', skills='plugin_skills',
                        managers='campaign_managers', rights='org_acl')
        expected = {'M-02/' + k: [v] for k, v in features.items()}
        self.assertEqual(forbidden(list(features.values()) * 2), expected)
        self.assertEqual(len(EXCLUSIONS), len(expected) + 9)

    def test_delivery_terms_do_not_imply_billing(self):
        self.assertEqual(forbidden(['delivery_rates', 'owner_id', 'campaign_manager', 'skill',
                                    'campaign_id', 'manager_id', 'return_price']), {})

    def test_import_alias_never_hides_the_package(self):
        for code in ('import agrobot.billing as fees', 'from agrobot import billing as fees',
                     'from . import billing as fees', 'from .billing import Receipt'):
            with self.subTest(code=code):
                names = module_imports(code)
                self.assertIn('agrobot.billing', names)
                self.assertIn('R-140', forbidden(names))

    def test_dynamic_dependencies_require_a_static_name(self):
        with self.assertRaises(ValueError):
            module_imports('module = importlib.import_module(target)')
        self.assertEqual(module_imports('from pathlib import Path\n# import telegram'), ['pathlib'])

    def test_only_the_application_assets_are_distributed(self):
        assets = ['style.css', 'app.js', 'index.html']
        self.assertEqual(asset_names(assets), ['app.js', 'index.html', 'style.css'])
        for bad in (assets[:-1], assets + ['.env'], assets + ['../index.html'], assets * 2):
            with self.assertRaises(ValueError):
                asset_names(bad)

    def test_module_names_separate_rate_tables_from_tariffs(self):
        names = module_imports('from .delivery_rates import lookup\nfrom . import tariffs')
        self.assertEqual(forbidden(names), {'R-141': ['agrobot.tariffs']})
