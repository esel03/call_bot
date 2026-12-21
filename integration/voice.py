"""One Wiki voice runtime for both outbound campaign transports.

The adapter provides a business dialogue to VoiceSession. ContinuousConversation
still owns VAD, ASR, TTS, playback and turn cancellation. It is the only owner of
wire-local turn numbers. The controller owns business state and facts.
"""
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

    def _reply(self, turn_id, response):
        # The controller issues response IDs, with a different namespace from
        # the WebSocket/browser local uint32 turn ID.
        reply = DialogueReply(text=response.text, sources=())
        self._responses[turn_id] = response
        return reply

    async def greeting(self, turn_id):
        return self._reply(turn_id, await self.controller.start_call())

    async def respond(self, request, progress):
        turn_id = self._turn.get()
        await progress('planning')
        response = await self.controller.on_final(request.question.text, turn_id=str(turn_id),
                                                  capture_epoch=turn_id)
        return self._reply(turn_id, response)

    async def segment_played(self, turn_id, index, heard_text):
        response = self._responses.get(turn_id)
        # Business voice replies use one segment. Segment ACK is validated by
        # ContinuousConversation against the emitted SegmentEnd event first.
        # A dropped or truncated synthesis cannot confirm its readback.
        if (response is not None and index == 1 and heard_text == response.text
                and turn_id not in self._played):
            proof = self.proofs.pop(turn_id, f'browser-segment:{response.scope.session_id}:{turn_id}:{index}')
            await self.controller.on_delivery(PlaybackObservation(
                scope=response.scope, response_id=response.response_id, playback_epoch=response.playback_epoch,
                status='delivered', delivered_text=heard_text, segment_index=index,
                delivered_at_ms=monotonic_ns() // 1_000_000, evidence_ref=proof,
            ))
            self._played.add(turn_id)

    async def playback_done(self, turn_id, _heard_text):
        response = self._responses.get(turn_id)
        if response is not None and turn_id not in self._played:
            # Completion with no segment acknowledgement is not proof of speech.
            await self.controller.on_interrupt(response.response_id)
        self._responses.pop(turn_id, None)
        self._played.discard(turn_id)
        self.proofs.pop(turn_id, None)

    async def interrupt(self, turn_id, _heard_text):
        response = self._responses.pop(turn_id, None)
        if turn_id not in self._played:
            await self.controller.on_interrupt(response.response_id if response else None)
        self._played.discard(turn_id)
        self.proofs.pop(turn_id, None)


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
                           settings.max_question_chars, stream_answer=False)
    return BusinessConversation(session, detector_factory(), emit, controller=controller,
                                barge_in=settings.barge_in_enabled, hooks=backend)
