#!/usr/bin/env python3
"""Synthetic, closed conversation → real DeepSeek → durable Post-Call result.

Run inside the application environment with DEEPSEEK_API_KEY, optional
DEEPSEEK_BASE_URL and DEEPSEEK_ALLOW_CONTEXT=true. Never prints raw model
output, conversation content, URLs, credentials or provider error messages.
"""
import argparse
import asyncio
import json
from datetime import datetime, UTC, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from integration.contracts import CallScope, CampaignSnapshot, FieldAddress, SemanticProposal
from integration.dialogue import DialogueController
from integration.extraction import DeepSeekExtractor, MODEL
from integration.postcall import CompletionCoordinator


class SyntheticCorrection:
    """The Real-Time input is a deterministic fixture, not a provider probe."""
    async def interpret(self, context, text, allowed_effects):
        if 'Исправить' in text:
            if 'offers' in context['card']:
                address=FieldAddress(table_key='offers',item_id=context['card']['offers'][0]['item_id'],field_key='price')
                return SemanticProposal(action='correct',quote='16000 рублей за тонну',address=address)
            address=FieldAddress(table_key='requests',item_id=context['card']['requests'][0]['item_id'],field_key='duration')
            return SemanticProposal(action='correct',quote='7 часов',address=address)
        return SemanticProposal(action='unknown')


async def smoke(profile):
    start = datetime.now(UTC)
    scope = CallScope(owner_id='smoke-owner',manager_id='smoke-manager',campaign_id='smoke-campaign',
        snapshot_id='smoke-snapshot',attempt_id='smoke-attempt',session_id='smoke-session',mode='browser_test')
    blocks = {
        'dialogue': {'role':'Диспетчер','goal':'Запросы на обслуживание','script':'Уточнить оборудование'},
        'schema': {'fields':[{'key':'requests','type':'array<object>','fields':[
            {'key':'machine','type':'string','label':'оборудование','ask_in_call':True,'required_for_completion':True},
            {'key':'duration','type':'number','label':'длительность','unit':'ч','unit_aliases':['часа','часов'],
              'ask_in_call':True,'required_for_completion':True}]}]},
        'funnel': {'stages':['new','review'],'rules':[{'rule_id':'missing','stage':'review',
                                    'when':{'field':'requests.duration','op':'any_null'}}]},
        'actions': {'tools':[]}, 'delivery':{'timezone':'UTC'},
    }
    base={}
    phrases=('трактор','5 часов','да','да','комбайн','2 часа','да','нет',
             'Исправить длительность первой позиции на 7 часов','да','готово')
    table,value_key,expected_values='requests','duration',[7,2]
    if profile=='agro':
        from agrobot.agro_template import build_agro_blocks
        blocks=build_agro_blocks()
        base={'enterprise':'Синтетическое хозяйство'}
        phrases=('есть','пшеница','40 тонн','да','15000 рублей за тонну','да','включён','да','3 класс','самовывоз','да',
                 'ячмень','12 тонн','да','12500 рублей за тонну','да','без НДС','да','фуражный','доставка','нет',
                 'Исправить цену за единицу первой позиции на 16000 рублей за тонну','да','готово')
        table,value_key,expected_values='offers','price',[16000,12500]
    snapshot=CampaignSnapshot(owner_id=scope.owner_id,manager_id=scope.manager_id,campaign_id=scope.campaign_id,
        snapshot_id=scope.snapshot_id,config_version=1,manager_version=1,profile={'skills':[]},blocks=blocks)
    controller=DialogueController(snapshot,scope,SyntheticCorrection(),started_at=start.isoformat(),initial_card=base)
    await controller.on_delivery((await controller.start_call()).response_id)
    for phrase in phrases:
        response=await controller.on_final(phrase)
        await controller.on_delivery(response.response_id)
    capture=await controller.finish()
    extractor=DeepSeekExtractor.from_env()
    if not extractor.configured:
        return {'model':MODEL,'profile':profile,'configured':False,'provider_valid':False},1
    with TemporaryDirectory(prefix='callbot-deepseek-') as tmp:
        service=CompletionCoordinator(Path(tmp)/'smoke.sqlite',extractor,max_attempts=1,
            lease_seconds=extractor.timeout_seconds+15,retry_delay=0)
        kwargs=dict(technical_status='answered',end_reason='browser_finish',started_at=start,answered_at=start,
                    ended_at=start+timedelta(seconds=30),base_card=base)
        receipt=service.accept_finish(snapshot,scope,capture,**kwargs)
        duplicate=service.accept_finish(snapshot,scope,capture,**kwargs)
        elapsed=perf_counter()
        result=await service.process_one()
        elapsed=round((perf_counter()-elapsed)*1000)
        job=service.job_status(scope.attempt_id,owner_id=scope.owner_id,campaign_id=scope.campaign_id)
        material=service.materials(scope.attempt_id,owner_id=scope.owner_id,campaign_id=scope.campaign_id)
        proposal=material.get('proposal') if material else None
        expected=False
        rows=0
        if result is not None:
            fields=result.card.fields.get(table,[])
            rows=len(fields)
            expected=[i.get(value_key) for i in fields]==expected_values
        ok=bool(proposal is not None and job['state']=='done' and job['last_error'] is None
                and expected and duplicate.outcome=='duplicate' and receipt.event_id==duplicate.event_id)
        evidence={'model':MODEL,'profile':profile,'configured':True,'provider_valid':proposal is not None,
            'job_state':job['state'],'error_code':job['last_error'],'provider_attempts':job['attempts'],
            'elapsed_ms':elapsed,'proposal_changes':len(proposal['changes']) if proposal else 0,
            'proposal_issues':len(proposal['issues']) if proposal else 0,
            'verified_fields':len(material.get('provenance') or {}),'rows':rows,'addressed_correction_preserved':expected,
            'single_finish':duplicate.outcome=='duplicate','result_action':result.axes.next_action if result else None}
        return evidence,0 if ok else 1


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile',choices=('generic','agro'),default='generic')
    args=parser.parse_args()
    summary,status=asyncio.run(smoke(args.profile))
    print(json.dumps(summary,ensure_ascii=False,sort_keys=True))
    raise SystemExit(status)
