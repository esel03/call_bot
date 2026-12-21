"""One real RX consumer. Only scoped player observations count as delivery."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from inspect import iscoroutinefunction
from typing import Callable
from uuid import uuid4

from .question_session import QuestionSession
from .question_state import Context, Event


class VoiceReview(RuntimeError):
    """Call needs reconciliation. Nothing in this error is a transcript."""


def _need(condition):
    if not condition:
        raise VoiceReview('voice evidence unavailable')


def _matches(data, address):
    return type(data) is dict and all(type(data.get(k)) is type(v) and data[k] == v
                                      for k, v in address.items())


def _address(who):
    return dict(attempt_id=who.attempt_id, line_id=who.line_id, session_id=who.session_id)


def _player(who):
    return dict(_address(who), call_id=who.call_id, bridge_id=who.bridge_id, media_id=who.media_id)


@dataclass(frozen=True)
class LineFlow:
    """Trusted application-owned state, bound once to the checked plan.

    current() and on_final(final) run synchronously on the owning loop and
    never perform inference or I/O. The latter updates the live question queue
    and the scoped facts projection before current() is read. It must handle
    explicit refusals immediately. No tool invocation or action is inferred here.
    The view contains prompt (str), the normal DialogueSession inputs, and
    optionally facts_state, materials and context for completion.capture.

    player(address) awaits ONE next genuine receiver event for that response,
    including event_id, kind and at_ms (same monotonic clock). It buffers early
    observations independently of the media socket. wait_empty(address) awaits
    a separate player_empty observation after FLUSH_MEDIA. Neither reads the WS.
    """
    questions: QuestionSession
    current: Callable
    on_final: Callable
    player: Callable
    wait_empty: Callable
    check_session: object = None
    individual: object = None

    def validate(self, who):
        _need(type(self.questions) is QuestionSession
              and self.questions.matches(**_address(who))
              and self.questions.snapshot().contact == (who.owner_id, who.campaign_id, who.contact_id)
              and all(callable(f) for f in (self.current, self.on_final, self.player, self.wait_empty))
              and not iscoroutinefunction(self.current) and not iscoroutinefunction(self.on_final))
        self.view(who, stopped=False)

    def view(self, who, *, stopped):
        data = self.current()
        key = dict(_address(who), owner_id=who.owner_id, campaign_id=who.campaign_id,
                   run_id=who.run_id, contact_id=who.contact_id, call_id=who.call_id,
                   snapshot_id=who.snapshot_id, manager_id=who.manager_id,
                   manager_version=who.manager_version, config_version=who.config_version,
                   plan_version=who.plan_version)
        _need(_matches(data, key))
        if data.get('facts_state') is not None:
            facts = data['facts_state']
            _need(_matches(facts, dict(_address(who), campaign_id=who.campaign_id,
                                       contact_id=who.contact_id, version=data['card_version']))
                  and type(facts.get('facts')) is dict and type(facts.get('card')) is dict
                  and type(facts.get('questions')) is list
                  and all(k not in facts or _matches(facts, {k: v}) for k, v in key.items()))
        if stopped:
            return dict(data, active=False, can_speak=False)
        _need(data.get('active') is True and type(data.get('can_speak')) is bool
              and type(data.get('card_version')) is int and data['card_version'] >= 0)
        return data

    async def flushed(self, who, response_id, epoch, clock):
        key = dict(_player(who), response_id=response_id, playback_epoch=epoch)
        start = clock()
        proof = await self.wait_empty(key.copy())
        return (_matches(proof, key) and proof.get('kind') == 'player_empty'
                and type(proof.get('event_id')) is str and bool(proof['event_id'].strip())
                and type(proof.get('at_ms')) is int and start <= proof['at_ms'] <= clock())


async def _receipts(flow, who, pipe, speech, dialogue, permit, clock):
    # Register with the independently authorized receiver, never infer from
    # a successful send(), an end-of-synthesis mark or elapsed wall time.
    key = dict(_player(who), **{k: permit[k] for k in ('turn_id', 'response_id', 'playback_epoch',
                                                       'revision', 'card_version', 'question_id')})
    pair = key['response_id'], key['playback_epoch']
    question = key['question_id']
    start, seen = clock(), set()
    for kind in ('playback_started', 'playback_done'):
        proof = await flow.player(key.copy())
        _need(_matches(proof, key) and proof.get('kind') == kind
              and type(proof.get('event_id')) is str and proof['event_id'].strip()
              and proof['event_id'] not in seen
              and type(proof.get('at_ms')) is int and start <= proof['at_ms'] <= clock())
        start = proof['at_ms']
        seen.add(proof['event_id'])
        syn = pipe.stats().synthesis
        _need(syn and (syn.response_id, syn.epoch) == pair and syn.first_sent_ms is not None
              and syn.first_sent_ms <= start and not pipe.revoked.is_set() and pipe.minimum_epoch == pair[1])
        work = dialogue._sent if kind == 'playback_done' else dialogue._active or dialogue._sent
        _need(work and work.key == pair and not work.interruption)
        if kind == 'playback_done':
            _need(any(e.get('kind') == 'sent' and e.get('response_id') == pair[0]
                      and e.get('playback_epoch') == pair[1] and e['at_ms'] <= start
                      for e in reversed(dialogue.trace)))
        if work.first_write is not None:
            _need(work.token and speech.speed.speed.receipt(work.token, kind))
        if question is not None:
            _need(work.selection and work.selection.question_id == question)
            flow.questions.apply(Event(kind, None, question, *pair),
                                 Context(False, False, False, set(), (), False), **_address(who))
            wanted = 'playing' if kind == 'playback_started' else 'waiting'
            _need(flow.questions.playback_status(question, pair) == wanted)
            if flow.individual is not None and not flow.individual.dialogue.free:
                _need(flow.individual.dialogue.playback(kind, question, key['response_id'], generation=pair[1]))
        elif flow.individual is not None and permit['kind'] in ('free','goodbye'):
            _need(flow.individual.dialogue.playback(kind, pair[0], pair[0], generation=pair[1]))
        dialogue.trace.append(dict(key, kind=kind, event_id=proof['event_id'], at_ms=start))
        if kind == 'playback_started':
            await speech.event('own_speech', clock(), **_address(who))
        else:
            # A fully played response is no longer a barge-in target. Retire
            # only this exact, already sent pair, keeping all other epochs intact.
            _need(not pipe._active and pipe._output_key == work.target)
            pipe._output_key = None
            dialogue._sent = None
            if speech.speed is not None:
                speech.speed.prime()
            if question is not None:
                await speech.event('question_delivered', clock(), **_address(who))


async def _respond(access, pipe, speech, dialogue, flow, final, clock):
    # A provider completion may change the next question once before frame zero.
    # No second submission of the underlying turn or its evidence.
    retry = await _render(access, pipe, speech, dialogue, flow, final, clock)
    if retry and flow.individual is not None and speech.published(final) and not pipe.revoked.is_set():
        if not flow.individual.dialogue.free:
            flow.individual.reselect()
        if flow.individual.row is not None or flow.individual.dialogue.free:
            if await _render(access, pipe, speech, dialogue, flow, final, clock):
                # Second invalidation drops the draft. The normal silence timer
                # stays armed while the receiver waits for a new spoken turn.
                if not flow.individual.dialogue.free:
                    flow.individual.reselect()


async def _render(access, pipe, speech, dialogue, flow, final, clock):
    _need(speech.published(final))
    state = dialogue._current()
    _need(type(state.get('prompt')) is str and state.get('final_text') == final['text'])
    inputs = {k: state[k] for k in ('question', 'clarifications', 'resolved', 'references')}
    result = await dialogue.propose(final, context=state['prompt'], **inputs)
    if not speech.published(final) or pipe.revoked.is_set():
        return
    _need(result.get('status') == 'proposed')
    authorized = await dialogue.authorize(result['draft'])
    _need(authorized.get('status') == 'authorized')
    permit = authorized['permit']
    delivery = asyncio.create_task(_receipts(flow, access.identity, pipe, speech, dialogue, permit, clock))
    play = asyncio.create_task(dialogue.play(permit))
    tasks = [play, delivery]
    retired = None
    if speech.speed is not None and speech.speed.turn == final['turn_id']:
        retired = speech.speed.retired
        tasks.append(asyncio.create_task(retired.wait()))
    try:
        async with asyncio.timeout(access.policy.playback_timeout_ms / 1000):
            pending = set(tasks)
            while play in pending or delivery in pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if retired is not None and retired.is_set():
                    # Stop just this response. The next utterance stays on this
                    # line, subject to the freshly selected mode and a real flush.
                    _need(await pipe.wait_clear())
                    return
                if delivery in done:
                    delivery.result()
                if play in done:
                    result = play.result()
                    if result.get('reason') == 'individual_reselect':
                        return True
                    _need(result.get('status') == 'synthesized')
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _receive(access, pipe, speech, dialogue, flow, clock):
    turn, response = uuid4().hex, None
    closing = False
    try:
        while not pipe.revoked.is_set():
            if response is not None and response.done():
                response.result()
                response = None
            if closing and not response and not pipe.stats().rx.queued_frames:
                # A new voiced turn can still contain a do-not-call request.
                current = speech._turn
                if current is None or not current.speech or current.turn_id in speech._finals:
                    access.live()
                    await asyncio.to_thread(access.line.hangup, access.identity.line_id)
                    return
            events = await speech.consume(turn, pipe.minimum_epoch)
            if pipe.revoked.is_set():
                break
            finals = [event for event in events if event['kind'] == 'final']
            while (message := pipe.pop_message()) is not None:
                if message.kind == 'final':
                    _need(len(finals) == 1 and (message.turn_id, message.revision, message.payload) ==
                          (turn, finals[0]['revision'], finals[0]['text']))
                else:
                    _need(message.kind == 'partial')
            for event in events:
                kind = event['kind']
                if kind == 'review':
                    raise VoiceReview('unreliable input')
                if speech.speed is not None:
                    speech.speed.event(event)
                if kind == 'speech_started':
                    # A correction or refusal can interrupt a completed survey's farewell.
                    closing = False
                if kind == 'speech_started' and response is not None:
                    # VAD already invalidated the exact target in AudioPipeline.
                    # Stop any pending wait for its player receipt as well.
                    if flow.individual is not None:
                        flow.individual.dialogue.interrupt()
                    response.cancel()
                    await asyncio.gather(response, return_exceptions=True)
                    response = None
                if kind != 'final':
                    continue
                _need(response is None and speech.published(event))
                flow.on_final(deepcopy(event))
                if flow.individual is not None and (flow.individual.dialogue.stopped
                                                   or flow.individual.closing(event['turn_id'])):
                    # RefusalStore already owns do_not_call and its cancellation.
                    if flow.individual.dialogue.stopped == 'do_not_call':
                        return
                    if not flow.individual.closing(event['turn_id']):
                        access.live()
                        await asyncio.to_thread(access.line.hangup, access.identity.line_id)
                        return
                    closing = True
                access.live()
                state = flow.view(access.identity, stopped=False)
                _need(_matches(state, {k: event[k] for k in ('turn_id', 'revision', 'playback_epoch')})
                      and state.get('final_text') == event['text'])
                if state['can_speak']:
                    response = asyncio.create_task(_respond(access, pipe, speech, dialogue, flow, event, clock))
                turn = uuid4().hex
            if not events:
                await asyncio.sleep(.005)
    finally:
        if response is not None:
            response.cancel()
            await asyncio.gather(response, return_exceptions=True)


async def _control(access, pipe, speech, clock):
    while not pipe.revoked.is_set():
        access.live()
        if pipe.stats().needs_review:
            raise VoiceReview('media needs review')
        events = await speech.event('tick', clock(), **_address(access.identity))
        if any(e['kind'] in ('review', 'hangup_requested') for e in events):
            raise VoiceReview('line outcome unconfirmed')
        await asyncio.sleep(.05)


async def conversation(access, pipe, speech, dialogue, flow, watchdog, clock):
    """RX and VAD never wait for LLM/TTS output or receiver confirmation."""
    await speech.event('answered', clock(), **_address(access.identity))
    receive = asyncio.create_task(_receive(access, pipe, speech, dialogue, flow, clock))
    control = asyncio.create_task(_control(access, pipe, speech, clock))
    try:
        done, _ = await asyncio.wait((receive, control, watchdog), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except Exception:
        raise VoiceReview('line requires reconciliation') from None
    finally:
        pipe.stop()
        # Do not cancel a recognizer that owns the input tail. VoiceCompletion
        # drains accepted frames, including a real final returned after stop.
        await asyncio.gather(receive, control, return_exceptions=True)
