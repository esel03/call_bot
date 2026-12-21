"""Exercise the new campaign controller against the real configured GigaChat4.

Synthetic campaigns and browser-test scopes only; no live telephone or business
operation is performed. Run on the model host or on its private network.
"""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

import httpx

from agrobot.agro_template import build_agro_blocks
from agrobot.knowledge import KnowledgeStore
from app.config import Settings, ROOT
from app.llm import LlamaCpp
from app.prompts import Prompts
from integration.contracts import CallScope, CampaignSnapshot
from integration.actions import CampaignActions
from integration.model_dialogue import ModelDialogueController
from integration.postcall import _callback_proof
from types import SimpleNamespace


class ObservedModel(LlamaCpp):
    def __init__(self, *args):
        super().__init__(*args)
        self.decisions = []
        self.structured_decisions = []

    async def _structured(self, payload, schema):
        result = await super()._structured(payload, schema)
        self.structured_decisions.append({'schema':schema.__name__, 'value':result.model_dump(mode='json')})
        return result

    async def interpret_campaign(self, context, text, actions):
        started = perf_counter()
        before = len(self.structured_decisions)
        result = await super().interpret_campaign(context, text, actions)
        self.decisions.append(dict(action=result.action, quote=result.quote, field=result.address.path() if result.address else None,
                                   facts=[fact.model_dump(mode='json') for fact in result.facts], tool_id=result.tool_id,
                                   inputs=result.inputs, target_quote=result.target_quote,
                                   structured=self.structured_decisions[before:], elapsed_ms=round((perf_counter()-started)*1000)))
        return result


def equipment_blocks():
    return {'dialogue': {'role':'Диспетчер сервиса оборудования', 'goal':'Понять, что требуется для ремонта и на какой срок',
        'script':'Поздоровайся и расскажи цель звонка. Уточни нужное оборудование и время работы. Отвечай на вопросы о регламенте.'},
        'schema': {'fields': [{'key':'requests', 'label':'Заявки', 'type':'array<object>', 'fields': [
            {'key':'machine','label':'оборудование','type':'string','ask_in_call':True, 'required_for_completion':True},
            {'key':'duration','label':'длительность','type':'number','unit':'ч','unit_aliases':['часа','часов','час'],
             'ask_in_call':True,'required_for_completion':True}]}]},
        'funnel':{'stages':['Новая']},'actions':{'tools':[]},'delivery':{'timezone':'Europe/Moscow'}}


def make_controller(model, blocks, *, initial=None, knowledge=False, knowledge_content=None, skills=(), mock_responses=None):
    scope = CallScope(owner_id='synthetic', manager_id='m', campaign_id='c', snapshot_id=uuid4().hex,
        attempt_id=uuid4().hex,session_id=uuid4().hex,mode='browser_test',manager_version=1,config_version=1)
    snapshot = CampaignSnapshot(owner_id='synthetic',manager_id='m',campaign_id='c',snapshot_id=scope.snapshot_id,
        profile={'name':'Анна','skills':list(skills)},blocks=blocks,manager_version=1,config_version=1,
        kb_versions={'c':1} if knowledge else {})

    work = TemporaryDirectory(prefix='campaign-quality-')
    db = Path(work.name) / 'published.sqlite'
    with closing(KnowledgeStore(db)) as store:
        if knowledge:
            store.publish('campaign','c',0,[dict(id='regulation',format='markdown',commercial=False,
                content=knowledge_content or 'Регламент обслуживания. Выезд по заявке после согласования времени с диспетчером.')])
    effects = CampaignActions(db, Path(work.name) / 'actions.sqlite', snapshot, scope, mock_responses=mock_responses)
    controller = ModelDialogueController(snapshot,scope,model,effects,initial_card=initial,
                                        started_at='2026-12-21T10:00:00+03:00')
    controller._smoke_work = work
    return controller


async def run_case(model, name, controller, utterances, check):
    result = {'name':name,'turns':[],'passed':False}
    started=perf_counter(); greeting=await controller.start_call()
    await controller.on_delivery(greeting.response_id)
    result['greeting']={'text':greeting.text,'latency_ms':round((perf_counter()-started)*1000)}
    try:
        for utterance in utterances:
            start=perf_counter(); before=len(model.decisions)
            response=await controller.on_final(utterance)
            await controller.on_delivery(response.response_id)
            turn=dict(input=utterance,answer=response.text,decision=model.decisions[-1] if len(model.decisions)>before else None,
                      latency_ms=round((perf_counter()-start)*1000),terminal=response.terminal,
                      current_task=controller._question.address.field_key if controller._question and controller._question.address else
                                   controller._question.kind if controller._question else None,
                      pending=controller._pending.kind if controller._pending else None,
                      writes=sum(r.mode=='write' for r in controller._tool_receipts))
            result['turns'].append(turn)
            print(json.dumps({'case':name,**turn},ensure_ascii=False),flush=True)
        capture=await controller.finish()
        result.update(status=capture.status,card=capture.card,callback_at=capture.callback_at,
                      refusal_reason=capture.refusal_reason,issues=capture.issues,
                      tool_receipts=[r.model_dump(mode='json', exclude={'scope'}) for r in capture.tool_receipts])
        check(controller,capture,result)
        result['passed']=True
    except Exception as error:
        result['error']=f'{type(error).__name__}: {error}'
    return result


def multirow_check(controller,capture,result):
    rows=capture.card['requests']
    assert len(rows)==2, rows
    assert [r['machine'].casefold() for r in rows]==['трактор','комбайн'], rows
    assert [r['duration'] for r in rows]==[7,2], rows
    assert capture.status=='complete', capture.issues
    assert any(t['decision'] and t['decision']['action']=='chat' for t in result['turns']), 'no contextual reply'


def callback_check(controller,capture,result):
    assert capture.callback_at=='2026-12-22T15:30:00+00:00', capture.callback_at
    assert _callback_proof(controller.snapshot,SimpleNamespace(started_at='2026-12-21T10:00:00+03:00'),capture), 'missing callback proof'


def refusal_check(controller,capture,result):
    assert capture.refusal_reason=='do_not_call', capture.refusal_reason
    assert capture.status=='refused'


def stock_check(controller,capture,result):
    assert capture.card['stock']=='нет', capture.card
    assert capture.card.get('enterprise') is None, 'generic хозяйство is not a named enterprise'
    assert not capture.refusal_reason, capture.refusal_reason
    assert not capture.card.get('offers'), capture.card
    assert capture.status=='complete', capture.issues


def knowledge_check(controller,capture,result):
    assert any(r.outcome=='succeeded' and r.result and r.result.get('rows') for r in capture.tool_receipts)
    assert any(ref.kind=='knowledge_fragment' for ref in capture.evidence)
    first=result['turns'][0]['answer'].casefold()
    assert 'согласов' in first and 'диспетчер' in first, first
    assert capture.card['requests'][0]['machine'].casefold()=='трактор', capture.card
    assert capture.card['requests'][0]['duration']==3, capture.card
    assert capture.status=='complete', capture.issues


def reservation_controller(model):
    blocks = equipment_blocks()
    blocks['dialogue'] = {'role':'Диспетчер сервисного центра', 'goal':'Помочь клиенту подобрать время визита',
                          'script':'Обсуди время визита и оформи бронирование только по просьбе клиента.'}
    blocks['schema'] = {'fields':[{'key':'slot','label':'время визита','type':'string'}]}
    common = dict(skill='service', kind='rest', secret_ref='demo', inputs=['slot'], params={'slot':'slot'},
                  success_status='ok')
    blocks['actions']['tools'] = [
        dict(common, id='availability', label='Проверить свободное время',
             description='Узнать, свободно ли указанное время для визита, без бронирования.', mode='read', method='GET',
             url='https://example.org/availability', result_paths={'status':'status','available':'available','slot':'slot'},
             consent_required=False, retry_policy='none', idempotency_header=None, conflict_policy='stop'),
        dict(common, id='reserve', label='записать вас на визит', description='Забронировать выбранное время визита.',
             mode='write', method='POST', url='https://example.org/reserve',
             result_paths={'status':'status','external_id':'id'}, consent_required=True,
             retry_policy='same_key', idempotency_header='Idempotency-Key', conflict_policy='reconfirm'),
    ]
    return make_controller(model, blocks, initial={'slot':'14:00'}, skills=['service'], mock_responses={
        'availability':{'outcome':'succeeded','result':{'status':'ok','available':'свободно','slot':'14:00'}},
        'reserve':{'outcome':'succeeded','external_id':'booking-demo-1'},
    })


def reservation_check(controller,capture,result):
    assert [turn['writes'] for turn in result['turns']]==[0,0,0,1], result['turns']
    reads = [r for r in capture.tool_receipts if r.mode=='read' and r.outcome=='succeeded']
    writes = [r for r in capture.tool_receipts if r.mode=='write' and r.outcome=='succeeded']
    assert len(reads)==1 and reads[0].result['available']=='свободно', reads
    assert len(writes)==1 and writes[0].external_id=='booking-demo-1' and writes[0].operation_key, writes
    intent = controller._intents[writes[0].tool_call_id]
    assert intent.consent_ref and intent.inputs=={'slot':'14:00'}, intent


def configured_service_controller(model):
    blocks = equipment_blocks()
    blocks['dialogue'] = {'role':'Диспетчер сервисной службы', 'goal':'Принимать заявки на обслуживание',
                          'script':'Уточняйте оборудование и срок обслуживания.'}
    blocks['schema']['fields'].insert(0, {'key':'priority','label':'Приоритет','type':'enum',
        'options':['плановое','срочное'],'ask_in_call':True,'required_for_completion':True})
    fields = blocks['schema']['fields'][1]['fields']
    fields[0]['label'] = 'Оборудование'
    fields[1].update(label='Длительность', confirmation='spoken', unit_aliases=['часов','часа'])
    common = dict(skill='external', kind='rest', secret_ref='service_test', success_status='ok')
    blocks['actions']['tools'] = [
        dict(common, id='service_read', label='Проверить состояние заявки',
             description='Проверить, есть ли ранее оформленная заявка на обслуживание.', mode='read', method='GET',
             inputs=[], params={}, url='https://example.invalid/service', result_paths={'status':'status'},
             consent_required=False, retry_policy='none', idempotency_header=None, conflict_policy='stop'),
        dict(common, id='reserve', label='оформить заявку на обслуживание',
             description='Создать заявку на обслуживание с согласованным приоритетом по просьбе клиента.',
             mode='write', method='POST', url='https://example.invalid/service', inputs=['priority'], params={'priority':'priority'},
             result_paths={'status':'status','external_id':'id'}, consent_required=True,
             retry_policy='same_key', idempotency_header='Idempotency-Key', conflict_policy='reconfirm'),
    ]
    return make_controller(model, blocks, knowledge=True, skills=['external'], mock_responses={'reserve':{'outcome':'succeeded'}})


def configured_service_check(controller,capture,result):
    assert capture.card['priority']=='плановое', capture.card
    rows = capture.card['requests']
    assert [r['machine'].casefold() for r in rows]==['трактор','комбайн'], rows
    assert [r['duration'] for r in rows]==[7,2], rows
    assert capture.status=='complete', capture.issues
    assert any(r.mode=='read' and r.outcome=='succeeded' for r in capture.tool_receipts)
    assert sum(r.mode=='write' and r.outcome=='succeeded' for r in capture.tool_receipts)==1


def text_correction_controller(model):
    blocks = equipment_blocks()
    blocks['dialogue'] = {'role':'Диспетчер оборудования','goal':'Собрать заявки на обслуживание',
                          'script':'Уточните оборудование по каждой позиции.'}
    fields = blocks['schema']['fields'][0]['fields']
    fields[0].update(question='Какое оборудование?', confirmation='none')
    del fields[1:]
    return make_controller(model,blocks)


def text_correction_check(controller,capture,result):
    assert [r['machine'].casefold() for r in capture.card['requests']]==['токарный станок','фрезерный станок'], capture.card
    assert capture.status=='complete', capture.issues


async def main(output):
    settings=Settings()
    async with httpx.AsyncClient() as client:
        model=ObservedModel(client,settings,Prompts(ROOT/'prompts'))
        cases=[]
        cases.append(await run_case(model,'natural multirow and addressed correction',make_controller(model,equipment_blocks()),[
            'А вы, простите, вообще по какому поводу звоните?',
            'Для ремонта нужен трактор на пять часов.',
            'Именно так, устраивает.',
            'Да, ещё одна заявка.',
            'Комбайн понадобится на два часа.',
            'Всё правильно, оставим так.',
            'На этом с оборудованием всё.',
            'Ошибся насчёт длительности первой позиции: семь часов.',
            'Угу, семь часов, именно так.',
            'Благодарю, можем завершить разговор.'
        ],multirow_check))
        cases.append(await run_case(model,'natural callback and unlisted assent',make_controller(model,equipment_blocks()),[
            'Мне неудобно говорить, давайте свяжемся завтра в 18:30.',
            'Отлично, мне это время вполне подходит.'
        ],callback_check))
        cases.append(await run_case(model,'paraphrased do-not-call',make_controller(model,build_agro_blocks()),[
            'Пожалуйста, исключите мой номер из всех ваших будущих обзвонов.'
        ],refusal_check))
        cases.append(await run_case(model,'natural negative stock without non-target refusal',make_controller(model,build_agro_blocks()),[
            'Мы хозяйство, но сейчас совсем пусто, нечего предложить к продаже.',
            'Других сведений пока нет, спасибо за звонок, можем закончить.'
        ],stock_check))
        cases.append(await run_case(model,'grounded answer then return to the business goal',make_controller(model,equipment_blocks(),knowledge=True),[
            'А расскажите, как у вас устроен регламент обслуживания?',
            'Хорошо, тогда запишите трактор на три часа.',
            'Да, столько времени вполне хватит.',
            'Других заявок сегодня нет.',
            'Спасибо, до свидания.'
        ],knowledge_check))
        cases.append(await run_case(model,'configurable REST availability and confirmed booking',reservation_controller(model),[
            'А на два часа дня у вас есть свободное окошко?',
            'Пока ничего не бронируйте, я ещё подумаю.',
            'Ладно, давайте тогда запишемся на это время.',
            'Согласен, мне подходит, оформляйте.'
        ],reservation_check))
        cases.append(await run_case(model,'user-configured schema, knowledge, two rows and write',configured_service_controller(model),[
            'Обслуживание плановое.', 'Подскажите, как у вас устроен регламент?',
            'Для ремонта нужен трактор на пять часов.', 'Именно так, устраивает.', 'Да, ещё одна заявка.',
            'Комбайн понадобится на два часа.', 'Всё правильно, оставим так.', 'На этом с оборудованием всё.',
            'Ошибся насчёт длительности первой позиции: семь часов.', 'Угу, семь часов, именно так.',
            'Забронируйте обслуживание, пожалуйста.', 'Согласен, оформляйте.', 'Благодарю, можем завершить разговор.'
        ],configured_service_check))
        cases.append(await run_case(model,'ASR transcript and addressed text correction',text_correction_controller(model),[
            'Трактор для ремонта.', 'Да, верно.', 'Фрезерный станок', 'На этом все.',
            'Исправьте оборудование первой позиции на токарный станок.', 'На этом все.'
        ],text_correction_check))
    report={'model':settings.llm_model,'cases':cases,'passed':all(c['passed'] for c in cases)}
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'passed':report['passed'],'cases':[{'name':c['name'],'passed':c['passed'],'error':c.get('error')} for c in cases]},ensure_ascii=False),flush=True)
    return 0 if report['passed'] else 1


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    raise SystemExit(asyncio.run(main(parser.parse_args().output)))
