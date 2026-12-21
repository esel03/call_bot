"""Transport-independent coordinator for continuous microphone input and cancellable turns."""
import asyncio
import logging
from dataclasses import dataclass, field

from app.contracts import (
    AnswerEvent, Component, ContinuousEvent, ContinuousEventSink, ErrorCode, ErrorEvent,
    ModuleError, PCMInputChunk, PartialTranscriptEvent, PlaybackDoneEvent, Question, RecognitionStream, SegmentEndEvent,
    SegmentPlayedEvent, SegmentStartEvent, SpeechEndedEvent, StopTurnEvent, StreamingSpeechRecognizer,
    TextQuestionEvent, Transcript, TranscriptEvent, TurnCancelledEvent, TurnDoneEvent, TurnStartedEvent,
    UtteranceAudio, UtteranceDetector, UtteranceEnded, UtteranceLimit, UtteranceStarted, require_result,
)
from app.session import VoiceSession, failure_message

logger = logging.getLogger(__name__)
ASR_BATCH_BYTES = 16000  # Half a second of mono PCM16 at 16 kHz.


@dataclass(slots=True)
class ActiveTurn:
    id: int
    recording: bool
    task: asyncio.Task | None = None
    pending: bytearray = field(default_factory=bytearray)
    audio: asyncio.Queue[PCMInputChunk | None] = field(default_factory=asyncio.Queue)
    question: str = ""
    answer: str = ""
    segments: dict[int, str] = field(default_factory=dict)
    complete_segments: set[int] = field(default_factory=set)
    played: int = 0
    server_done: bool = False

    def push(self, chunk: PCMInputChunk):
        self.pending.extend(chunk.data)
        while len(self.pending) >= ASR_BATCH_BYTES:
            self.audio.put_nowait(PCMInputChunk(bytes(self.pending[:ASR_BATCH_BYTES])))
            del self.pending[:ASR_BATCH_BYTES]

    def finish_recording(self):
        if self.pending:
            self.audio.put_nowait(PCMInputChunk(bytes(self.pending)))
            self.pending.clear()
        self.recording = False
        self.audio.put_nowait(None)

    @property
    def heard_text(self) -> str:
        return " ".join(self.segments[index] for index in range(1, self.played + 1))


class ContinuousConversation:
    def __init__(self, session: VoiceSession, detector: UtteranceDetector, emit: ContinuousEventSink, *,
                 barge_in: bool = True, hooks=None):
        self.session = session
        self.detector = detector
        self.emit = emit
        self.barge_in = barge_in
        self.hooks = hooks
        self.active: ActiveTurn | None = None
        self.next_id = 1
        self.retired: set[asyncio.Task] = set()
        self.jobs: set[asyncio.Task] = set()
        self.send_lock = asyncio.Lock()

    def _launch(self, turn: ActiveTurn, work):
        def finished(task: asyncio.Task):
            self.jobs.discard(task)
            self.retired.discard(task)
            if not task.cancelled() and task.exception() is not None:
                logger.warning("Conversation task failed: %s", task.exception())

        turn.task = asyncio.create_task(work)
        self.jobs.add(turn.task)
        turn.task.add_done_callback(finished)

    async def _send(self, turn: ActiveTurn, event: ContinuousEvent):
        # Never publish late output from a cancelled turn, even during cleanup.
        async with self.send_lock:
            if self.active is not turn:
                return
            if isinstance(event, TranscriptEvent):
                turn.question = event.text
            elif isinstance(event, AnswerEvent):
                turn.answer = event.text
            elif isinstance(event, SegmentStartEvent):
                turn.segments[event.index] = event.text
            elif isinstance(event, SegmentEndEvent):
                turn.complete_segments.add(event.index)
            elif isinstance(event, TurnDoneEvent):
                turn.server_done = True
            await self.emit(turn.id, event)

    async def _interrupt(self):
        turn = self.active
        if turn is None:
            return
        self.active = None
        if turn.question:
            self.session.remember_interruption(turn.question, turn.heard_text)
        if turn.task and not turn.task.done():
            turn.task.cancel()
            self.retired.add(turn.task)
        # Keep the transport cancellation ahead of application housekeeping: a
        # revoked model call or persistence step must not delay audio flush.
        try:
            async with self.send_lock:
                await self.emit(turn.id, TurnCancelledEvent(heard_text=turn.heard_text))
        finally:
            if self.hooks is not None:
                await self.hooks.interrupt(turn.id, turn.heard_text)

    async def _start(self, *, recording: bool) -> ActiveTurn:
        await self._interrupt()
        turn = ActiveTurn(id=self.next_id, recording=recording)
        self.next_id += 1
        self.active = turn
        await self._send(turn, TurnStartedEvent(mode="voice" if recording else "text"))
        return turn

    async def start(self):
        """The outbound business call can start with speech without a synthetic user turn."""
        if self.hooks is None or self.next_id != 1 or self.active is not None:
            raise RuntimeError("Conversation already started or greeting unavailable")
        turn = await self._start(recording=False)
        self._launch(turn, self._greeting(turn))

    async def _greeting(self, turn: ActiveTurn):
        try:
            reply = await self.hooks.greeting(turn.id)
            if self.active is turn:
                await self.session.speak(reply, lambda event: self._send(turn, event))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Conversation greeting failed")
            await self._send(turn, ErrorEvent(message="Не удалось начать голосовой диалог."))
        finally:
            await self.session.finish_turn(lambda event: self._send(turn, event))

    async def feed(self, chunk: PCMInputChunk):
        # A turn being planned, synthesized, or played can be interrupted.
        assistant_active = self.active is not None and not self.active.recording
        for signal in self.detector.feed(chunk, assistant_active=assistant_active):
            if isinstance(signal, UtteranceStarted):
                if self.active is not None and not self.barge_in:
                    continue
                turn = await self._start(recording=True)
                turn.push(signal.audio)
                self._launch(turn, self._voice(turn))
            elif self.active is not None and self.active.recording:
                turn = self.active
                if isinstance(signal, UtteranceAudio):
                    turn.push(signal.audio)
                elif isinstance(signal, UtteranceEnded):
                    turn.finish_recording()
                    await self._send(turn, SpeechEndedEvent())
                elif isinstance(signal, UtteranceLimit):
                    await self._send(turn, ErrorEvent(message="Фраза слишком длинная. Задай более короткий вопрос."))
                    await self._interrupt()

    async def control(self, event: TextQuestionEvent | SegmentPlayedEvent | PlaybackDoneEvent | StopTurnEvent):
        if isinstance(event, TextQuestionEvent):
            turn = await self._start(recording=False)
            turn.question = event.text
            self._launch(turn, self._respond(turn, Question(text=event.text)))
            return
        turn = self.active
        if turn is None or turn.id != event.turn_id:
            return
        if isinstance(event, StopTurnEvent):
            await self._interrupt()
        elif isinstance(event, SegmentPlayedEvent):
            if event.index == turn.played + 1 and event.index in turn.complete_segments:
                turn.played = event.index
                if self.hooks is not None:
                    await self.hooks.segment_played(turn.id, event.index, turn.segments[event.index])
        elif isinstance(event, PlaybackDoneEvent) and turn.server_done:
            if turn.complete_segments and turn.played != max(turn.complete_segments):
                return
            if turn.question and turn.answer:
                self.session.remember(turn.question, turn.answer)
            self.active = None
            if self.hooks is not None:
                await self.hooks.playback_done(turn.id, turn.heard_text)

    async def _voice(self, turn: ActiveTurn):
        try:
            provider = self.session.services.stt
            if not isinstance(provider, StreamingSpeechRecognizer):
                raise ModuleError(Component.STT, ErrorCode.UNAVAILABLE)
            stream = require_result(await provider.open_stream(), RecognitionStream, Component.STT)
            try:
                previous = ""
                while (chunk := await turn.audio.get()) is not None:
                    result = require_result(await stream.feed(chunk), Transcript, Component.STT)
                    text = result.text[:self.session.max_question_chars]
                    if text and text != previous:
                        previous = text
                        await self._send(turn, PartialTranscriptEvent(text=text))
                transcript = require_result(await stream.finish(), Transcript, Component.STT)
            finally:
                await stream.close()
            await self._respond(turn, transcript)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("Recognition turn failed: %s", error)
            await self._send(turn, ErrorEvent(message=failure_message("transcribing")))
            await self._send(turn, TurnDoneEvent())

    async def _respond(self, turn: ActiveTurn, utterance: Question | Transcript):
        # Recognition can already be running while the prior HTTP streams close.
        # Before the next LLM request, wait for that cancelled turn to unwind.
        if self.retired:
            await asyncio.gather(*(asyncio.shield(task) for task in tuple(self.retired)), return_exceptions=True)
        if self.active is not turn:
            return
        if self.hooks is None:
            await self.session.process(utterance, lambda event: self._send(turn, event), stream_audio=True, playback_tracking=True)
        else:
            with self.hooks.bind_turn(turn.id):
                await self.session.process(utterance, lambda event: self._send(turn, event), stream_audio=True,
                                           playback_tracking=True)

    async def close(self):
        turn = self.active
        self.active = None
        tasks = tuple(self.jobs)
        for task in tasks:
            if not task.done() and task not in self.retired:
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            # Completed tasks may still have queued done callbacks (notably on
            # Python 3.12). Sealing the capture must see a drained media runtime.
            self.jobs.difference_update(tasks)
            self.retired.difference_update(tasks)
        if turn is not None and self.hooks is not None:
            await self.hooks.interrupt(turn.id, turn.heard_text)
