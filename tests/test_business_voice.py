import asyncio
import unittest

import numpy as np

from app.config import Settings
from app.contracts import (
    PCMInputChunk, PCMOutputChunk, PlaybackDoneEvent, SegmentPlayedEvent,
    SegmentEndEvent, TextQuestionEvent, Transcript, TurnCancelledEvent, TurnDoneEvent,
)
from app.session import Services
from app.turn_detector import AcousticTurnDetector
from agrobot.audio_frames import SLIN16, FRAME_BYTES
from agrobot.call_recording import CallRecording
from agrobot.media import MediaSession
from integration.contracts import CallScope, CampaignSnapshot, SemanticProposal, ToolReceipt
from integration.dialogue import DialogueController
from integration.media import SlIn16Output, AsteriskPlayback, PhoneMedia, clock_ms
from integration.voice import business_conversation

VOICE = b'\1\0' * 512
SILENCE = b'\0\0' * 512


class VAD:
    def probability(self, frame):
        return .99 if frame.data == VOICE else 0.


class STT:
    def __init__(self):
        self.closed = False

    async def open_stream(self):
        return self

    async def transcribe(self, audio):
        raise AssertionError('Expected streaming ASR')

    async def feed(self, _chunk):
        return Transcript(text='да')

    async def finish(self):
        return Transcript(text='да')

    async def close(self):
        self.closed = True


class TTS:
    async def stream(self, request):
        yield PCMOutputChunk(b'\x11\x00' * 960)

    async def synthesize(self, request):
        raise AssertionError('Expected streaming TTS')


class Model:
    async def interpret(self, context, text, allowed_effects):
        return SemanticProposal(action='unknown')


def fixture():
    scope = CallScope(owner_id='owner', manager_id='manager', campaign_id='campaign',
                      snapshot_id='snapshot', attempt_id='test', session_id='session', mode='browser_test',
                      manager_version=2, config_version=3)
    blocks = {'dialogue': {'role': 'Диспетчер', 'goal': 'Запросы на обслуживание', 'script': 'Уточнить время'},
              'schema': {'fields': [{'key': 'duration', 'label': 'длительность', 'type': 'number',
                                    'unit': 'ч', 'unit_aliases': ['часа', 'часов'],
                                    'ask_in_call': True, 'required_for_completion': True}]},
              'funnel': {'stages': ['new']}, 'actions': {'tools': []}, 'delivery': {'timezone': 'Europe/Moscow'}}
    snapshot = CampaignSnapshot(owner_id='owner', manager_id='manager', campaign_id='campaign',
                                snapshot_id='snapshot', manager_version=2, config_version=3,
                                profile={'name': 'Тест', 'skills': []}, blocks=blocks)
    settings = Settings(vad_min_speech_ms=64, vad_end_silence_ms=96, vad_pre_roll_ms=64)
    controller = DialogueController(snapshot, scope, Model())
    return controller, settings, lambda: AcousticTurnDetector(VAD(), settings)


class FakeWire:
    def __init__(self, playback):
        self.incoming = asyncio.Queue()
        self.commands = asyncio.Queue()
        self.writes = []
        self.playback = playback

    async def recv(self):
        item = await self.incoming.get()
        if item is None:
            raise ConnectionError('Closed')
        return item

    async def send_bytes(self, frame):
        self.writes.append(frame)

    async def send_text(self, text):
        self.writes.append(text)
        self.commands.put_nowait(text)

    async def wait_empty(self, response_id, epoch):
        return await self.playback.wait_empty(response_id, epoch)

    async def close(self):
        self.incoming.put_nowait(None)


class ResampleTests(unittest.TestCase):
    def test_fragmented_resampling_and_reset(self):
        # An arbitrary chunk partition yields the same streaming waveform (the
        # filter state is independent of each producer chunk's size).
        signal = (np.sin(np.arange(24000) * .1) * 10000).astype('<i2').tobytes()
        output = SlIn16Output()
        expected = list(output.feed(PCMOutputChunk(signal))) + list(output.finish())
        output.reset()
        actual = []
        for offset in range(0, len(signal), 578):
            actual.extend(output.feed(PCMOutputChunk(signal[offset:offset + 578])))
        actual.extend(output.finish())
        self.assertEqual(len(actual), 50)
        self.assertTrue(all(len(frame) == FRAME_BYTES for frame in actual))
        # libsoxr may dither by one PCM count; verify signal continuity and size.
        self.assertLessEqual(np.max(np.abs(np.frombuffer(b''.join(actual), dtype='<i2').astype('int32') -
                                          np.frombuffer(b''.join(expected), dtype='<i2').astype('int32'))), 2)
        output.reset()
        list(output.feed(PCMOutputChunk(b'\xff\x7f' * 100)))
        output.reset()
        quiet = list(output.feed(PCMOutputChunk(b'\x00\x00' * 721))) + list(output.finish())
        self.assertEqual(len(quiet), 2)
        self.assertLessEqual(max(abs(v) for frame in quiet for v in np.frombuffer(frame, dtype='<i2')), 1)


class VoiceContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.controller, self.settings, self.detector = fixture()
        self.stt = STT()
        self.services = Services(self.stt, TTS(), Model())
        self.queue = asyncio.Queue()

    async def _emit(self, turn, event):
        await self.queue.put((turn, event))

    async def _wait(self, cls, turn):
        async with asyncio.timeout(3):
            while True:
                current, event = await self.queue.get()
                if current == turn and isinstance(event, cls):
                    return event

    async def _ack(self, runtime, turn):
        await self._wait(TurnDoneEvent, turn)
        await runtime.control(SegmentPlayedEvent(turn_id=turn, index=1))
        await runtime.control(PlaybackDoneEvent(turn_id=turn))

    async def test_close_drains_completed_tasks_before_sealing_capture(self):
        runtime = business_conversation(self.services, self.settings, self.detector, self.controller, self._emit)
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        # Model the executor having completed the task before its scheduled
        # bookkeeping callback has removed it from the runtime's sets.
        runtime.jobs.add(task)
        runtime.retired.add(task)
        await runtime.close()
        self.assertFalse(runtime.jobs)
        self.assertFalse(runtime.retired)
        await runtime.capture()

    async def test_browser_interruption_invalidates_readback_and_rejects_stale_ack(self):
        runtime = business_conversation(self.services, self.settings, self.detector, self.controller, self._emit)
        await runtime.start()
        await self._ack(runtime, 1)
        await runtime.control(TextQuestionEvent(type='question', text='5 часов'))
        await self._wait(TurnDoneEvent, 2)
        # Real server VAD starts a new recording while the old speech is pending.
        await runtime.feed(PCMInputChunk(VOICE * 3 + SILENCE * 3))
        cancelled = await self._wait(TurnCancelledEvent, 2)
        self.assertEqual(cancelled.heard_text, '')
        await runtime.control(SegmentPlayedEvent(turn_id=2, index=1))
        await self._ack(runtime, 3)
        self.assertIsNone(self.controller.card.get('duration'))
        await runtime.control(TextQuestionEvent(type='question', text='да'))
        await self._ack(runtime, 4)
        await runtime.close()
        capture = await runtime.capture()
        self.assertEqual(capture.card['duration'], 5)
        self.assertTrue(self.stt.closed)
        interrupted = next(observation for observation in capture.playback if observation.status == 'interrupted')
        self.assertNotIn(interrupted.response_id, {x.response_id for x in capture.playback if x.status == 'delivered'})
        self.assertTrue(any(x.evidence_ref.startswith('browser-segment:') for x in capture.playback if x.evidence_ref))

    def _waiting_controller(self):
        ready = asyncio.Event()
        view = self.controller.snapshot.model_dump(mode='json')
        view['kb_versions'] = {'manager': 1, 'campaign': 1}
        async def effects(effect):
            await ready.wait()
            return ToolReceipt(receipt_id='knowledge-receipt', tool_call_id=effect.intent.tool_call_id,
                               scope=self.controller.scope, mode='read', outcome='succeeded', result={'rows': [
                                   dict(scope='manager', owner_id='manager', version=1, commercial=False,
                                        document_id='doc', locator='block:1', fragment='Часы работы указаны на стенде.')]})
        self.controller = DialogueController(view, self.controller.scope, Model(), effects)
        return ready

    async def test_browser_wait_phrase_ack_cannot_confirm_final_business_question(self):
        proceed = self._waiting_controller()
        runtime = business_conversation(self.services, self.settings, self.detector, self.controller, self._emit)
        await runtime.start()
        await self._ack(runtime, 1)
        await runtime.control(TextQuestionEvent(type='question', text='5 часов'))
        await self._ack(runtime, 2)
        await runtime.control(TextQuestionEvent(type='question', text='Что такое Часы работы?'))
        first = await self._wait(SegmentEndEvent, 3)
        self.assertEqual(first.index, 1)
        await runtime.control(SegmentPlayedEvent(turn_id=3, index=1))
        proceed.set()
        second = await self._wait(SegmentEndEvent, 3)
        self.assertEqual(second.index, 2)
        await self._wait(TurnDoneEvent, 3)
        await runtime.control(TextQuestionEvent(type='question', text='да'))
        await runtime.control(SegmentPlayedEvent(turn_id=3, index=2))
        await self._ack(runtime, 4)
        self.assertIsNone(self.controller.card.get('duration'))
        await runtime.control(TextQuestionEvent(type='question', text='да'))
        await self._ack(runtime, 5)
        await runtime.close()
        capture = await runtime.capture()
        filler = next(response for response in capture.speech if response.text == 'Секунду, уточню информацию.')
        self.assertIsNone(filler.question_id)
        self.assertTrue(any(x.response_id == filler.response_id and x.status == 'delivered' for x in capture.playback))
        self.assertEqual(capture.card['duration'], 5)
        self.assertEqual(len(capture.tool_receipts), 1)

    async def test_phone_wait_phrase_and_final_have_separate_fifo_mark_proofs(self):
        proceed = self._waiting_controller()
        playback = AsteriskPlayback(timeout=4)
        wire = FakeWire(playback)
        media = MediaSession('session', wire, SLIN16, supports_flush=True, passthrough=False)
        media._on_control = playback.control
        playback.media = media
        recording = CallRecording(attempt_id='test', call_id='call', line_id='line',
                                  session_id='session', started_ms=clock_ms())
        async def stop():
            pass
        phone = PhoneMedia(media, playback, recording, check=lambda: None, stop_line=stop)
        runtime = business_conversation(self.services, self.settings, self.detector, self.controller, phone.emit)
        serving = asyncio.create_task(phone.serve(runtime))
        try:
            mark = await asyncio.wait_for(wire.commands.get(), 2)
            wire.incoming.put_nowait(mark.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            async with asyncio.timeout(2):
                while runtime.active is not None:
                    await asyncio.sleep(.01)
            await runtime.control(TextQuestionEvent(type='question', text='Что такое Часы работы?'))
            filler_mark = await asyncio.wait_for(wire.commands.get(), 3)
            self.assertTrue(filler_mark.startswith('MARK_MEDIA '))
            proceed.set()
            final_mark = await asyncio.wait_for(wire.commands.get(), 3)
            self.assertTrue(final_mark.startswith('MARK_MEDIA '))
            self.assertNotEqual(filler_mark, final_mark)
            self.assertLess(wire.writes.index(filler_mark), wire.writes.index(final_mark))
            # Even if the mark handling tasks run out of order, the second
            # segment cannot be delivered before the first one is observed.
            wire.incoming.put_nowait(final_mark.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            await asyncio.sleep(.01)
            self.assertEqual(runtime.active.played, 0)
            wire.incoming.put_nowait(filler_mark.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            async with asyncio.timeout(2):
                while runtime.active is not None:
                    await asyncio.sleep(.01)
        finally:
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
            await runtime.close()
        capture = await runtime.capture()
        played = [x for x in capture.playback if x.status == 'delivered' and x.segment_index in (1,2)]
        self.assertEqual([x.segment_index for x in played], [1,1,2])
        self.assertTrue(all(x.evidence_ref.startswith('ari-mark:') for x in played))
        self.assertEqual(len({x.response_id for x in played}),3)
        self.assertEqual(len(capture.tool_receipts),1)

    async def test_phone_cancel_two_pending_markers_and_keep_tool_receipt(self):
        proceed = self._waiting_controller()
        playback = AsteriskPlayback(timeout=4)
        wire = FakeWire(playback)
        media = MediaSession('session', wire, SLIN16, supports_flush=True, passthrough=False)
        media._on_control = playback.control
        playback.media = media
        recording = CallRecording(attempt_id='test', call_id='call', line_id='line',
                                  session_id='session', started_ms=clock_ms())
        async def stop():
            pass
        phone = PhoneMedia(media, playback, recording, check=lambda: None, stop_line=stop)
        runtime = business_conversation(self.services, self.settings, self.detector, self.controller, phone.emit)
        serving = asyncio.create_task(phone.serve(runtime))
        try:
            mark = await asyncio.wait_for(wire.commands.get(), 2)
            wire.incoming.put_nowait(mark.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            async with asyncio.timeout(2):
                while runtime.active is not None:
                    await asyncio.sleep(.01)
            await runtime.control(TextQuestionEvent(type='question', text='Что такое Часы работы?'))
            filler_mark = await asyncio.wait_for(wire.commands.get(), 3)
            proceed.set()
            final_mark = await asyncio.wait_for(wire.commands.get(), 3)
            replacing = asyncio.create_task(runtime.control(TextQuestionEvent(type='question', text='5 часов')))
            self.assertEqual(await asyncio.wait_for(wire.commands.get(), 1), 'FLUSH_MEDIA')
            barrier = await asyncio.wait_for(wire.commands.get(), 1)
            for stale in (filler_mark, final_mark):
                wire.incoming.put_nowait(stale.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            wire.incoming.put_nowait(barrier.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            await asyncio.wait_for(replacing,1)
            mark = await asyncio.wait_for(wire.commands.get(),3)
            wire.incoming.put_nowait(mark.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            async with asyncio.timeout(2):
                while runtime.active is not None:
                    await asyncio.sleep(.01)
            self.assertFalse(playback.pending)
        finally:
            serving.cancel()
            await asyncio.gather(serving,return_exceptions=True)
            await runtime.close()
        capture=await runtime.capture()
        old_ids={r.response_id for r in capture.speech if r.turn_id=='2'}
        self.assertEqual(len(old_ids),2)
        self.assertFalse(any(x.status=='delivered' and x.response_id in old_ids for x in capture.playback))
        self.assertEqual(len(capture.tool_receipts),1)
        self.assertIsNone(capture.card['duration'])

    async def test_native_asterisk_short_tail_reframes_without_inventing_samples(self):
        playback = AsteriskPlayback()
        wire = FakeWire(playback)
        media = MediaSession('session', wire, SLIN16, supports_flush=True, passthrough=False)
        media._reframe_input = True
        payload = np.arange(640, dtype='<i2').tobytes()
        # Short PCM tail from a WAV source, then the next RTP stream frame.
        wire.incoming.put_nowait(payload[:248])
        wire.incoming.put_nowait(payload[248:888])
        wire.incoming.put_nowait(payload[888:])
        first = await asyncio.wait_for(media.receiveAudio(), 1)
        second = await asyncio.wait_for(media.receiveAudio(), 1)
        self.assertEqual(first, tuple(range(320)))
        self.assertEqual(second, tuple(range(320, 640)))
        await media.close()

    async def test_phone_requires_correlated_mark_and_flushes_interrupted_generation(self):
        playback = AsteriskPlayback(timeout=1)
        wire = FakeWire(playback)
        media = MediaSession('session', wire, SLIN16, supports_flush=True, passthrough=False)
        media._on_control = playback.control
        playback.media = media
        recording = CallRecording(attempt_id='test', call_id='call', line_id='line',
                                  session_id='session', started_ms=clock_ms())
        async def stop():
            pass
        phone = PhoneMedia(media, playback, recording, check=lambda: None, stop_line=stop)
        runtime = business_conversation(self.services, self.settings, self.detector, self.controller, phone.emit)
        serving = asyncio.create_task(phone.serve(runtime))
        try:
            first = await asyncio.wait_for(wire.commands.get(), 2)
            self.assertTrue(first.startswith('MARK_MEDIA '))
            wire.incoming.put_nowait('MEDIA_MARK_PROCESSED other-generation')
            await asyncio.sleep(.01)
            self.assertFalse(self.controller._delivered)
            wire.incoming.put_nowait(first.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            async with asyncio.timeout(2):
                while runtime.active is not None:
                    await asyncio.sleep(.01)
            self.assertTrue(self.controller._delivered)
            await runtime.control(TextQuestionEvent(type='question', text='5 часов'))
            old = await asyncio.wait_for(wire.commands.get(), 2)
            self.assertTrue(old.startswith('MARK_MEDIA '))
            replacing = asyncio.create_task(runtime.control(TextQuestionEvent(type='question', text='да')))
            flush = await asyncio.wait_for(wire.commands.get(), 1)
            self.assertEqual(flush, 'FLUSH_MEDIA')
            barrier = await asyncio.wait_for(wire.commands.get(), 1)
            self.assertTrue(barrier.startswith('MARK_MEDIA '))
            wire.incoming.put_nowait(old.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            wire.incoming.put_nowait(barrier.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            await asyncio.wait_for(replacing, 1)
            current = await asyncio.wait_for(wire.commands.get(), 2)
            self.assertNotEqual(current, old)
            wire.incoming.put_nowait(current.replace('MARK_MEDIA ', 'MEDIA_MARK_PROCESSED '))
            async with asyncio.timeout(2):
                while runtime.active is not None:
                    await asyncio.sleep(.01)
            self.assertIsNone(self.controller.card.get('duration'))
            self.assertTrue(all(len(item) == 640 for item in wire.writes if isinstance(item, bytes)))
        finally:
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
            await runtime.close()
        capture = await runtime.capture()
        self.assertTrue(any(x.evidence_ref.startswith('ari-mark:') for x in capture.playback if x.evidence_ref))
        self.assertTrue(any(x.status == 'interrupted' for x in capture.playback))


if __name__ == '__main__':
    unittest.main()
