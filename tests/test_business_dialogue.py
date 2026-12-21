import asyncio
from copy import deepcopy
from datetime import datetime
import unittest

from integration.contracts import CallScope, CampaignSnapshot, DialogueCapture, FieldAddress, SemanticProposal, ToolReceipt
from integration.dialogue import DialogueController, StaleTurn


def example(scope=None):
    scope = scope or CallScope(owner_id='owner', manager_id='manager', campaign_id='campaign',
                               snapshot_id='snapshot', attempt_id='test', session_id='session', mode='browser_test',
                               manager_version=2, config_version=3)
    blocks = {'dialogue': {'role': 'Диспетчер', 'goal': 'Запросы на обслуживание', 'script': 'Уточнить оборудование'},
              'schema': {'fields': [{'key': 'requests', 'type': 'array<object>', 'fields': [
                  {'key': 'machine', 'label': 'оборудование', 'type': 'string', 'ask_in_call': True,
                   'required_for_completion': True},
                  {'key': 'duration', 'label': 'длительность', 'type': 'number', 'unit': 'ч', 'unit_aliases': ['часа', 'часов'],
                   'ask_in_call': True, 'required_for_completion': True}]}]},
              'funnel': {'stages': ['new', 'review'], 'rules': [{'rule_id': 'missing', 'stage': 'review',
                          'when': {'field': 'requests.duration', 'op': 'any_null'}}]},
              'actions': {'tools': []}, 'delivery': {'timezone': 'Europe/Moscow'}}
    return scope, CampaignSnapshot(owner_id='owner', manager_id='manager', campaign_id='campaign', snapshot_id='snapshot',
                                   manager_version=2, config_version=3, profile={'name':'Тест','skills':[]}, blocks=blocks)


class Model:
    def __init__(self): self.proposal = None
    async def interpret(self, context, text, allowed_effects):
        if 'исправить' in text.lower():
            target = context['card']['requests'][0]['item_id']
            return SemanticProposal(action='correct', quote='7 часов',
                                    address=FieldAddress(table_key='requests', item_id=target, field_key='duration'))
        return self.proposal or SemanticProposal(action='unknown')


class BusinessDialog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scope, self.snapshot = example()
        self.model = Model()
        self.controller = DialogueController(self.snapshot, self.scope, self.model, started_at='2026-12-21T10:00:00+03:00')

    async def delivered(self, response):
        self.assertTrue(await self.controller.on_delivery(response.response_id))
        return response

    async def reply(self, text, delivery=True):
        response = await self.controller.on_final(text)
        if delivery:
            await self.delivered(response)
        return response

    async def test_generic_two_rows_correction_and_delivery(self):
        await self.delivered(await self.controller.start_call())
        await self.reply('трактор')
        response = await self.reply('5 часов', False)
        await self.controller.on_interrupt(response.response_id)
        # A late transport acknowledgement cannot confirm the cancelled readback.
        self.assertFalse(await self.controller.on_delivery(response.response_id))
        readback = await self.reply('да')
        self.assertIn('5', readback.text)
        self.assertIsNone(self.controller.card['requests'][0].get('duration'))
        await self.reply('да')
        await self.reply('да')
        await self.reply('комбайн')
        await self.reply('2 часа')
        await self.reply('да')
        await self.reply('нет')
        before = deepcopy(self.controller.card['requests'])
        response = await self.reply('Исправить длительность первой позиции на 7 часов')
        self.assertIn('7', response.text)
        await self.reply('да')
        await self.reply('готово')
        capture = await self.controller.finish()
        self.assertEqual(capture.card['requests'][0]['duration'], 7)
        self.assertEqual(capture.card['requests'][1], before[1])
        self.assertEqual(capture.card['requests'][0]['item_id'], before[0]['item_id'])
        self.assertEqual(capture.status, 'complete')
        refs = {e.evidence_id: e for e in capture.evidence}
        final = next(o for o in reversed(capture.observations) if o.address.field_key == 'duration' and o.status == 'confirmed')
        self.assertEqual(final.value, 7)
        self.assertIn('speech_delivery', {refs[key].kind for key in final.evidence_refs})
        self.assertEqual(DialogueCapture.model_validate_json(capture.model_dump_json()), capture)
        self.assertEqual(await self.controller.finish(), capture)

    async def test_two_unknowns_review_preserves_null(self):
        await self.delivered(await self.controller.start_call())
        await self.reply('не знаю')
        result = await self.reply('не знаю')
        self.assertTrue(result.terminal)
        capture = await self.controller.finish()
        self.assertEqual(capture.status, 'manager_review')
        self.assertIsNone(capture.card['requests'][0]['machine'])
        self.assertIsNone(capture.card['requests'][0]['duration'])

    async def test_callback_needs_delivery_and_assent(self):
        await self.delivered(await self.controller.start_call())
        result = await self.reply('Перезвоните завтра в 18:30', False)
        await self.controller.on_interrupt(result.response_id)
        await self.reply('да')
        self.assertFalse(self.controller.terminal)
        await self.reply('да')
        self.assertTrue(self.controller.terminal)
        capture = await self.controller.finish()
        self.assertEqual(capture.callback_at, '2026-12-22T15:30:00+00:00')
        self.assertGreaterEqual(len(capture.callback_evidence_refs), 3)

    async def test_dnc_preempts_waiting_semantic_result(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        effects = []
        class BlockingModel:
            async def interpret(self, context, text, allowed_effects):
                started.set()
                await finish.wait()
                return SemanticProposal(action='unknown')
        async def effect(effect):
            effects.append(effect)
        controller = DialogueController(self.snapshot, self.scope, BlockingModel(), effect)
        await controller.on_delivery((await controller.start_call()).response_id)
        pending = asyncio.create_task(controller.on_final('Не знаю'))
        await started.wait()
        refusal = await controller.on_final('Не звоните мне больше')
        self.assertTrue(refusal.terminal)
        self.assertEqual(effects[0].refusal_reason, 'do_not_call')
        finish.set()
        with self.assertRaises(StaleTurn):
            await pending
        capture = await controller.finish()
        self.assertEqual(capture.refusal_reason, 'do_not_call')
        self.assertEqual(capture.status, 'refused')

    async def test_foreign_address_and_scope_refused(self):
        await self.delivered(await self.controller.start_call())
        self.model.proposal = SemanticProposal(action='answer', quote='миллион',
                                               address=FieldAddress(table_key='requests', item_id='foreign', field_key='duration'))
        await self.reply('возможно миллион?')
        self.assertFalse(self.controller._observations)
        with self.assertRaises(ValueError):
            FieldAddress(table_key='requests', field_key='duration')
        with self.assertRaises(ValueError):
            CallScope.model_validate(dict(self.scope.model_dump(), contact_id=1))

    async def test_agro_short_label_ordinal_correction(self):
        from agrobot.agro_template import build_agro_blocks
        view = self.snapshot.model_dump(mode='json')
        view['blocks'] = build_agro_blocks()
        view['profile']['skills'] = ['prices']
        base = {'enterprise': 'Тест', 'stock': 'есть', 'offers': [
            {'item_id': 'wheat', 'product': 'пшеница', 'volume': 10, 'price': 15000,
             'vat': 'включён', 'quality': '3 класс', 'shipment': 'самовывоз'},
            {'item_id': 'barley', 'product': 'ячмень', 'volume': 20, 'price': 12000,
             'vat': 'без НДС', 'quality': '2 класс', 'shipment': 'доставка'}]}
        class ModelThatMustNotGuess:
            async def interpret(self, context, text, allowed_effects):
                return SemanticProposal(action='correct', quote='16000 рублей за тонну',
                        address=FieldAddress(table_key='offers', item_id='wheat', field_key='price'))
        # No model is needed for an unambiguous imperative, ordinal and value.
        controller = DialogueController(view, self.scope, initial_card=base)
        await controller.on_delivery((await controller.start_call()).response_id)
        await controller.on_delivery((await controller.on_final('нет')).response_id)
        reply = await controller.on_final('Исправьте цену первой позиции на 16000 рублей за тонну')
        self.assertIn('16000', reply.text)
        self.assertEqual(controller.card['offers'][0]['price'], 15000)
        await controller.on_interrupt(reply.response_id)
        self.assertFalse(await controller.on_delivery(reply.response_id))
        reply = await controller.on_final('да')
        self.assertEqual(controller.card['offers'][0]['price'], 15000)
        await controller.on_delivery(reply.response_id)
        await controller.on_delivery((await controller.on_final('да')).response_id)
        capture = await controller.finish()
        self.assertEqual(capture.card['offers'][0]['price'], 16000)
        self.assertEqual(capture.card['offers'][1], base['offers'][1])

        # When the model supplies the interpretation instead, the same short
        # label still resolves only where the contact gave a unique target.
        controller = DialogueController(view, self.scope, ModelThatMustNotGuess(), initial_card=base)
        await controller.on_delivery((await controller.start_call()).response_id)
        await controller.on_delivery((await controller.on_final('нет')).response_id)
        reply = await controller.on_final('Хотелось бы исправить цену первой позиции на 16000 рублей за тонну')
        self.assertIn('16000', reply.text)
        await controller.on_delivery(reply.response_id)
        await controller.on_delivery((await controller.on_final('да')).response_id)
        self.assertEqual(controller.card['offers'][0]['price'], 16000)
        reply = await controller.on_final('Исправьте цену на 16000 рублей за тонну')
        self.assertNotIn('16000', reply.text)
        self.assertEqual(controller.card['offers'][1], base['offers'][1])

    async def test_agro_conditional_collection_and_busy(self):
        from agrobot.agro_template import build_agro_blocks
        view = self.snapshot.model_dump(mode='json')
        view['blocks'] = build_agro_blocks()
        view['profile']['skills'] = ['prices']
        controller = DialogueController(view, self.scope, initial_card={'enterprise': 'Тест'},
                                        started_at='2026-12-21T10:00:00+03:00')
        await controller.on_delivery((await controller.start_call()).response_id)
        response = await controller.on_final('нет')
        self.assertIn('собраны', response.text)
        capture = await controller.finish()
        self.assertEqual(capture.card['stock'], 'нет')
        self.assertEqual(capture.card['offers'], [])
        controller = DialogueController(view, self.scope, initial_card={'enterprise': 'Тест'},
                                        started_at='2026-12-21T10:00:00+03:00')
        await controller.on_delivery((await controller.start_call()).response_id)
        response = await controller.on_final('позже')
        self.assertIn('дату', response.text)
        self.assertEqual(controller.card['offers'], [])
        response = await controller.on_final('сейчас занят, перезвоните завтра в 18:30')
        self.assertIn('18:30', response.text)
        await controller.on_delivery(response.response_id)
        await controller.on_final('да')
        capture = await controller.finish()
        self.assertTrue(capture.busy_reported)
        self.assertEqual(capture.callback_at, '2026-12-22T15:30:00+00:00')

    async def test_write_conflict_new_consent_and_key(self):
        view = self.snapshot.model_dump(mode='json')
        view['profile']['skills'] = ['reservation']
        view['blocks']['schema'] = {'fields': [{'key': 'slot', 'type': 'string'}]}
        view['blocks']['funnel'] = {'stages': ['new']}
        tool = dict(id='reserve', skill='reservation', kind='rest', mode='write', method='POST',
                    url='https://example.org/reserve', secret_ref='test', inputs=['slot'], params={'slot':'slot'},
                    result_paths={'status':'status','external_id':'id'}, success_status='ok', consent_required=True,
                    retry_policy='same_key', idempotency_header='Idempotency-Key', conflict_policy='reconfirm')
        view['blocks']['actions']['tools'] = [tool]
        effects = []
        async def execute(effect):
            intent = effect.intent
            effects.append(intent)
            if len(effects) == 1:
                return ToolReceipt(receipt_id='conflict', tool_call_id=intent.tool_call_id, scope=self.scope,
                                   mode='write', outcome='conflict', operation_key=intent.idempotency_key,
                                   result={'options': [{'slot': '15:00'}]})
            return ToolReceipt(receipt_id='done', tool_call_id=intent.tool_call_id, scope=self.scope,
                               mode='write', outcome='succeeded', operation_key=intent.idempotency_key,
                               external_id='reservation-15')
        self.model.proposal = SemanticProposal(action='prepare_write', quote='забронируйте', tool_id='reserve')
        controller = DialogueController(view, self.scope, self.model, execute, initial_card={'slot':'14:00'})
        await controller.on_delivery((await controller.start_call()).response_id)
        request = await controller.on_final('забронируйте')
        self.assertIn('14:00', request.text)
        self.assertFalse(effects)
        await controller.on_delivery(request.response_id)
        conflict = await controller.on_final('да')
        self.assertIn('15:00', conflict.text)
        await controller.on_delivery(conflict.response_id)
        request = await controller.on_final('вариант 1')
        self.assertIn('Подтверждаете', request.text)
        self.assertEqual(len(effects), 1)
        await controller.on_delivery(request.response_id)
        response = await controller.on_final('да')
        self.assertIn('reservation-15', response.text)
        self.assertEqual(effects[1].inputs, {'slot':'15:00'})
        self.assertNotEqual(effects[0].idempotency_key, effects[1].idempotency_key)
        self.assertNotEqual(effects[0].consent_ref, effects[1].consent_ref)
        capture = await controller.finish()
        self.assertEqual(len(capture.tool_receipts), 2)
        self.assertFalse(any(issue.startswith('tool_conflict:') for issue in capture.issues))

    async def test_semantic_wire_reference_and_literal_validation(self):
        from app.llm import SemanticWireProposal, _resolve_semantic_proposal, _semantic_addresses
        card = {'requests': [{'item_id': 'first', 'machine': 'трактор', 'duration': 5},
                             {'item_id': 'second', 'machine': 'комбайн', 'duration': 2}]}
        refs, labels = _semantic_addresses({'schema': self.snapshot.blocks['schema'], 'card': card})
        utterance = 'Исправьте длительность первой позиции на 7 часов'
        proposal = _resolve_semantic_proposal(SemanticWireProposal(action='correct', quote=utterance,
                                               address_ref='requests/first/duration'), refs, utterance)
        self.assertEqual(proposal.address, FieldAddress(table_key='requests', item_id='first', field_key='duration'))
        self.assertEqual(proposal.quote, '7 часов')
        self.assertIn({'ref': 'requests/second/duration', 'label': 'длительность',
                       'table': 'requests', 'row_number': 2}, labels)
        with self.assertRaises(ValueError):
            _resolve_semantic_proposal(SemanticWireProposal(action='correct', quote='7 часов',
                                       address_ref='requests/foreign/duration'), refs, utterance)

    async def test_tool_receipt_requires_external_identity(self):
        with self.assertRaises(ValueError):
            ToolReceipt(receipt_id='r', tool_call_id='t', scope=self.scope, mode='write', outcome='succeeded')


if __name__ == '__main__':
    unittest.main()
