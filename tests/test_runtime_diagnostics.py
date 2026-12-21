"""Health probes and owner-scoped durable diagnostics are read-only."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from app.config import Settings
from app.contracts import PCMOutputChunk, Transcript
from integration.runtime import IntegrationRuntime


class TTS:
    async def stream(self, request):
        yield PCMOutputChunk(bytes(960))


class SpeechKitSTT:
    def __init__(self):
        self.closed = False

    async def open_stream(self):
        return self

    async def feed(self, chunk):
        return Transcript(text="")

    async def finish(self):
        return Transcript(text="")

    async def close(self):
        self.closed = True


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_probe_contract_reports_partial_provider_failure(self):
        with TemporaryDirectory() as work, patch.dict(os.environ, {
            'CALL_BOT_MODE': 'observation', 'CALL_BOT_TEST_DB': str(Path(work) / 'test.sqlite'),
            'CALL_BOT_SEED_AGRO': 'false', 'CALL_BOT_ADMIN_HOSTS': '', 'CALL_BOT_ADMIN_PASSWORD': '',
            'DEEPSEEK_API_KEY': '', 'DEEPSEEK_ALLOW_CONTEXT': 'false',
        }):
            settings = Settings(llm_api_url='http://llm.invalid/v1', stt_api_url='http://asr.invalid/v1')
            runtime = IntegrationRuntime(Path(work) / 'live.sqlite', SimpleNamespace(tts=TTS()), settings, None)
            seen = []

            def probe(request):
                seen.append(str(request.url))
                if request.url.host == 'asr.invalid':
                    raise httpx.ConnectError('private details', request=request)
                return httpx.Response(200, json={'status': 'ok'})

            client = httpx.AsyncClient(transport=httpx.MockTransport(probe))
            with patch('integration.runtime.httpx.AsyncClient', return_value=client):
                report = await runtime.diagnostics()
            self.assertEqual(set(seen), {'http://llm.invalid/health', 'http://asr.invalid/health'})
            self.assertEqual(report['voice']['llm']['state'], 'ready')
            self.assertEqual(report['voice']['asr']['state'], 'unavailable')
            self.assertEqual(report['voice']['tts']['state'], 'ready')
            self.assertFalse(report['queue']['dialer'])
            self.assertEqual(report['post_call']['stalled_test'], 0)
            self.assertEqual(report['actions']['unknown'], 0)
            self.assertNotIn('private details', str(report))
            self.assertNotIn('llm.invalid', str(report))

    async def test_speechkit_health_checks_the_selected_provider(self):
        with TemporaryDirectory() as work, patch.dict(os.environ, {
            'CALL_BOT_MODE': 'observation', 'CALL_BOT_TEST_DB': str(Path(work) / 'test.sqlite'),
            'CALL_BOT_SEED_AGRO': 'false', 'DEEPSEEK_API_KEY': '', 'DEEPSEEK_ALLOW_CONTEXT': 'false',
        }):
            settings = Settings(stt_provider='speechkit', llm_api_url='http://llm.invalid/v1',
                                stt_api_url='http://qwen.invalid/v1')
            stt = SpeechKitSTT()
            runtime = IntegrationRuntime(Path(work) / 'live.sqlite', SimpleNamespace(tts=TTS(), stt=stt), settings, None)
            seen = []

            def probe(request):
                seen.append(request.url.host)
                return httpx.Response(200, json={'status': 'ok'})

            client = httpx.AsyncClient(transport=httpx.MockTransport(probe))
            with patch('integration.runtime.httpx.AsyncClient', return_value=client):
                report = await runtime.diagnostics()
            self.assertEqual(seen, ['llm.invalid'])
            self.assertEqual(report['voice']['asr']['provider'], 'speechkit')
            self.assertEqual(report['voice']['asr']['model'], 'general')
            self.assertEqual(report['voice']['asr']['state'], 'ready')
            self.assertTrue(stt.closed)

    def test_integrated_model_is_pinned_before_storage_write(self):
        with TemporaryDirectory() as work:
            path = Path(work) / 'untouched.sqlite'
            with self.assertRaisesRegex(ValueError, 'GigaChat4'):
                IntegrationRuntime(path, None, Settings(llm_model='other'), None)
            self.assertFalse(path.exists())
