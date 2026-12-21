from copy import deepcopy
import json
from types import SimpleNamespace
import unittest

from app.config import Settings
from app.llm import (CampaignConfirmation, CampaignExtraction, CampaignKnowledgeIntent, CampaignOptions, CampaignQuestionCheck, CampaignRepair,
                     CampaignSearchQuery, CampaignSpokenReply, CampaignTurnPlan, LlamaCpp)
from integration.contracts import FieldAddress, SemanticFieldProposal, SemanticProposal
from integration.model_dialogue import ModelDialogueController
from integration.postcall import _callback_proof
from integration.postcall_merge import _proof, verified_evidence
from tests.test_business_dialogue import example


class ScriptedModel:
    def __init__(self):
        self.decisions = []
        self.contexts = []
        self.compositions = []

    async def interpret_campaign(self, context, text, actions):
        self.contexts.append((deepcopy(context), text))
        assert self.decisions, text
        return self.decisions.pop(0)

    async def compose_campaign_reply(self, context, outcome, required_text=''):
        self.compositions.append((deepcopy(context), outcome, required_text))
        return ('Уточню один момент. ' + required_text) if required_text else ('Давайте продолжим. ' + outcome)


class ModelDialogueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scope, self.snapshot = example()
        self.model = ScriptedModel()
        self.controller = ModelDialogueController(self.snapshot, self.scope, self.model,
            started_at='2026-12-21T10:00:00+03:00')

    async def open(self):
        reply = await self.controller.start_call()
        self.assertTrue(await self.controller.on_delivery(reply.response_id))
        return reply

    def address(self, field, row=0):
        return FieldAddress(table_key='requests', item_id=self.controller.card['requests'][row]['item_id'], field_key=field)

    async def turn(self, text, action, *, delivered=True, quote=None, **options):
        self.model.decisions.append(SemanticProposal(action=action, quote=text if quote is None else quote, **options))
        reply = await self.controller.on_final(text)
        if delivered:
            self.assertTrue(await self.controller.on_delivery(reply.response_id))
        return reply

    async def test_natural_context_and_batch_with_semantic_confirmation(self):
        opening = await self.open()
        chat = await self.turn('А вы вообще по какому поводу?', 'chat', reply='Хочу узнать, какая техника нужна для обслуживания.')
        self.assertTrue(chat.text.endswith(self.controller._question_text()))
        self.assertEqual(self.model.compositions[-1][0]['reply_hint'], 'Хочу узнать, какая техника нужна для обслуживания.')
        self.assertIsNone(self.controller.card['requests'][0].get('machine'))
        reply = await self.turn('Для ремонта нужен трактор на 5 часов, пожалуйста.', 'collect', facts=[
            SemanticFieldProposal(address=self.address('machine'), quote='трактор'),
            SemanticFieldProposal(address=self.address('duration'), quote='5 часов')], delivered=False)
        self.assertEqual(self.controller.card['requests'][0]['machine'], 'трактор')
        self.assertIsNone(self.controller.card['requests'][0].get('duration'))
        self.assertIn('5', reply.text)
        await self.controller.on_interrupt(reply.response_id)
        self.assertFalse(await self.controller.on_delivery(reply.response_id))
        await self.turn('Именно так, всё верно.', 'confirm')
        self.assertIsNone(self.controller.card['requests'][0].get('duration'))
        await self.turn('Да, эта длительность подходит.', 'confirm')
        self.assertEqual(self.controller.card['requests'][0]['duration'], 5)
        await self.turn('Больше оборудования не понадобится.', 'close_table')
        await self.turn('Спасибо, на этом закончим.', 'finish')
        capture = await self.controller.finish()
        self.assertEqual(capture.status, 'complete')
        observation = next(o for o in reversed(capture.observations) if o.address.field_key == 'duration' and o.status == 'confirmed')
        valid = verified_evidence(capture)
        refs = [valid[r] for r in observation.evidence_refs]
        self.assertTrue(any(r.assent_for for r in refs))
        self.assertTrue(_proof(self.snapshot.blocks['schema']['fields'][0]['fields'][1], observation, refs,
                               capture, '2026-12-21T10:00:00+03:00', 'Europe/Moscow'))
        history = self.model.contexts[1][0]['history']
        self.assertIn({'speaker':'manager', 'text':opening.text}, history)
        self.assertIn({'speaker':'manager', 'text':chat.text}, history)
        self.assertEqual(len(self.model.contexts), 6)

    async def test_unverified_chatter_cannot_replace_the_open_business_question(self):
        await self.open()
        question = self.controller._question_text()

        async def ungrounded_reply(*_args):
            return 'Хорошо, я уточню несколько параметров.'

        self.model.compose_campaign_reply = ungrounded_reply
        response = await self.turn('Продолжайте, слушаю.', 'chat', reply='Что именно хотите обсудить?')
        self.assertEqual(response.text, question)
        self.assertEqual(self.controller._question.address, self.address('machine'))
        self.assertIsNone(self.controller.card['requests'][0].get('machine'))
        await self.turn('Компрессор.', 'answer', quote='Компрессор', address=self.address('machine'))
        self.assertEqual(self.controller.card['requests'][0]['machine'], 'Компрессор')
        self.assertEqual(self.controller._question.address, self.address('duration'))

    async def test_natural_skip_and_multirow_correction(self):
        await self.open()
        await self.turn('Требуется комбайн.', 'answer', quote='комбайн', address=self.address('machine'))
        await self.turn('Пока не могу сказать, сколько он понадобится.', 'skip')
        await self.turn('Добавьте пожалуйста и трактор.', 'new_item')
        await self.turn('Трактор, обычный.', 'answer', quote='Трактор', address=self.address('machine', 1))
        await self.turn('на 2 часа', 'answer', quote='2 часа', address=self.address('duration', 1))
        await self.turn('Угу, согласен.', 'confirm')
        await self.turn('Это всё по оборудованию.', 'close_table')
        second = deepcopy(self.controller.card['requests'][1])
        await self.turn('Первый комбайн понадобится на 7 часов.', 'correct', quote='7 часов',
                        target_quote='Первый комбайн', address=self.address('duration'))
        await self.turn('Подходит, оставим так.', 'confirm')
        capture = await self.controller.finish()
        self.assertEqual(capture.card['requests'][0]['duration'], 7)
        self.assertEqual(capture.card['requests'][1], second)

    async def test_callback_semantic_assent_and_refusal(self):
        await self.open()
        reply = await self.turn('Давайте свяжемся завтра в 18:30.', 'callback', quote='завтра в 18:30')
        self.assertIn('18:30', reply.text)
        await self.turn('Меня вполне устраивает такой вариант.', 'confirm')
        capture = await self.controller.finish()
        self.assertEqual(capture.callback_at, '2026-12-22T15:30:00+00:00')
        self.assertTrue(_callback_proof(self.snapshot, SimpleNamespace(started_at='2026-12-21T10:00:00+03:00'), capture))
        controller = ModelDialogueController(self.snapshot, self.scope, self.model)
        await controller.on_delivery((await controller.start_call()).response_id)
        self.model.decisions.append(SemanticProposal(action='refusal_do_not_call', quote='Уберите мой номер из обзвона'))
        result = await controller.on_final('Уберите мой номер из обзвона, пожалуйста.')
        self.assertTrue(result.terminal)
        self.assertEqual((await controller.finish()).refusal_reason, 'do_not_call')

    async def test_enum_semantics_are_bound_to_allowed_options_and_evidence(self):
        blocks = deepcopy(self.snapshot.blocks)
        blocks['schema'] = {'fields':[{'key':'priority','label':'Приоритет','type':'enum','options':['обычный','срочный'],
                                      'ask_in_call':True, 'required_for_completion':True}]}
        blocks['funnel'] = {'stages':['new']}
        self.snapshot = self.snapshot.model_copy(update={'blocks':blocks})
        self.controller = ModelDialogueController(self.snapshot, self.scope, self.model)
        await self.open()
        await self.turn('Горит, нужно как можно быстрее.', 'answer', address=FieldAddress(field_key='priority'),
                        quote='Горит, нужно как можно быстрее', value='высокий')
        self.assertIsNone(self.controller.card['priority'])
        await self.turn('Требуется без промедления.', 'answer', address=FieldAddress(field_key='priority'),
                        quote='без промедления', value='срочный')
        if self.controller._pending:
            await self.turn('Да, это действительно срочно.', 'confirm')
        capture = await self.controller.finish()
        self.assertEqual(capture.card['priority'], 'срочный')
        observation = next(o for o in reversed(capture.observations) if o.status=='confirmed')
        refs = [verified_evidence(capture)[r] for r in observation.evidence_refs]
        self.assertTrue(_proof(blocks['schema']['fields'][0], observation, refs, capture,
                               '2026-12-21T10:00:00+03:00', 'Europe/Moscow'))


class CampaignIntentRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_literal_collection_precedes_conversational_and_reference_routing(self):
        scope, snapshot = example()
        controller = ModelDialogueController(snapshot, scope)
        await controller.on_delivery((await controller.start_call()).response_id)
        context = controller._context()
        context['supported_actions'].append({'id':'published_knowledge_search','mode':'read','inputs':['query']})

        for action in ('chat', 'clarify', 'read'):
            with self.subTest(action=action):
                stages = []
                model = LlamaCpp(None, Settings(), SimpleNamespace(load=lambda _stage: 'fixture'))

                async def structured(payload, schema):
                    stages.append(schema)
                    if schema is CampaignTurnPlan:
                        return schema(action=action, reply='Что хотите обсудить?',
                            tool_id='published_knowledge_search' if action=='read' else '', inputs={})
                    if schema is CampaignExtraction:
                        data = json.loads(payload['messages'][1]['content'])
                        cells = {field['ref']:{'quote':'Компрессор' if field['field_key']=='machine' else '3 часа','value':None}
                                 for field in data['context']['addresses']}
                        return schema(cells=cells, target_quote='')
                    self.fail(f'Unexpected model step {schema}')

                model._structured = structured
                proposal = await model.interpret_campaign(context, 'Компрессор на 3 часа.',
                    ('answer','collect','chat','clarify','read'))
                self.assertEqual(proposal.action, 'collect')
                self.assertEqual([fact.quote for fact in proposal.facts], ['Компрессор', '3 часа'])
                self.assertEqual(stages, [CampaignTurnPlan, CampaignExtraction])

        model = LlamaCpp(None, Settings(), SimpleNamespace(load=lambda _stage: 'fixture'))

        async def actual_question(payload, schema):
            if schema is CampaignTurnPlan:
                return schema(action='read', reply='', tool_id='published_knowledge_search', inputs={})
            if schema is CampaignExtraction:
                data = json.loads(payload['messages'][1]['content'])
                return schema(cells={f['ref']:{'quote':'','value':None} for f in data['context']['addresses']}, target_quote='')
            if schema is CampaignKnowledgeIntent:
                return schema(requested=True)
            self.assertIs(schema, CampaignSearchQuery)
            return schema(query='регламент')

        model._structured = actual_question
        proposal = await model.interpret_campaign(context, 'А какой у вас регламент?',
            ('answer','collect','chat','clarify','read'))
        self.assertEqual(proposal.action, 'read')
        self.assertEqual(proposal.inputs, {'query':'регламент'})

        async def partial_answer(payload, schema):
            if schema is CampaignTurnPlan:
                return schema(action='collect', reply='', tool_id='', inputs={})
            self.assertIs(schema, CampaignExtraction)
            data = json.loads(payload['messages'][1]['content'])
            eligible = data['context']['addresses']
            if len(eligible)==1:
                return schema(cells={eligible[0]['ref']:{'quote':'Компрессор','value':None}},target_quote='')
            return schema(cells={f['ref']:{'quote':'3 часа' if f['field_key']=='duration' else '', 'value':None}
                                 for f in eligible},target_quote='')

        model._structured = partial_answer
        proposal = await model.interpret_campaign(context, 'Компрессор на 3 часа.', ('answer','collect','chat','clarify'))
        self.assertEqual({f.address.field_key:f.quote for f in proposal.facts},
                         {'machine':'Компрессор','duration':'3 часа'})

    async def test_enum_extraction_is_constrained_by_configured_options_and_empty_assent_continues(self):
        scope, snapshot = example()
        blocks = deepcopy(snapshot.blocks)
        blocks['schema'] = {'fields':[{'key':'supply','type':'enum','label':'Наличие материала',
            'options':['доступен','отсутствует'],'ask_in_call':True, 'question':'Что есть в наличии?'}]}
        blocks['funnel'] = {'stages':['new']}
        controller = ModelDialogueController(snapshot.model_copy(update={'blocks':blocks}), scope)
        await controller.on_delivery((await controller.start_call()).response_id)
        model = LlamaCpp(None, Settings(), SimpleNamespace(load=lambda _stage: 'fixture'))

        async def structured(payload, schema):
            if schema is CampaignTurnPlan:
                return schema(action='collect', reply='', tool_id='', inputs={})
            if schema is CampaignOptions:
                self.assertEqual(payload['response_format']['schema']['properties']['values']['properties']['a1']['enum'],
                                 [None,'доступен','отсутствует'])
                return schema(values={'a1':'доступен'})
            cell_schema = payload['response_format']['schema']['properties']['cells']['properties']['a1']
            self.assertEqual(cell_schema['anyOf'][1]['properties']['value']['enum'], ['доступен','отсутствует'])
            statement = json.loads(payload['messages'][1]['content'])['text']
            # The broad extractor can choose the wrong category; the narrow
            # option resolver must make the context-bound semantic decision.
            cell = {'quote':'Медь','value':'отсутствует'} if statement=='Медь.' else {'quote':'','value':None}
            return schema(cells={'a1':cell}, target_quote='')

        model._structured = structured
        proposal = await model.interpret_campaign(controller._context(), 'Медь.', ('collect','chat','clarify'))
        self.assertEqual(proposal.facts[0].value, 'доступен')
        proposal = await model.interpret_campaign(controller._context(), 'Продолжайте.', ('collect','chat','clarify'))
        self.assertEqual(proposal.action, 'chat')
        self.assertFalse(proposal.facts)

        async def revoke(payload, schema):
            if schema is CampaignTurnPlan:
                return schema(action='revoke', reply='', tool_id='', inputs={})
            self.assertIs(schema, CampaignExtraction)
            return schema(cells={'a1':{'quote':'отзываю','value':None}},target_quote='наличие материала')

        model._structured = revoke
        proposal = await model.interpret_campaign(controller._context(), 'Сведения про наличие материала отзываю.',
            ('revoke','clarify'))
        self.assertEqual(proposal.action,'revoke')
        self.assertEqual(proposal.address,FieldAddress(field_key='supply'))

    async def test_repair_after_more_uses_recent_address_and_keeps_other_rows(self):
        scope, snapshot = example()
        blocks = deepcopy(snapshot.blocks)
        blocks['schema']['fields'][0]['fields'] = [blocks['schema']['fields'][0]['fields'][0]]
        blocks['funnel'] = {'stages':['new']}
        scripted = ScriptedModel()
        controller = ModelDialogueController(snapshot.model_copy(update={'blocks':blocks}), scope, scripted)
        await controller.on_delivery((await controller.start_call()).response_id)
        address = FieldAddress(table_key='requests', item_id=controller.card['requests'][0]['item_id'], field_key='machine')
        scripted.decisions.append(SemanticProposal(action='answer', address=address, quote='Комбайн'))
        await controller.on_delivery((await controller.on_final('Комбайн')).response_id)
        self.assertEqual(controller._question.kind, 'more')
        model = LlamaCpp(None, Settings(), SimpleNamespace(load=lambda _stage: 'fixture'))

        async def structured(payload, schema):
            data = json.loads(payload['messages'][1]['content'])
            if schema is CampaignTurnPlan:
                return schema(action='collect', reply='', tool_id='', inputs={})
            if schema is CampaignRepair:
                self.assertEqual(data['context']['recent_fields'], ['a1'])
                self.assertEqual(data['context']['addresses'][0]['value'], 'Комбайн')
                return schema(action='correct', correction_ref='a1')
            self.assertIs(schema, CampaignExtraction)
            self.assertTrue(data['context']['selected_correction'])
            return schema(cells={'a1':{'quote':'станок','value':None}},target_quote='')

        model._structured = structured
        proposal = await model.interpret_campaign(controller._context(), 'Ой, оговорился, нужен станок.',
            ('correct','collect','chat','clarify','new_item','close_table'))
        self.assertEqual(proposal.action, 'correct')
        self.assertEqual(proposal.address, address)
        self.assertEqual(proposal.quote, 'станок')
        self.assertEqual(proposal.target_quote, 'Ой, оговорился, нужен станок.')
        scripted.decisions.append(proposal)
        await controller.on_delivery((await controller.on_final('Ой, оговорился, нужен станок.')).response_id)
        self.assertEqual(controller.card['requests'], [{'item_id':address.item_id, 'machine':'станок'}])

    async def test_confirmation_is_resolved_against_delivered_readback_before_field_extraction(self):
        scope, snapshot = example()
        scripted = ScriptedModel()
        controller = ModelDialogueController(snapshot, scope, scripted)
        await controller.on_delivery((await controller.start_call()).response_id)
        address = FieldAddress(table_key='requests', item_id=controller.card['requests'][0]['item_id'], field_key='machine')
        scripted.decisions.append(SemanticProposal(action='collect', facts=[
            SemanticFieldProposal(address=address, quote='Компрессор'),
            SemanticFieldProposal(address=address.model_copy(update={'field_key':'duration'}), quote='3 часа')]))
        await controller.on_delivery((await controller.on_final('Компрессор, 3 часа')).response_id)
        self.assertIsNotNone(controller._pending)
        model = LlamaCpp(None, Settings(), SimpleNamespace(load=lambda _stage: 'fixture'))
        stages = []

        async def structured(payload, schema):
            stages.append(schema)
            self.assertIs(schema, CampaignConfirmation)
            data = json.loads(payload['messages'][1]['content'])
            self.assertIn('3', data['pending_confirmation']['readback'])
            return schema(action='confirm')

        model._structured = structured
        proposal = await model.interpret_campaign(controller._context(), 'Да, всё именно так.',
            ('collect','chat','confirm','decline'))
        self.assertEqual(proposal.action,'confirm')
        self.assertEqual(stages,[CampaignConfirmation])

    async def test_natural_wording_is_checked_against_role_and_field_before_delivery(self):
        scope, snapshot = example()
        controller = ModelDialogueController(snapshot, scope)
        opening = await controller.start_call()
        model = LlamaCpp(None, Settings(), SimpleNamespace(load=lambda _stage: 'fixture'))
        context = controller._context()

        async def role_reversal(payload, schema):
            if schema is CampaignSpokenReply:
                return schema(answer='Здравствуйте, Тест.', question='Какую тему вы хотите обсудить?')
            self.assertIs(schema, CampaignQuestionCheck)
            data = json.loads(payload['messages'][1]['content'])
            self.assertEqual(data['current_question']['field']['key'], 'machine')
            self.assertEqual(data['role'], 'Диспетчер')
            return schema(valid=False)

        model._structured = role_reversal
        self.assertEqual(await model.compose_campaign_reply(context, opening.text), opening.text)
