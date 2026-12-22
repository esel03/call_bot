"""One loop owns the line. A prefix is never sent to the business handlers."""
import asyncio
from copy import deepcopy
from time import monotonic_ns

from . import speed_draft
from .dual import digest
from .line_piper import PrivateVoice, backend as backend_of_voice
from .live_prefix import LivePrefix
from .speed import Speed
from .voice_experiment_models import WhisperPrefixes


def capabilities(stt=None, llm=None, tts=None):
    """Report only resources bound to the engine, never load or probe weights here."""
    from . import qwen
    backend = getattr(stt, '_backend', None)
    lm = llm.capabilities() if llm is not None else {}
    voice = tts.capabilities() if tts is not None else {}
    return dict(partial=isinstance(backend, WhisperPrefixes) and backend._step is not None
                and not backend._finite and stt.capabilities().get('partial') is True,
                qwen=lm.get('available') is True and lm.get('model') == qwen.MODEL
                and lm.get('version') == qwen.WEIGHTS,
                piper=backend_of_voice(tts) is not None and voice.get('available') is True and voice.get('model') == 'Piper'
                and voice.get('free_synthesis') is True)


def bind_speed(flow, who, speech, dialogue, dual, *, mark=None, limits=None):
    """Install once, before start. RX is independent of blocking ASR even with speed off."""
    if (speech._pipe is not dialogue._pipe or speech._address != dialogue._scope
            or speech._address != {k:getattr(who,k) for k in speech._address}
            or speech.speed is not None or speech._turn or speech._ended):
        raise ValueError('incompatible live line')
    caps = capabilities(speech._stt, dialogue._llm, dialogue._tts)
    if caps['partial']:
        state = flow.view(who, stopped=False)
        schema = flow.individual.dialogue.schema if flow.individual else state.get('schema')
        speech.live_prefix = LivePrefix(speech._stt._backend, mark=mark, schema=schema,
                                        timeout_ms=round(dialogue._timeout * 1000))
    line = Engine(flow, who, speech, dialogue, dual, caps, mark, limits)
    dialogue._line_speed = speech.speed = line
    if speech.live_prefix is not None:
        speech.live_prefix.enabled = lambda: (line.speed.enabled and
            (line.speed.flags.get('partial') or line.speed.flags.get('adaptive')))
    if not line.prime() and line.synth is not None and flow.individual is not None:
        line.synth.warm(line.speed)
    return line.speed


class Engine:
    def __init__(self, flow, who, speech, dialogue, dual, caps, mark, limits):
        self.loop = asyncio.get_running_loop()
        self.speech, self.dialogue = speech, dialogue
        self.flow, self.who = flow, who
        self.turn = self.retired = None
        self.synth = PrivateVoice(dialogue._tts) if caps['piper'] else None
        identity = dict(owner=who.owner_id, contact=who.contact_id, attempt=who.attempt_id,
                        session=who.session_id, line=who.line_id)
        self.speed = Speed(dual, who.campaign_id, 'engine', identity, caps,
                           mark=mark, reset=self._reset, limits=limits)

    def _reset(self):
        # A settings notification may arrive on another thread. Never flush
        # whatever happens to be active by the time the event loop sees it.
        work = self.dialogue._active or self.dialogue._sent
        if work and work.token:
            self.loop.call_soon_threadsafe(self._retire, work)

    def _retire(self, work):
        if (self.retired is not None and work.final['turn_id'] == self.turn
                and (work is self.dialogue._active or work is self.dialogue._sent)
                and self.speech._pipe.interrupt(work.target, speech_started_ms=None, reason='speed_revoked')):
            if self.flow.individual is not None:
                self.flow.individual.dialogue.interrupt()
            self.speech.retired_output()
            self.retired.set()

    def revoked(self, turn):
        with self.speed.lock:
            return self.turn == turn and (not self.speed.enabled or self.speed._turn != turn)

    def _args(self):
        mapped = self.flow.individual
        sources = self.flow.view(self.who, stopped=False).get('references', [])
        return dict(script=mapped.script, sources=deepcopy(sources))

    def prime(self):
        mapped = self.flow.individual
        if not (mapped and self.synth and self.speed.enabled and self.speed.flags.get('plan')):
            return
        try:
            return speed_draft.prime(self.speed, mapped.dialogue, self.synth, **self._args())
        except Exception:
            self.speed.note('miss',reason='map_unavailable')

    def take(self, work):
        if not (self.flow.individual and self.turn == work.final['turn_id'] and self.speed.enabled):
            return None
        try:
            return speed_draft.take(self.speed, self.flow.individual.dialogue,
                                    work.final['text'], **self._args())
        except Exception:
            self.speed.note('miss',reason='choice_unavailable')
            return None

    def _context(self):
        view = self.flow.view(self.who, stopped=False)
        mapped = self.flow.individual
        versions = dict(profile=self.who.manager_version, publication=self.who.config_version,
                        revision=self.who.revision, plan=self.who.plan_version,
                        card=view['card_version'], can_speak=view['can_speak'],
                        audio=self.dialogue._tts.capabilities(),
                        llm=self.dialogue._llm.capabilities(),
                        sources=digest(view.get('references', [])))
        if mapped is not None:
            versions.update(current_card=mapped.dialogue.scope['card'],
                            draft=speed_draft.state(mapped.dialogue, **self._args()))
        return versions

    def event(self, event):
        turn, kind = event.get('turn_id'), event['kind']
        if kind == 'speech_started':
            self.turn = turn if self.speed.begin(turn) else None
            self.retired = asyncio.Event() if self.turn is not None else None
        elif turn is not None and turn == self.turn:
            if kind == 'partial':
                build = None
                mapped = self.flow.individual
                if mapped is not None and self.speed.flags.get('text'):
                    try:
                        build = speed_draft.builder(mapped.dialogue, event['text'],
                                            self.dialogue._llm.backend, **self._args())
                    except Exception:
                        self.speed.note('miss',reason='copy_unavailable')
                self.speed.partial(turn, event['revision'], event.get('chunk'), event['text'],
                                   self._context(), build=build, synth=self.synth)
            elif kind == 'final':
                # Revoked privileges cannot be reinstated by a later reenabling.
                # The sole business final remains authoritative, even on revocation.
                if self.flow.individual is not None:
                    speed_draft.capture(self.speed, self.flow.individual.dialogue, **self._args())
                if not self.speed.final(turn, event['revision'], event['text'], self._context()):
                    self.speed.invalidate('stale_final')

    def current(self, work):
        return (self.turn == work.final['turn_id'] and not self.speech._ended
                and self.speech.published(work.final)
                and self.speech._pipe.minimum_epoch == work.key[1]
                and self.dialogue._allowed(work))

    def quiet(self):
        return (self.speech._vad_idle.is_set() and not self.speech._check_input()
                and not self.speech._loss)

    async def write(self, work, send, payload):
        """Under the transport's writer lease, immediately before the wire."""
        first = work.token is None
        if first:
            # Silence packets are ordinary RX. Let VAD inspect them instead of
            # granting speech early or discarding a good reply on queued silence.
            until = self.loop.time() + .25
            while not self.quiet():
                if self.loop.time() >= until or not self.current(work):
                    return False
                await asyncio.sleep(.001)
            if not self.current(work):
                return False
            mapped = self.flow.individual
            if mapped and not mapped.dialogue.free and mapped.dialogue.before_audio():
                work.reselect = True
                return False
            if work.choice is not None and (work.choice.expires <= monotonic_ns() or not work.choice.valid()
                    or work.choice.audio and (not self.synth or work.choice.voice != self.synth.voice_key)):
                work.reselect = True
                return False
            work.token = self.speed.authorize(work.final['turn_id'], *work.key,
                        current=lambda: self.current(work) and self.quiet(), choice=work.choice)
            if not work.token:
                if self.revoked(work.final['turn_id']):
                    self._retire(work)
                    return False
                work.reselect = work.choice is not None and self.speed.enabled
                return False
        # The callback obtains a single coroutine for this immutable frame only.
        # No scheduling point between the owner's check and entering send().
        pending = []
        def submit():
            if first and self.flow.individual is not None:
                if not self.flow.individual.frame(work.permit, checked=True):
                    raise ValueError('action invalidated')
            pending.append(send(payload))
        if not self.speed.frame(work.token, submit,
                                current=lambda: self.current(work) and (not first or self.quiet()),
                                deferred=True):
            if self.revoked(work.final['turn_id']):
                self._retire(work)
                return False
            work.reselect = first and work.choice is not None and self.speed.enabled
            return False
        try:
            async with asyncio.timeout(.25):
                await pending[0]
        except BaseException:
            self.speed.invalidate('write_failed')
            raise
        if first:
            self.speed.sent(work.token)
            work.first_write.set()
        return True
