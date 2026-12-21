import asyncio
import io
import unittest
import wave

import grpc
from yandex.cloud.ai.stt.v3 import stt_pb2 as stt

from app.config import Settings
from app.contracts import Component, ErrorCode, InputAudio, ModuleError, PCMInputChunk, StreamingSpeechRecognizer
from app.speechkit_stt import SpeechKitRecognizer


def result(text):
    return stt.AlternativeUpdate(alternatives=[stt.Alternative(text=text)])


class Rejected(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.PERMISSION_DENIED


class FakeCall:
    def __init__(self, *, reject=False):
        self.requests = []
        self.responses = asyncio.Queue()
        self.closed = False
        self.cancelled = False
        self.reject = reject

    def __aiter__(self):
        return self

    async def __anext__(self):
        event = await self.responses.get()
        if event is None:
            self.closed = True
            raise StopAsyncIteration
        return event

    async def write(self, request):
        if self.reject:
            raise Rejected()
        self.requests.append(request)
        if request.HasField("chunk"):
            self.responses.put_nowait(stt.StreamingResponse(partial=result("трактор")))
        await asyncio.sleep(0)

    async def done_writing(self):
        self.responses.put_nowait(stt.StreamingResponse(final=result("трактор для ремонта"),
            audio_cursors=stt.AudioCursors(final_index=0)))
        self.responses.put_nowait(stt.StreamingResponse(final_refinement=stt.FinalRefinement(
            final_index=0, normalized_text=result("Трактор для ремонта."))))
        self.responses.put_nowait(None)

    def done(self):
        return self.closed or self.cancelled

    def cancel(self):
        self.cancelled = True


class FakeStub:
    def __init__(self, **options):
        self.call = FakeCall(**options)
        self.metadata = None

    def RecognizeStreaming(self, *, metadata, timeout):
        self.metadata = metadata
        return self.call


def recognizer(stub):
    settings = Settings(stt_provider="speechkit", yc_speechkit_stt_api_key="fake-stt-key",
                        yc_speechkit_api_key="fake-tts-key", speechkit_stt_io_timeout=1)
    return SpeechKitRecognizer(settings, stub)


class SpeechKitSTTTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_contract_and_normalization(self):
        stub = FakeStub()
        provider = recognizer(stub)
        self.assertIsInstance(provider, StreamingSpeechRecognizer)
        stream = await provider.open_stream()
        try:
            partial = await stream.feed(PCMInputChunk(bytes(6400)))
            self.assertEqual(partial.text, "трактор")
            self.assertEqual((await stream.finish()).text, "Трактор для ремонта.")
        finally:
            await stream.close()
        self.assertEqual(stub.metadata, (("authorization", "Api-Key fake-stt-key"),))
        options = stub.call.requests[0].session_options
        self.assertEqual(options.recognition_model.model, "general")
        self.assertEqual(options.recognition_model.audio_format.raw_audio.sample_rate_hertz, 16000)
        self.assertEqual(list(options.recognition_model.language_restriction.language_code), ["ru-RU"])
        self.assertTrue(options.eou_classifier.HasField("external_classifier"))
        self.assertEqual([len(r.chunk.data) for r in stub.call.requests if r.HasField("chunk")], [3200, 3200])
        self.assertTrue(stub.call.requests[-1].HasField("eou"))

    async def test_wav_path_sends_linear_pcm(self):
        stub = FakeStub()
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(bytes(3200))
        transcript = await recognizer(stub).transcribe(InputAudio(buffer.getvalue()))
        self.assertEqual(transcript.text, "Трактор для ремонта.")
        self.assertEqual(stub.call.requests[1].chunk.data, bytes(3200))

    async def test_interruption_cancels_active_rpc(self):
        stub = FakeStub()
        stream = await recognizer(stub).open_stream()
        await stream.feed(PCMInputChunk(bytes(3200)))
        await stream.close()
        self.assertTrue(stub.call.cancelled)
        self.assertTrue(stream.reader.done())

    async def test_access_denied_is_provider_error_and_rpc_closes(self):
        stub = FakeStub(reject=True)
        with self.assertRaises(ModuleError) as error:
            await recognizer(stub).open_stream()
        self.assertEqual(error.exception.component, Component.STT)
        self.assertEqual(error.exception.code, ErrorCode.ACCESS_DENIED)
        self.assertTrue(stub.call.cancelled)
