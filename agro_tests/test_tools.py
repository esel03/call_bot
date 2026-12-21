"""Конструктор: AC-F-10/12 и отдельно предложение M-09 (AC-MP-01/15).

Локальный формат примеров: inputs — имена обязательных полей, params —
параметр → вход, result_paths — имя → путь через точку. Допуск возвращает
описание запроса, available_tools — список деклараций.
"""

import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch


def rest():
    return dict(id='quote', skill='price', kind='rest', mode='read', method='GET',
                url='https://c1.invalid/quote', secret_ref='C1_API', inputs=['sku'],
                params={'article': 'sku'}, result_paths={'price': 'data.price', 'status': 'state'},
                success_status='ready', consent_required=False, retry_policy='none',
                idempotency_header=None, conflict_policy='stop')


def hook():
    return dict(rest(), id='reserve', skill='stock', kind='webhook', mode='write',
                method='POST', url='https://c1.invalid/reserve', inputs=['sku', 'qty'],
                params={'article': 'sku', 'amount': 'qty'}, consent_required=True,
                result_paths={'external_id': 'data.id', 'status': 'state'},
                success_status='confirmed', retry_policy='same_key',
                idempotency_header='Idempotency-Key', conflict_policy='reconfirm')


class ToolDraftTests(unittest.TestCase):
    def setUp(self):
        from agrobot.drafts import DraftStore
        from test_drafts import PROFILE, blocks
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'tools.db')
        self.store = DraftStore(self.path)
        self.addCleanup(self.store.close)
        self.store.create_manager('A', 'M1', deepcopy(PROFILE))
        self.candidate = blocks()
        self.candidate['actions']['tools'] = [rest(), hook()]
        self.original = self.store.create_campaign('A', 'C1', 'M1', deepcopy(self.candidate))
        self.assertEqual(self.original['blocks']['actions']['tools'], [rest(), hook()])

    def reject_then_retry(self, tools, field):
        self.candidate['actions']['tools'] = tools
        with self.assertRaisesRegex(ValueError, field):
            self.store.create_campaign('A', 'C2', 'M1', self.candidate)
        with closing(type(self.store)(self.path)) as db:
            with self.assertRaises(KeyError):
                db.get_campaign('A', 'C2')
            self.assertEqual(db.get_campaign('A', 'C1'), self.original)
            changed = dict(rest(), url='http://c2.invalid:8080/prices', secret_ref='C2_API')
            self.candidate['actions']['tools'] = [deepcopy(changed)]
            db.create_campaign('A', 'C2', 'M1', self.candidate)
            self.assertEqual(db.get_campaign('A', 'C2')['blocks']['actions']['tools'], [changed])
            self.assertEqual(db.get_campaign('A', 'C1'), self.original)

    def test_bad_url_cannot_reserve_campaign(self):
        self.reject_then_retry([rest(), dict(hook(), url='/relative')], 'url')

    def test_duplicate_id_across_skills(self):
        self.reject_then_retry([rest(), dict(hook(), id='quote')], 'id')

    def test_partial_declaration_is_not_a_legacy_reference(self):
        self.reject_then_retry([{'skill': 'price', 'id': 'quote'}], 'kind|mode|method|url|secret_ref|inputs|params|result_paths|tools')

    def test_write_needs_key_configuration_before_save(self):
        self.reject_then_retry([dict(hook(), idempotency_header=None)], 'idempotency_header')


class ToolTests(unittest.TestCase):
    def setUp(self):
        from agrobot import tools
        self.api = tools

    def test_read_and_address_change(self):
        tool = rest()
        for url in ('https://c1.invalid/quote', 'http://c2.invalid:8080/prices'):
            tool['url'] = url
            self.api.validate_tool(tool)
            for request in (self.api.preview_tool(tool, {'sku': 'A-7'}),
                            self.api.authorize_tool(tool, ['price'], [deepcopy(tool)], {'sku': 'A-7'})):
                self.assertEqual(request['method'], 'GET')
                self.assertEqual(request['url'], url)
                self.assertEqual(request['params'], {'article': 'A-7'})

    def test_address_and_mapping_validation_for_both_kinds(self):
        for tool in (rest(), hook()):
            self.api.validate_tool(tool)
            for field, values in {
                'id': [' '], 'skill': [''], 'kind': ['shell'], 'mode': ['run'],
                'method': ['BOGUS', 'GET\r\nX: 1'], 'secret_ref': [' ', None],
                'url': ['/path', 'ftp://host.invalid', 'https:///path', 'http://bad host.invalid',
                        'https://x.invalid:65536/', 'https://user:pass@x.invalid/',
                        'https://x.invalid/\nnext'],
                'inputs': [['sku', 'sku', 'qty'], ['sku', '', 'qty'], 'sku'],
                'params': [{'article': 'unknown'}, {'': 'sku'}],
                'result_paths': [dict(tool['result_paths'], status='data..state'),
                                 dict(tool['result_paths'], status=' ')],
                'success_status': [''], 'consent_required': ['false'],
                'retry_policy': ['unbounded'],
            }.items():
                for value in values:
                    with self.subTest(kind=tool['kind'], field=field, value=value):
                        with self.assertRaisesRegex(ValueError, field):
                            self.api.validate_tool(dict(tool, **{field: value}))

    def test_write_cannot_rely_on_http_success_or_blind_retry(self):
        for kind in ('rest', 'webhook'):
            for field, value in [('consent_required', False), ('idempotency_header', ' '),
                                 ('idempotency_header', 'Key\r\nOther: x'),
                                 ('retry_policy', 'new_key'), ('conflict_policy', 'overwrite'),
                                 ('result_paths', {'status': 'state'}),
                                 ('result_paths', {'status': 'state', 'external_id': ''})]:
                with self.subTest(kind=kind, field=field, value=value):
                    tool = dict(hook(), kind=kind)
                    self.api.validate_tool(tool)
                    tool[field] = value
                    with self.assertRaisesRegex(ValueError, field + ('|external_id' if field == 'result_paths' else '')):
                        self.api.validate_tool(tool)

    def test_preview_is_repeatable_without_secret_network_or_sqlite(self):
        tool, inputs = hook(), {'sku': 'A-7', 'qty': 3}
        before = deepcopy((tool, inputs))
        with patch.dict('os.environ', C1_API='synthetic-private-value'), \
             patch('socket.getaddrinfo', side_effect=AssertionError) as dns, \
             patch('socket.socket.connect', side_effect=AssertionError) as network, \
             patch('sqlite3.connect', side_effect=AssertionError) as database:
            preview = self.api.preview_tool(tool, inputs)
            self.assertEqual(preview['method'], 'POST')
            self.assertEqual(preview['url'], 'https://c1.invalid/reserve')
            self.assertEqual(preview['params'], {'article': 'A-7', 'amount': 3})
            self.assertNotIn('synthetic-private-value', repr(preview))
            self.assertNotIn('operation_id', preview)
            self.assertEqual(preview, self.api.preview_tool(tool, inputs))
            self.assertEqual((tool, inputs), before)
            for dependency in (dns, network, database):
                dependency.assert_not_called()

    def test_invalid_runtime_fields_do_not_reach_request(self):
        for inputs in ({'sku': 'A'}, {'qty': 1, 'sku': 'A', 'url': 'https://other.invalid'}):
            with self.subTest(inputs=inputs):
                with self.assertRaisesRegex(ValueError, 'input|qty|url'):
                    self.api.preview_tool(hook(), inputs)
                with self.assertRaisesRegex(ValueError, 'input|qty|url'):
                    self.api.authorize_tool(hook(), ['stock'], [hook()], inputs,
                                            consent=True, idempotency_key='K1')

    def test_write_requires_explicit_consent_and_nonblank_key(self):
        args = (hook(), ['stock'], [hook()], {'sku': 'A', 'qty': 3})
        for consent, key, field in [(False, 'K1', 'consent'), ('yes', 'K1', 'consent'),
                                    (True, None, 'idempotency_key'), (True, '  ', 'idempotency_key')]:
            with self.subTest(consent=consent, key=key):
                with self.assertRaisesRegex(ValueError, field):
                    self.api.authorize_tool(*args, consent=consent, idempotency_key=key)
        for _ in range(2):
            request = self.api.authorize_tool(*args, consent=True, idempotency_key='K1')
            self.assertEqual(request['params'], {'article': 'A', 'amount': 3})
            self.assertEqual(request['headers']['Idempotency-Key'], 'K1')


class ProposedM09Tests(unittest.TestCase):
    def test_intersection_excludes_legacy_and_revoked_skills(self):
        from agrobot.tools import available_tools
        tools = [rest(), hook(), {'skill': 'price'}]
        self.assertEqual(available_tools(['price', 'other'], tools), [rest()])
        self.assertEqual(available_tools(['stock'], tools), [hook()])
        self.assertEqual(available_tools([], tools), [])
        self.assertEqual(available_tools(['price'], [{'skill': 'price'}]), [])

    def test_recheck_each_attempt_and_isolate_same_id_in_c1_c2(self):
        from agrobot.tools import authorize_tool
        skills, c1 = ['stock'], [hook()]
        c2 = [dict(hook(), url='https://c2.invalid/other', secret_ref='C2_API')]

        def admit(tool, current):
            return authorize_tool(tool, skills, current, {'sku': 'A', 'qty': 1},
                                  consent=True, idempotency_key='K1')

        self.assertEqual(admit(hook(), c1)['url'], 'https://c1.invalid/reserve')
        skills.clear()
        with self.assertRaisesRegex(ValueError, 'skill'):
            admit(hook(), c1)
        skills.append('stock')
        c1.clear()
        for current in (c1, c2, [{'skill': 'stock'}], [dict(hook(), secret_ref='C2_API')],
                        [dict(hook(), url='https://c2.invalid/other')]):
            with self.subTest(current=current):
                with self.assertRaisesRegex(ValueError, 'tool|id|secret_ref|url'):
                    admit(hook(), current)
        self.assertEqual(admit(deepcopy(c2[0]), c2)['url'], 'https://c2.invalid/other')
