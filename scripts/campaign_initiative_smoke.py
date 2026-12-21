"""Real GigaChat acceptance of initiative and fact collection across campaign profiles."""
import argparse
import asyncio
import json
from pathlib import Path

import httpx

from agrobot.agro_template import build_agro_blocks
from app.config import ROOT, Settings
from app.prompts import Prompts
from scripts.model_dialogue_smoke import ObservedModel, equipment_blocks, knowledge_check, make_controller, run_case


def procurement_check(controller, capture, result):
    assert capture.card['stock']=='есть', capture.card
    rows = capture.card['offers']
    assert len(rows)==1 and rows[0]['product'].casefold()=='ячмень', capture.card
    assert (rows[0]['volume'], rows[0]['price'])==(18, 14700), capture.card
    assert not capture.tool_receipts, 'An answer to a purchase question must not query the knowledge base'
    assert result['turns'][0]['current_task']=='product', result['turns'][0]
    assert result['turns'][3]['current_task']=='price', result['turns'][3]
    assert result['turns'][3]['answer'].endswith('?'), result['turns'][3]
    assert result['turns'][5]['current_task']=='vat', result['turns'][5]


def service_blocks():
    return {'dialogue':{'role':'Координатор ремонта зданий', 'goal':'Согласовать объём работ с подрядчиком',
                        'script':'Узнайте вид работ, площадь и срок выполнения.'},
            'schema':{'fields':[
                {'key':'kind','label':'Вид работ','type':'string','ask_in_call':True,'required_for_completion':True,
                 'question':'Какие работы можете выполнить?'},
                {'key':'area','label':'Площадь','type':'number','unit':'м²','unit_aliases':['квадратных метров'],
                 'ask_in_call':True,'required_for_completion':True,'question':'Какая площадь?'},
                {'key':'deadline','label':'Срок выполнения','type':'string','ask_in_call':True,'required_for_completion':True,
                 'question':'За какой срок сможете выполнить работы?'}
            ]}, 'funnel':{'stages':['Новая']},'actions':{'tools':[]},'delivery':{'timezone':'Europe/Moscow'}}


def service_check(controller, capture, result):
    assert capture.card['kind'].casefold()=='покраска', capture.card
    assert capture.card['area']==50, capture.card
    assert capture.card['deadline'].casefold()=='две недели', capture.card
    assert capture.status=='complete', capture.issues
    assert result['turns'][0]['current_task']=='kind', result['turns'][0]
    assert result['turns'][0]['answer'].endswith('?'), result['turns'][0]
    assert not capture.tool_receipts


async def main(output):
    async with httpx.AsyncClient() as client:
        model = ObservedModel(client, Settings(), Prompts(ROOT/'prompts'))
        cases = [
            await run_case(model, 'purchase initiative with terse availability and multi-field answers',
                make_controller(model, build_agro_blocks(), knowledge=True,
                    knowledge_content='Зерновые и масличные культуры оцениваются по влажности и классу.'),
                ['Зерновые.', 'Ячмень, 18 тонн.', 'Да, всё верно.', 'Продолжайте, я слушаю.',
                 '14700 рублей за тонну.', 'Да, именно столько.'], procurement_check),
            await run_case(model, 'generic contractor coordination and a conversational aside',
                make_controller(model, service_blocks()),
                ['Слушаю вас, задавайте вопросы.', 'Покраска, 50 квадратных метров.',
                 'Да, площадь именно такая.', 'Две недели.', 'Можем завершить разговор.'], service_check),
            await run_case(model, 'grounded counter-question followed by a compound answer',
                make_controller(model, equipment_blocks(), knowledge=True),
                ['А расскажите, как у вас устроен регламент обслуживания?',
                 'Хорошо, тогда запишите трактор на три часа.', 'Да, столько времени вполне хватит.',
                 'Других заявок сегодня нет.', 'Спасибо, до свидания.'], knowledge_check),
        ]
    report = {'model':Settings().llm_model,'cases':cases,'passed':all(c['passed'] for c in cases)}
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'passed':report['passed'],'errors':[c.get('error') for c in cases]},ensure_ascii=False),flush=True)
    return 0 if report['passed'] else 1


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    raise SystemExit(asyncio.run(main(parser.parse_args().output)))
