"""Streaming SpeechKit v3 behind the existing mono PCM16/16 kHz STT contract."""
import asyncio
import io
import wave

import grpc
from yandex.cloud.ai.stt.v3 import stt_pb2 as stt

from app.config import Settings
from app.contracts import Component, ErrorCode, InputAudio, ModuleError, PCMInputChunk, Transcript
from app.speechkit_tts import grpc_error_code

SPEECHKIT_STT_ADDRESS = "stt.api.cloud.yandex.net:443"
CHUNK_BYTES = 3200  # 100 ms of the existing 16 kHz PCM contract.


class SpeechKitRecognitionStream:
    def __init__(self, call, io_timeout: float):
        self.call = call
        self.timeout = io_timeout
        self.finals: dict[int, str] = {}
        self.refinements: dict[int, str] = {}
        self.partial = ""
        self.audio_sent = False
        self.finished = False
        self.reader = asyncio.create_task(self._receive())

    async def _receive(self):
        try:
            async for response in self.call:
                event = response.WhichOneof("Event")
                if event == "partial":
                    alternatives = response.partial.alternatives
                    self.partial = alternatives[0].text if alternatives else ""
                elif event == "final":
                    alternatives = response.final.alternatives
                    if alternatives:
                        self.finals[response.audio_cursors.final_index] = alternatives[0].text
                    self.partial = ""
                elif event == "final_refinement":
                    refinement = response.final_refinement
                    alternatives = refinement.normalized_text.alternatives
                    if alternatives and alternatives[0].text.strip():
                        self.refinements[refinement.final_index] = alternatives[0].text
        except grpc.RpcError as error:
            raise ModuleError(Component.STT, grpc_error_code(error.code())) from None

    def _transcript(self, *, final: bool) -> Transcript:
        parts = [self.refinements.get(index, self.finals.get(index, ""))
                 for index in sorted(self.finals.keys() | self.refinements.keys())]
        if not final:
            parts.append(self.partial)
        return Transcript(text=" ".join(part.strip() for part in parts if part.strip()))

    async def _send(self, message):
        if self.reader.done():
            self.reader.result()
            raise ModuleError(Component.STT, ErrorCode.UNAVAILABLE)
        try:
            await asyncio.wait_for(self.call.write(message), self.timeout)
        except TimeoutError:
            raise ModuleError(Component.STT, ErrorCode.TIMEOUT) from None
        except grpc.RpcError as error:
            raise ModuleError(Component.STT, grpc_error_code(error.code())) from None
        except asyncio.InvalidStateError:
            if self.reader.done():
                self.reader.result()
            raise ModuleError(Component.STT, ErrorCode.UNAVAILABLE) from None

    async def feed(self, chunk: PCMInputChunk) -> Transcript:
        for offset in range(0, len(chunk.data), CHUNK_BYTES):
            await self._send(stt.StreamingRequest(chunk=stt.AudioChunk(
                data=chunk.data[offset:offset + CHUNK_BYTES],
            )))
        self.audio_sent = True
        return self._transcript(final=False)

    async def finish(self) -> Transcript:
        if self.finished:
            return self._transcript(final=True)
        try:
            # The existing Silero VAD owns utterance boundaries. Ask SpeechKit
            # to finalize exactly the captured turn, including any last chunk.
            if self.audio_sent:
                await self._send(stt.StreamingRequest(eou=stt.Eou()))
            await asyncio.wait_for(self.call.done_writing(), self.timeout)
            await asyncio.wait_for(asyncio.shield(self.reader), self.timeout)
            self.finished = True
            return self._transcript(final=True)
        except TimeoutError:
            raise ModuleError(Component.STT, ErrorCode.TIMEOUT) from None
        except grpc.RpcError as error:
            raise ModuleError(Component.STT, grpc_error_code(error.code())) from None
        except asyncio.InvalidStateError:
            if self.reader.done():
                self.reader.result()
            raise ModuleError(Component.STT, ErrorCode.UNAVAILABLE) from None

    async def close(self):
        if not self.call.done():
            self.call.cancel()
        if not self.reader.done():
            self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)


class SpeechKitRecognizer:
    def __init__(self, settings: Settings, stub):
        self.settings = settings
        self.stub = stub
        self.api_key = settings.yc_speechkit_stt_api_key or settings.yc_speechkit_api_key
        if self.api_key is None or not self.api_key.get_secret_value().strip():
            raise ValueError("SpeechKit STT requires YC_SPEECHKIT_STT_API_KEY")

    def _options(self):
        return stt.StreamingOptions(
            recognition_model=stt.RecognitionModelOptions(
                model=self.settings.speechkit_stt_model,
                audio_format=stt.AudioFormatOptions(raw_audio=stt.RawAudio(
                    audio_encoding=stt.RawAudio.LINEAR16_PCM,
                    sample_rate_hertz=16000,
                    audio_channel_count=1,
                )),
                language_restriction=stt.LanguageRestrictionOptions(
                    restriction_type=stt.LanguageRestrictionOptions.WHITELIST,
                    language_code=[self.settings.speechkit_stt_language],
                ),
                text_normalization=stt.TextNormalizationOptions(
                    text_normalization=stt.TextNormalizationOptions.TEXT_NORMALIZATION_ENABLED,
                    profanity_filter=False,
                    literature_text=False,
                ),
                audio_processing_type=stt.RecognitionModelOptions.REAL_TIME,
            ),
            eou_classifier=stt.EouClassifierOptions(external_classifier=stt.ExternalEouClassifier()),
        )

    async def open_stream(self) -> SpeechKitRecognitionStream:
        try:
            call = self.stub.RecognizeStreaming(
                metadata=(("authorization", f"Api-Key {self.api_key.get_secret_value()}"),),
                timeout=self.settings.speechkit_stt_timeout,
            )
        except grpc.RpcError as error:
            raise ModuleError(Component.STT, grpc_error_code(error.code())) from None
        stream = SpeechKitRecognitionStream(call, self.settings.speechkit_stt_io_timeout)
        try:
            await stream._send(stt.StreamingRequest(session_options=self._options()))
            return stream
        except BaseException:
            await stream.close()
            raise

    async def transcribe(self, audio: InputAudio) -> Transcript:
        stream = await self.open_stream()
        try:
            with wave.open(io.BytesIO(audio.data), "rb") as wav:
                while data := wav.readframes(CHUNK_BYTES // 2):
                    await stream.feed(PCMInputChunk(data))
            return await stream.finish()
        finally:
            await stream.close()
