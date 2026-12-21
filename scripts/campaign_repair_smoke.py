"""Exercise contextual speech repairs against the configured dialogue model."""
import asyncio
import json
from uuid import uuid4

import httpx

from app.config import ROOT, Settings
from app.prompts import Prompts
from agrobot.agro_template import build_agro_blocks
from scripts.model_dialogue_smoke import ObservedModel, make_controller, run_case, text_correction_controller


async def main():
    async with httpx.AsyncClient() as client:
        model = ObservedModel(client, Settings(), Prompts(ROOT / 'prompts'))
        blocks = build_agro_blocks()
        for field in blocks['schema']['fields']:
            if field['key'] == 'offers':
                field['fields'] = [f for f in field['fields'] if f['key'] in ('product', 'shipment')]
        controller = make_controller(model, blocks, initial={'stock': 'есть', 'offers': [
            {'item_id': uuid4().hex, 'product': 'Пшеница'}]})

        def shipment_check(controller, capture, result):
            assert len(capture.card['offers']) == 1, capture.card
            assert all('доставк' in t['answer'].casefold() for t in result['turns'][1:]), result['turns']
            assert capture.card['offers'][0]['shipment'].casefold() == 'доставка', capture.card
            assert capture.card['offers'][0]['product'] == 'Пшеница', capture.card

        def equipment_check(controller, capture, result):
            assert [r['machine'].casefold() for r in capture.card['requests']] == ['трактор', 'фрезерный станок'], capture.card
            assert capture.status == 'complete'
            assert any(word in result['turns'][-1]['answer'].casefold() for word in ('заверш', 'законч', 'до свидания')), result['turns'][-1]

        cases = [await run_case(model, 'contextual purchasing repair', controller, [
            'Самовывоз', 'Когда будет возможность подожди слышь я перепутал не самовывоз а доставка',
            'Да перепутал не самовывоз у меня а доставка'], shipment_check),
            await run_case(model, 'contextual repair of latest row', text_correction_controller(model), [
                'Трактор', 'Да, ещё одна позиция', 'Комбайн',
                'Ой, погодите, я тут оговорился, имел в виду фрезерный станок',
                'Больше ничего не нужно'], equipment_check)]
        print(json.dumps([d for d in model.structured_decisions if d['schema'] in ('CampaignSpokenReply', 'CampaignQuestionCheck')], ensure_ascii=False))
        print(json.dumps([{'name': c['name'], 'passed': c['passed'], 'error': c.get('error')} for c in cases], ensure_ascii=False))
        if not all(c['passed'] for c in cases):
            raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
