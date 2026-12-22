#!/usr/bin/env python3
"""Probe selected real providers without printing secrets, text or raw payloads.

Run inside the integrated app container with its existing environment. This
measures provider RPC milestones; it does not measure microphone-to-speaker
latency, endpoint detection, network playback, or barge-in.
"""
import argparse
import asyncio
from contextlib import aclosing
import json
from pathlib import Path
import sys
from time import perf_counter
import wave

# Also usable directly from the source checkout or a read-only mount.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
from app.bootstrap import build_services
from app.config import Settings
from app.contracts import AnswerRequest, InputAudio, ModuleError, PCMInputChunk, Page, Question, SpeechRequest


def ms(start):
    return round((perf_counter() - start) * 1000, 2)


def fixture_context():
    field = {'key': 'duration', 'label': 'длительность', 'type': 'number', 'unit': 'ч', 'ask_in_call': True}
    address = {'table_key': None, 'item_id': None, 'field_key': field['key']}
    return {'dialogue': {'role': 'Диспетчер', 'goal': 'Уточнить длительность обслуживания', 'script': 'Один вопрос'},
            'schema': {'fields': [field]}, 'card': {'duration': None},
            'current_question': {'question_id': 'sample', 'kind': 'field', 'address': address,
                                 'text': 'Уточните длительность обслуживания в часах?'},
            'supported_actions': [], 'history': [], 'started_at': '2026-01-01T10:00:00+00:00', 'timezone': 'UTC'}


async def llm_interpret(services):
    text = 'Это будет пять часов.'
    start = perf_counter()
    result = await services.dialogue.llm.interpret(fixture_context(), text, ('answer', 'unknown', 'clarify'))
    if result.action != 'answer' or not result.quote or result.quote not in text:
        raise ValueError('Selected model did not return a valid literal answer')
    return {'total_ms': ms(start), 'literal_valid': True, 'action': result.action}


async def llm_correction(services):
    from agrobot.agro_template import build_agro_blocks
    from integration.contracts import CallScope, CampaignSnapshot, FieldAddress
    from integration.dialogue import DialogueController

    scope = CallScope(owner_id='smoke', manager_id='m', campaign_id='c', snapshot_id='snapshot',
                      attempt_id='test', session_id='session', mode='browser_test',
                      config_version=1, manager_version=1)
    snapshot = CampaignSnapshot(owner_id='smoke', manager_id='m', campaign_id='c', snapshot_id='snapshot',
                                config_version=1, manager_version=1, profile={'skills': ['prices']},
                                blocks=build_agro_blocks())
    base = {'enterprise': 'Тестовое хозяйство', 'stock': 'есть', 'offers': [
        {'item_id': 'wheat', 'product': 'пшеница', 'volume': 10, 'price': 15000,
         'vat': 'включён', 'quality': '3 класс', 'shipment': 'самовывоз'},
        {'item_id': 'barley', 'product': 'ячмень', 'volume': 20, 'price': 12000,
         'vat': 'без НДС', 'quality': '2 класс', 'shipment': 'доставка'}]}
    controller = DialogueController(snapshot, scope, services.dialogue.llm, initial_card=base)
    await controller.on_delivery((await controller.start_call()).response_id)
    await controller.on_delivery((await controller.on_final('нет')).response_id)
    text = 'Исправьте цену первой позиции на 16000 рублей за тонну'
    expected = FieldAddress(table_key='offers', item_id='wheat', field_key='price')
    start = perf_counter()
    model = await services.dialogue.llm.interpret(controller._context(), text, ('correct', 'clarify', 'unknown'))
    provider_ms = ms(start)
    model_valid = (model.action == 'correct' and model.address == expected and model.quote in text
                   and '16000' in model.quote)
    start = perf_counter()
    response = await controller.on_final(text)
    controller_ms = ms(start)
    if controller.card['offers'][0]['price'] != 15000 or '16000' not in response.text:
        raise ValueError('Correction was not pending with a spoken readback')
    await controller.on_delivery(response.response_id)
    await controller.on_final('да')
    capture = await controller.finish()
    corrected = capture.card['offers'][0]['price'] == 16000 and capture.card['offers'][1] == base['offers'][1]
    if not corrected or not model_valid:
        raise ValueError('Correction failed or provider proposed an invalid address')
    return {'model_ms': provider_ms, 'model_action': model.action, 'verified_address': True,
            'controller_ms': controller_ms, 'confirmed_value': 16000, 'second_row_untouched': True}


async def llm_stream(services):
    request = AnswerRequest(question=Question(text='Как называется столица России?'), history=(),
                            pages=(Page(id=1, title='Россия', url='https://ru.wikipedia.org/wiki/Россия',
                                        excerpt='Столица Российской Федерации — Москва.'),))
    start, first, count = perf_counter(), None, 0
    async with aclosing(services.dialogue.llm.stream_answer(request)) as answers:
        async for part in answers:
            if not part.text or part.source_ids != (1,):
                raise ValueError('Invalid grounded streaming fragment')
            if first is None:
                first = ms(start)
            count += 1
    if count == 0:
        raise ValueError('No streaming answer')
    return {'first_fragment_ms': first, 'total_ms': ms(start), 'fragments': count}


async def tts(services):
    start, first, size = perf_counter(), None, 0
    async with aclosing(services.tts.stream(SpeechRequest(text='Здравствуйте. Уточните, пожалуйста, длительность обслуживания.'))) as output:
        async for chunk in output:
            if first is None:
                first = ms(start)
            size += len(chunk.data)
    if not size:
        raise ValueError('Synthesizer emitted no audio')
    return {'first_pcm_ms': first, 'total_ms': ms(start), 'pcm_bytes': size,
            'pcm_duration_ms': round(size / (24000 * 2) * 1000, 2)}


def read_wav(path):
    payload = InputAudio(path.read_bytes())
    with wave.open(str(path), 'rb') as audio:
        pcm = audio.readframes(audio.getnframes())
    return payload, pcm


async def stt(services, fixture):
    payload, pcm = read_wav(fixture)
    start = perf_counter()
    recognized = await services.stt.transcribe(payload)
    batch_ms = ms(start)
    if not recognized.text:
        raise ValueError('Recognition returned an empty transcript')
    start, first_partial, feed_timings = perf_counter(), None, []
    opened = await services.stt.open_stream()
    open_ms = ms(start)
    try:
        for offset in range(0, len(pcm), 16000):
            feed_started = perf_counter()
            partial = await opened.feed(PCMInputChunk(pcm[offset:offset + 16000]))
            feed_timings.append(ms(feed_started))
            if partial.text and first_partial is None:
                first_partial = ms(start)
        last = perf_counter()
        final = await opened.finish()
        final_ms = ms(last)
    finally:
        await opened.close()
    if not final.text:
        raise ValueError('Stream recognition returned an empty transcript')
    return {'input_audio_ms': round(len(pcm) / 32, 2), 'batch_ms': batch_ms, 'stream_open_ms': open_ms,
            'first_partial_rpc_ms': first_partial, 'stream_feed_rpc_ms': feed_timings,
            'stream_finish_ms': final_ms, 'stream_total_rpc_ms': ms(start),
            'batch_chars': len(recognized.text), 'stream_chars': len(final.text)}


async def probe(args):
    settings = Settings()
    report = {'kind': 'provider_rpc_smoke', 'model': settings.llm_model,
              'tts_provider': settings.tts_provider, 'measurements': {}}
    statuses = []
    async with httpx.AsyncClient() as client:
        async with build_services(client, settings) as services:
            calls = {'llm_interpret': lambda: llm_interpret(services), 'llm_stream': lambda: llm_stream(services),
                     'tts': lambda: tts(services), 'stt': lambda: stt(services, args.wav),
                     'llm_correction': lambda: llm_correction(services)}
            for name in args.only or calls:
                entries = []
                for _ in range(args.repeat):
                    try:
                        result = await asyncio.wait_for(calls[name](), timeout=args.timeout)
                    except ModuleError as error:
                        result = {'status': 'failed', 'component': error.component.value, 'code': error.code.value}
                    except Exception as error:
                        # Provider errors may embed URLs, keys and request bodies.
                        result = {'status': 'failed', 'error_type': type(error).__name__}
                    else:
                        result['status'] = 'ok'
                    statuses.append(result['status'])
                    entries.append(result)
                report['measurements'][name] = entries
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(any(status != 'ok' for status in statuses))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wav', type=Path, default=ROOT / 'agro_tests' / 'correction_16000.wav', help='mono PCM16LE/16kHz WAV fixture')
    parser.add_argument('--only', action='append', choices=('llm_interpret', 'llm_stream', 'tts', 'stt', 'llm_correction'))
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--timeout', type=float, default=90)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 30 or args.timeout <= 0:
        parser.error('repeat must be in [1,30] and timeout must be positive')
    try:
        return asyncio.run(probe(args))
    except Exception as error:
        print(json.dumps({'status': 'failed', 'stage': 'provider_bootstrap', 'error_type': type(error).__name__}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
