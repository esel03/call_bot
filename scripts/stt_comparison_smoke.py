"""Compare STT providers on the same authorized synthetic telephone corpus."""
import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median
import sys
from time import perf_counter

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.bootstrap import build_detector_factory, build_services
from app.config import Settings
from app.contracts import PCMInputChunk
from app.conversation import ASR_BATCH_BYTES
from sip_table_smoke import FIXTURES, recognize_fixture
from sip_vad_replay_smoke import extract, load_fixture


def words(text):
    return re.findall(r'\w+', text.casefold().replace('ё', 'е'))


def edits(expected, actual):
    row = list(range(len(actual) + 1))
    for i, wanted in enumerate(expected, 1):
        next_row = [i]
        for j, observed in enumerate(actual, 1):
            next_row.append(min(row[j] + 1, next_row[-1] + 1, row[j - 1] + (wanted != observed)))
        row = next_row
    return row[-1]


async def recognize_capture(provider, audio):
    stream = await provider.open_stream()
    try:
        for offset in range(0, len(audio), ASR_BATCH_BYTES):
            await stream.feed(PCMInputChunk(audio[offset:offset + ASR_BATCH_BYTES]))
        started = perf_counter()
        result = await stream.finish()
        return {'asr': result.text, 'finalization_ms': round((perf_counter() - started) * 1000)}
    finally:
        await stream.close()


async def compare(args):
    prefix, references, _ = FIXTURES['+12025550180']
    raw = [(reference, (args.fixtures / f'{prefix}-{index}.sln16').read_bytes())
           for index, reference in enumerate(references, 1)]
    settings = Settings()
    if args.sip_pcm:
        pcm = args.sip_pcm.read_bytes()
    else:
        pcm, _ = load_fixture(args.db, '32f06903a3db4e758c584c9e15d230d6')
    captured = extract(pcm, settings)
    if len(captured) != 4:
        raise ValueError(f'Expected four utterances from the authorized SIP recording, got {len(captured)}')
    report = {'sources': ['G.711 8 kHz round-trip plus deployed Silero VAD', 'authorized synthetic SIP capture'],
              'sip_pcm_sha256': sha256(pcm).hexdigest(), 'vad_end_silence_ms': settings.vad_end_silence_ms,
              'providers': {}}
    async with httpx.AsyncClient() as client:
        for name in ('qwen', 'speechkit'):
            current = settings.model_copy(update={'stt_provider': name})
            checks = []
            async with build_services(client, current) as services:
                for source in ('g711', 'sip_capture'):
                    samples = raw if source == 'g711' else [(references[i], segment[2]) for i, segment in enumerate(captured)]
                    for index, (reference, audio) in enumerate(samples, 1):
                        started = perf_counter()
                        if source == 'g711':
                            result = await recognize_fixture(audio, services.stt, build_detector_factory(current)())
                        else:
                            result = await recognize_capture(services.stt, audio)
                        elapsed = round((perf_counter() - started) * 1000)
                        expected, observed = words(reference), words(result['asr'])
                        check = {'source': source, 'utterance': index, 'reference': reference,
                                 **result, 'word_errors': edits(expected, observed),
                                 'reference_words': len(expected), 'elapsed_ms': elapsed}
                        checks.append(check)
                        print(json.dumps({'provider': name, **check}, ensure_ascii=False), flush=True)
            report['providers'][name] = {'model': current.active_stt_model, 'checks': checks,
                'utterances': len(checks), 'exact': sum(c['word_errors'] == 0 for c in checks),
                'word_error_rate': round(sum(c['word_errors'] for c in checks) / sum(c['reference_words'] for c in checks), 4),
                'median_elapsed_ms': round(median(c['elapsed_ms'] for c in checks)),
                'median_finalization_ms_sip': round(median(c['finalization_ms'] for c in checks if c['source'] == 'sip_capture'))}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({name: {k: v for k, v in data.items() if k != 'checks'}
                      for name, data in report['providers'].items()}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--db', type=Path, default=Path('/state/live.sqlite'))
    parser.add_argument('--sip-pcm', type=Path, help='Authorized synthetic capture exported by load_fixture')
    parser.add_argument('--output', type=Path, required=True)
    asyncio.run(compare(parser.parse_args()))
