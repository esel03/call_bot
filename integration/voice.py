"""One Wiki voice runtime for both outbound campaign transports.

The adapter provides a business dialogue to VoiceSession. ContinuousConversation
still owns VAD, ASR, TTS, playback and turn cancellation. It is the only owner of
wire-local turn numbers. The controller owns business state and facts.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic_ns

from app.contracts import DialogueReply
from app.conversation import ContinuousConversation
from app.session import Services, VoiceSession
from integration.contracts import PlaybackObservation


class BusinessBackend:
    def __init__(self, controller):
        self.controller = controller
        self._turn = ContextVar('campaign_turn')
        self._responses = {}
        self._played = set()
        self.proofs = {}

    @contextmanager
    def bind_turn(self, turn_id):
        token = self._turn.set(turn_id)
        try:
            yield
        finally:
            self._turn.reset(token)

    def _reply(self, turn_id, response, index=1):
        # The controller issues response IDs, with a different namespace from
        # the WebSocket/browser local uint32 turn ID.
        reply = DialogueReply(text=response.text, sources=())
        self._responses.setdefault(turn_id, {})[index] = response
        return reply

    async def greeting(self, turn_id):
        return self._reply(turn_id, await self.controller.start_call())

    async def respond(self, request, progress):
        turn_id = self._turn.get()
        await progress('planning')
        response = await self.controller.on_final(request.question.text, turn_id=str(turn_id),
                                                  capture_epoch=turn_id)
        return self._reply(turn_id, response)

    async def stream_reply(self, request, progress):
        turn_id = self._turn.get()
        await progress('planning')
        waiter = asyncio.get_running_loop().create_future()

        async def waiting(response):
            if not waiter.done():
                waiter.set_result(response)

        task = asyncio.create_task(self.controller.on_final(request.question.text, turn_id=str(turn_id),
                                                           capture_epoch=turn_id, on_wait=waiting))
        try:
            await asyncio.wait((task, waiter), return_when=asyncio.FIRST_COMPLETED)
            index = 1
            if waiter.done() and not waiter.cancelled():
                yield self._reply(turn_id, waiter.result(), index)
                index += 1
            yield self._reply(turn_id, await task, index)
        finally:
            if not waiter.done():
                waiter.cancel()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def segment_played(self, turn_id, index, segment_text):
        response = self._responses.get(turn_id, {}).get(index)
        key = (turn_id, index)
        # Only the exact delivered segment receives its own response/epoch
        # evidence. An API waiting phrase cannot confirm the final readback.
        if response is not None and segment_text == response.text and key not in self._played:
            proof = self.proofs.pop(key, f'browser-segment:{response.scope.session_id}:{turn_id}:{index}')
            await self.controller.on_delivery(PlaybackObservation(
                scope=response.scope, response_id=response.response_id, playback_epoch=response.playback_epoch,
                status='delivered', delivered_text=segment_text, segment_index=index,
                delivered_at_ms=monotonic_ns() // 1_000_000, evidence_ref=proof,
            ))
            self._played.add(key)

    def terminal(self, turn_id):
        responses = self._responses.get(turn_id, {})
        return bool(responses and responses[max(responses)].terminal)

    async def playback_done(self, turn_id, _heard_text):
        await self._retire(turn_id, interrupt=False)

    async def interrupt(self, turn_id, _heard_text):
        await self._retire(turn_id, interrupt=True)

    async def _retire(self, turn_id, *, interrupt):
        responses = self._responses.pop(turn_id, {})
        uncertain = [response for index,response in responses.items() if (turn_id,index) not in self._played]
        if uncertain:
            for response in uncertain:
                await self.controller.on_interrupt(response.response_id)
        elif interrupt and not responses:
            await self.controller.on_interrupt(None)
        for index in responses:
            self._played.discard((turn_id,index))
            self.proofs.pop((turn_id,index), None)


class BusinessConversation(ContinuousConversation):
    def __init__(self, *args, controller, **kwargs):
        super().__init__(*args, **kwargs)
        self.controller = controller
        self._capture = None

    async def capture(self):
        if self.active is not None or self.jobs:
            raise RuntimeError('Close the media runtime before sealing its capture')
        if self._capture is None:
            self._capture = await self.controller.finish()
        return self._capture


def business_conversation(services, settings, detector_factory, controller, emit):
    """Build the same session/coordinator for browser and Asterisk transports."""
    backend = BusinessBackend(controller)
    session = VoiceSession(Services(services.stt, services.tts, backend), settings.history_turns,
                           settings.max_question_chars, stream_answer=True)
    return BusinessConversation(session, detector_factory(), emit, controller=controller,
                                barge_in=settings.barge_in_enabled, hooks=backend)
