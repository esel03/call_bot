import asyncio
import json
from datetime import datetime, UTC, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from integration.contracts import (CallScope, CampaignSnapshot, DialogueCapture,
    FieldAddress, FinalTranscript, EvidenceRef, Observation, SpeechResponse, PlaybackObservation)
from integration.extraction import DeepSeekExtractor, ExtractionUnavailable
from integration.postcall import CompletionCoordinator
from integration.postcall_models import ExtractionProposal, ExtractionChange


START = datetime(2026,12,21,10,0,tzinfo=UTC)
END = START + timedelta(minutes=2)


def fixture(attempt='demo'):
    scope=CallScope(owner_id='owner',manager_id='manager',campaign_id='campaign',snapshot_id='snap',
        attempt_id=attempt,mode='browser_test',session_id='session',base_card_version=2)
    blocks=dict(dialogue={},schema={'fields':[
        {'key':'requests','type':'array<object>','fields':[
            {'key':'service','type':'string'}, {'key':'qty','type':'number','label':'Количество',
                'confirmation':'spoken','required_for_completion':True}]}]},
        funnel={'stages':['new','ready'],'rules':[{'rule_id':'has','stage':'ready','when':{'op':'any_null','field':'requests.service'}}]},
        actions={},delivery={'timezone':'UTC','days':[1,2,3,4,5,6,7], 'window_start':'00:00', 'window_end':'23:59',
          'evening_start':'18:00','attempt_limit':3,'busy_minutes':1,'no_answer_minutes':1})
    snapshot=CampaignSnapshot(owner_id='owner',manager_id='manager',campaign_id='campaign',snapshot_id='snap',
        config_version=1,manager_version=1,profile={},blocks=blocks)
    address=FieldAddress(table_key='requests',item_id='a',field_key='qty')
    t1=FinalTranscript(scope=scope,turn_id='1',text='12',transcript_ref='t1')
    t2=FinalTranscript(scope=scope,turn_id='2',text='да',transcript_ref='t2')
    speech=SpeechResponse(scope=scope,response_id='r',turn_id='1',playback_epoch=1,question_id='q',
        state_version=1,text='Позиция 1: Количество 12, верно?')
    delivered=PlaybackObservation(scope=scope,response_id='r',playback_epoch=1,status='delivered',
        delivered_text=speech.text,evidence_ref='transport:r')
    refs=[EvidenceRef(evidence_id='quote',scope=scope,kind='transcript_quote',transcript_ref='t1',
                      turn_id='1',quote='12',start_char=0,end_char=2),
          EvidenceRef(evidence_id='delivery',scope=scope,kind='speech_delivery',response_id='r',
                      playback_epoch=1,evidence_ref='transport:r'),
          EvidenceRef(evidence_id='assent',scope=scope,kind='transcript_quote',transcript_ref='t2',
                      turn_id='2',quote='да',start_char=0,end_char=2)]
    observation=Observation(observation_id='obs',address=address,value=12,status='confirmed',
        turn_id='2',question_id='q',base_card_version=2,evidence_refs=[r.evidence_id for r in refs])
    initial={'requests':[{'item_id':'a','service':'repair','qty':5},{'item_id':'b','service':'visit','qty':7}]}
    capture=DialogueCapture(scope=scope,snapshot_id='snap',base_card_version=2,
        card={'requests':[{'item_id':'a','service':'repair','qty':12},{'item_id':'b','service':'visit','qty':7}]},
        evidence=refs,observations=[observation],transcripts=[t1,t2],speech=[speech],playback=[delivered],status='complete')
    return snapshot,scope,capture,initial,address


class Extractor:
    def __init__(self,address,error=None): self.address=address;self.error=error;self.calls=0
    async def extract(self,snapshot,packet,materials):
        self.calls+=1
        if self.error: raise self.error
        return ExtractionProposal(attempt_id=packet.attempt_id,snapshot_id=packet.snapshot_id,
            base_card_version=packet.base_card_version,changes=(ExtractionChange(address=self.address,
              operation='set',value=12,evidence_refs=('quote','delivery','assent')),))


class PostCallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.work=TemporaryDirectory();self.addCleanup(self.work.cleanup)
        self.snapshot,self.scope,self.capture,self.base,self.address=fixture()
        self.extractor=Extractor(self.address)
        self.coordinator=CompletionCoordinator(Path(self.work.name)/'test.sqlite',self.extractor,retry_delay=0)

    def enqueue(self, capture=None, technical_status='answered', **kwargs):
        voice=technical_status=='answered'
        return self.coordinator.accept_finish(self.snapshot,self.scope,(capture or self.capture) if voice else None,
            technical_status=technical_status,end_reason='test_end',started_at=START,ended_at=END,
            answered_at=START if voice else None,base_card=self.base,prior_stage='new',**kwargs)

    async def test_duplicate_and_correction_preserves_other_item(self):
        first=self.enqueue();self.assertEqual(first.outcome,'accepted')
        self.assertEqual(self.enqueue().outcome,'duplicate')
        result=await self.coordinator.process_one()
        self.assertEqual(result.card.fields['requests'][0]['qty'],12)
        self.assertEqual(result.card.fields['requests'][1]['qty'],7)
        self.assertEqual(result.axes.next_action,'complete')
        self.assertEqual(result.card.version,3)
        self.assertEqual(self.extractor.calls,1)
        self.assertIsNone(await self.coordinator.process_one())
        self.assertEqual(self.coordinator.result('demo',owner_id='owner',campaign_id='campaign'),result)
        self.assertIsNone(self.coordinator.result('demo',owner_id='foreign',campaign_id='campaign'))
        self.assertEqual(self.coordinator.materials('demo',owner_id='owner',campaign_id='campaign')['provenance']['requests/a/qty']['value'],12)

    async def test_concurrent_card_change_and_generation_lease(self):
        self.enqueue()
        changed={'requests':[{'item_id':'a','service':'repair','qty':9},{'item_id':'b','service':'visit','qty':8}]}
        self.coordinator.update_test_card('demo',owner_id='owner',campaign_id='campaign',expected_version=2,fields=changed)
        result=await self.coordinator.process_one()
        self.assertEqual(result.card.fields['requests'][0]['qty'],9)
        self.assertEqual(result.card.fields['requests'][1]['qty'],8)
        self.assertEqual(result.axes.next_action,'manager_review')

    async def test_busy_without_voice_preserves_stage_without_model(self):
        self.enqueue(technical_status='busy',retry_allowed=True)
        result=await self.coordinator.process_one()
        self.assertEqual(self.extractor.calls,0)
        self.assertEqual(result.axes.stage,'new')
        self.assertEqual(result.axes.technical_status,'busy')
        self.assertEqual(result.axes.refusal_status,'active')
        self.assertEqual(result.axes.next_action,'retry')
        self.assertEqual(result.next_plan.basis,'retry')

    async def test_extractor_failure_retries_then_review_and_verified_fact(self):
        self.extractor.error=ExtractionUnavailable('provider_timeout')
        self.enqueue()
        self.assertIsNone(await self.coordinator.process_one())
        self.assertIsNone(await self.coordinator.process_one())
        result=await self.coordinator.process_one()
        self.assertEqual(self.extractor.calls,3)
        self.assertEqual(result.card.fields['requests'][0]['qty'],12)
        self.assertEqual(result.axes.next_action,'manager_review')
        self.assertIn('provider_timeout',result.review.reasons)

    async def test_unheard_readback_cannot_confirm(self):
        unproved=self.capture.model_copy(update={'playback':[]})
        self.enqueue(capture=unproved)
        await self.coordinator.process_one();await self.coordinator.process_one()
        result=await self.coordinator.process_one()
        self.assertEqual(result.card.fields['requests'][0]['qty'],5)
        self.assertEqual(result.axes.next_action,'manager_review')

    async def test_lease_expiry_after_worker_failure(self):
        stamp=[1.0]
        self.coordinator.clock=lambda:stamp[0]
        self.enqueue()
        lost=self.coordinator._claim()
        self.assertEqual(lost['generation'],1)
        self.assertIsNone(await self.coordinator.process_one())
        stamp[0]+=46
        result=await self.coordinator.process_one()
        self.assertEqual(result.axes.next_action,'complete')
        self.assertEqual(self.coordinator.job_status('demo',owner_id='owner',campaign_id='campaign')['generation'],2)

    async def test_conflicting_finish_preserves_original(self):
        receipt=self.enqueue()
        changed=self.capture.model_copy(update={'issues':['changed']})
        self.assertEqual(self.enqueue(capture=changed).outcome,'conflict')
        result=await self.coordinator.process_one()
        self.assertEqual(result.finish_event_id,receipt.event_id)
        self.assertEqual(result.axes.next_action,'manager_review')
        self.assertIn('finish_conflict',result.review.reasons)

    async def test_provider_wire_and_denied_without_credentials(self):
        self.enqueue()
        with self.coordinator._connect() as db:
            row=db.execute('SELECT packet FROM callbot_finish').fetchone()
        from integration.postcall_models import AttemptFinished
        packet=AttemptFinished.model_validate_json(row[0])
        with self.assertRaisesRegex(ExtractionUnavailable,'deepseek_key_missing'):
            await DeepSeekExtractor().extract(self.snapshot,packet,self.capture)
        seen={}
        def exchange(conn,target,body,headers,deadline,control):
            seen.update(json.loads(body)); self.assertEqual(target,'/chat/completions')
            response=ExtractionProposal(attempt_id=packet.attempt_id,snapshot_id=packet.snapshot_id,base_card_version=2)
            return json.dumps({'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':response.model_dump_json()}}]}).encode()
        extractor=DeepSeekExtractor('http://127.0.0.1:8080', 'fake-key-abc',allow_context=True,exchange=exchange)
        proposal=await extractor.extract(self.snapshot,packet,self.capture)
        self.assertEqual(proposal.base_card_version,2)
        self.assertEqual(seen['model'],'deepseek-flash')
        self.assertNotIn('fake-key-abc',json.dumps(seen))

    async def test_real_controller_capture_to_second_circuit(self):
        from test_business_dialogue import example, Model
        from integration.dialogue import DialogueController
        scope,snapshot=example()
        controller=DialogueController(snapshot,scope,Model(),started_at=START.isoformat())
        await controller.on_delivery((await controller.start_call()).response_id)
        for phrase in ('трактор','5 часов','да','да','комбайн','2 часа','да','нет',
                       'Исправить длительность первой позиции на 7 часов','да','готово'):
            response=await controller.on_final(phrase)
            await controller.on_delivery(response.response_id)
        capture=await controller.finish()
        class EmptyExtractor:
            async def extract(self,snapshot,packet,materials):
                return ExtractionProposal(attempt_id=packet.attempt_id,snapshot_id=packet.snapshot_id,
                                          base_card_version=packet.base_card_version)
        coordinator=CompletionCoordinator(Path(self.work.name)/'controller.sqlite',EmptyExtractor(),retry_delay=0)
        coordinator.accept_finish(snapshot,scope,capture,technical_status='answered',end_reason='browser_finish',
                                  started_at=START,answered_at=START,ended_at=END,base_card={})
        result=await coordinator.process_one()
        self.assertEqual([x['duration'] for x in result.card.fields['requests']],[7,2])
        self.assertEqual(result.axes.next_action,'complete')

    async def test_real_controller_callback_offset_normalization_has_one_plan(self):
        from integration.dialogue import DialogueController
        from integration.postcall_models import CallbackCandidate
        from agrobot.agro_template import build_agro_blocks
        for busy, local, stage, basis in (
                (False,'2026-12-22T18:30:00+03:00','Б3','schedule_date'),
                (True,'2026-12-21T18:30:00+03:00','Б4','callback_evening')):
            with self.subTest(busy=busy):
                scope=CallScope(owner_id='owner',manager_id='manager',campaign_id='agro',snapshot_id='agro-snap',
                    attempt_id='busy' if busy else 'later',mode='browser_test',session_id='session')
                snapshot=CampaignSnapshot(owner_id='owner',manager_id='manager',campaign_id='agro',snapshot_id='agro-snap',
                    config_version=1,manager_version=1,profile={'skills':[]},blocks=build_agro_blocks())
                controller=DialogueController(snapshot,scope,started_at=START.isoformat())
                await controller.on_delivery((await controller.start_call()).response_id)
                for phrase in (('Я занят' if busy else 'позже'),local,'да'):
                    response=await controller.on_final(phrase)
                    await controller.on_delivery(response.response_id)
                capture=await controller.finish()
                self.assertIsNotNone(capture.callback_at)
                def exchange(conn,target,body,headers,deadline,control):
                    payload=json.loads(json.loads(body)['messages'][1]['content'])
                    callback=payload['callback_context']
                    self.assertEqual(callback,{'callback_at':capture.callback_at,'timezone':'Europe/Moscow',
                                              'evidence_refs':capture.callback_evidence_refs})
                    self.assertEqual(payload['busy_reported'],busy)
                    proposal=ExtractionProposal(attempt_id=scope.attempt_id,snapshot_id=scope.snapshot_id,base_card_version=0,
                        callback_candidate=CallbackCandidate(callback_at=local,timezone='UTC+03:00',
                            evidence_refs=tuple(capture.callback_evidence_refs)),
                        changes=tuple(ExtractionChange(address=o.address,operation='set',value=o.value,
                            evidence_refs=tuple(o.evidence_refs)) for o in capture.observations if o.status=='confirmed'))
                    return json.dumps({'choices':[{'finish_reason':'stop','message':{
                        'role':'assistant','content':proposal.model_dump_json()}}]}).encode()
                extractor=DeepSeekExtractor('http://127.0.0.1:8080','fake-key',allow_context=True,exchange=exchange)
                coordinator=CompletionCoordinator(Path(self.work.name)/f'callback-{busy}.sqlite',extractor,retry_delay=0)
                arguments=dict(technical_status='answered',end_reason='browser_finish',started_at=START,answered_at=START,
                               ended_at=END,base_card={})
                coordinator.accept_finish(snapshot,scope,capture,**arguments)
                result=await coordinator.process_one()
                self.assertEqual(result.axes.stage,stage)
                self.assertEqual(result.axes.next_action,basis)
                self.assertEqual(result.next_plan.due_at,capture.callback_at)
                self.assertEqual(coordinator.accept_finish(snapshot,scope,capture,**arguments).outcome,'duplicate')
                self.assertIsNone(await coordinator.process_one())

    async def test_changed_callback_in_proposal_never_schedules(self):
        from integration.dialogue import DialogueController
        from integration.postcall_models import CallbackCandidate
        from agrobot.agro_template import build_agro_blocks
        scope=CallScope(owner_id='owner',manager_id='manager',campaign_id='agro',snapshot_id='agro-snap',
            attempt_id='later',mode='browser_test',session_id='session')
        snapshot=CampaignSnapshot(owner_id='owner',manager_id='manager',campaign_id='agro',snapshot_id='agro-snap',
            config_version=1,manager_version=1,profile={'skills':[]},blocks=build_agro_blocks())
        controller=DialogueController(snapshot,scope,started_at=START.isoformat())
        await controller.on_delivery((await controller.start_call()).response_id)
        for phrase in ('позже','2026-12-22T18:30:00+03:00','да'):
            response=await controller.on_final(phrase)
            await controller.on_delivery(response.response_id)
        capture=await controller.finish()
        class Mismatch:
            async def extract(self,snapshot,packet,materials):
                return ExtractionProposal(attempt_id=packet.attempt_id,snapshot_id=packet.snapshot_id,base_card_version=0,
                    callback_candidate=CallbackCandidate(callback_at='2026-12-23T18:30:00+03:00',timezone='Europe/Moscow',
                        evidence_refs=tuple(materials.callback_evidence_refs)))
        coordinator=CompletionCoordinator(Path(self.work.name)/'changed-callback.sqlite',Mismatch(),retry_delay=0)
        coordinator.accept_finish(snapshot,scope,capture,technical_status='answered',end_reason='browser_finish',
            started_at=START,answered_at=START,ended_at=END,base_card={})
        result=await coordinator.process_one()
        self.assertEqual(result.axes.next_action,'manager_review')
        self.assertIsNone(result.next_plan)
        self.assertIn('extraction_unconfirmed_callback',result.review.reasons)
