"""Attach a checked individual map to the existing ARI state and receiver."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone

from .dual_dialogue import DualDialogue, _address, approved_reply
from .question_session import QuestionSession
from .question_state import Context, Event, Question


def _now():
    return datetime.now(timezone.utc)


class LineQuestions:
    """No media or model ownership here. Never infer delivery from synthesis."""

    def __init__(self, who, plan, dual, *, db=None, actor=None, script=None):
        if (who.manager_version != plan['manager_version'] or who.config_version != plan['config_version']
                or who.revision != plan['revision'] or dual and dual.owner != who.owner_id):
            raise ValueError('incompatible dialogue scope')
        self.who, self.db, self.actor = who, db, actor
        self.script = deepcopy(script or {})
        self.address = dict(attempt_id=who.attempt_id, line_id=who.line_id, session_id=who.session_id)
        scope = dict(campaign=who.campaign_id, contact=who.contact_id, attempt=who.attempt_id,
                     card=plan['card_version'], plan=plan['revision'], profile=who.manager_version)
        self.dialogue = DualDialogue(plan, scope=scope, dual=dual, session_id=who.session_id, channel='engine')
        self.questions = QuestionSession(owner_id=who.owner_id, campaign_id=who.campaign_id,
                                         contact_id=who.contact_id, **self.address)
        self._closed = False
        self._busy_turn = None
        self._epochs = []
        self.event = self.row = None

    def _project(self):
        old = self.questions.state
        # The previous question remains in history. Release its exact playback
        # before admitting the next candidate, including an interrupted one.
        ctx = Context(False, False, False, set(old.open_ids()), (), False)
        if old.active and old.active.status == 'waiting':
            a = old.active
            self.questions.apply(Event('processed', None, a.question_id, a.response_id, a.generation),
                                 ctx, **self.address)
        if old.answer_owner:
            self.questions.apply(Event('processed', None, *old.answer_owner), ctx, **self.address)
        if old.open_ids():
            self.questions.apply(Event('select'), ctx, **self.address)
        q = self.dialogue.selected
        self.row = None
        if not q:
            return
        table, field = _address(q['path'])
        source = {k: self.event[k] for k in ('turn_id', 'revision', 'text')}
        question = Question(q['id'], table, q['item_id'], field, source, self.event['turn_id'], 'clarification')
        self.questions.apply(Event('enqueue', question), ctx, **self.address)
        self.row = dict(question_id=q['id'], text=q['text'], table_key=table, item_id=q['item_id'],
                        field=field, source=source)

    def final(self, event):
        if (event.get('kind') != 'final' or any(event.get(k) != v for k, v in self.address.items())
                or self._closed):
            raise ValueError('foreign final')
        seen = self.dialogue._seen.get(event['turn_id'])
        if seen is not None:
            if seen != (event['revision'], event['text']):
                raise ValueError('conflicting final')
            return False
        if self.dialogue.stopped:
            if not self.dialogue.terminal_final(event['text'], turn_id=event['turn_id'],
                                               revision=event['revision']):
                return False
        else:
            self.dialogue.final(event['text'], turn_id=event['turn_id'], revision=event['revision'])
            if self.dialogue.stopped == 'busy':
                self._busy_turn = event['turn_id']
        self.event = deepcopy(event)
        self._epochs.append(event.get('playback_epoch'))
        if not self.dialogue.free:
            self._project()
        if self.dialogue.stopped == 'do_not_call' and self.db is not None:
            from .refusals import RefusalStore
            who = self.who
            receipt = RefusalStore(self.db, _now).apply_refusal(self.actor, dict(
                scope=dict(owner_id=who.owner_id, campaign_id=who.campaign_id, run_id=who.run_id),
                contact_id=int(who.contact_id), attempt_id=who.attempt_id, line_id=who.line_id,
                reason='do_not_call',
                quote=event['text'], occurred_at=_now().isoformat(),
                event_id=f'asr:dual-refusal-{who.attempt_id}-{event["turn_id"]}'))
            if receipt.get('outcome') != 'applied':
                raise ValueError('refusal requires reconciliation')
        return True

    def generate(self, backend, request, stop):
        if self.dialogue.free:
            from .dual_free import prepare, generate
            prompt = prepare(self.dialogue, request['final']['text'], self.script)
            return dict(text=generate(backend, prompt, stop), kind='free', question_id=None, references=[])
        # The LLM only sees the approved current question, never evidence IDs.
        selected = self.dialogue.selected
        if not selected or not request['clarifications']:
            raise ValueError('no approved question')
        q = request['clarifications'][0]
        if (q['question_id'], q['text']) != (selected['id'], selected['text']):
            raise ValueError('wrong selected question')
        reply = approved_reply(backend, selected, self.dialogue.plan['profile'], self.script,
                               request['final']['text'], stop)
        return dict(reply, kind='question', references=[])

    def closing(self, turn):
        return bool(turn and not self._closed and self.event and self.event['turn_id'] == turn
                    and ((turn == self._busy_turn and self.dialogue.stopped == 'busy')
                         or self.dialogue.completed_survey(turn)))

    def frame(self, permit, *, checked=False):
        if permit.get('kind') == 'goodbye':
            from .dual_free import GOODBYE
            return (self.closing(permit.get('turn_id')) and permit.get('text') == GOODBYE
                    and permit.get('question_id') is None and permit.get('references') == []
                    and self.dialogue.send_goodbye(permit['response_id'], permit['playback_epoch'],
                                                   completed_turn=permit.get('turn_id')))
        if self.dialogue.stopped:
            return False
        if self.dialogue.free:
            if permit['kind'] != 'free':
                return True  # Original question or independently authorized reference.
            identity = self.dialogue.stage_free(permit['text'], identity=permit['response_id'])
            return self.dialogue.sent(identity,permit['response_id'],generation=permit['playback_epoch'])
        if not checked and self.dialogue.before_audio():
            return False
        if not self.row or self.row['text'] != permit['text']:
            raise ValueError('unapproved question')
        if not self.dialogue.sent(permit['question_id'], permit['response_id'],
                                  generation=permit.get('playback_epoch')):
            raise ValueError('wrong response')
        return True

    def reselect(self):
        self._project()

    def update(self, view):
        if self.event is None or self.dialogue.free:
            return view
        from .dual_profile import manager_context
        voice = manager_context(self.dialogue.plan['profile'])
        prompt = str(view.get('prompt', '')) + '\n' + str(voice)
        return dict(view, question=None, clarifications=[deepcopy(self.row)] if self.row else [],
                    references=[], resolved=[], prompt=prompt, schema=self.dialogue.schema,
                    can_speak=view.get('can_speak') is True and
                    (bool(self.row) or self.closing(self.event['turn_id'])))

    def capture(self, finals):
        if not self._closed:
            self._closed = True
            snap = self.dialogue.close()
            if self.db is not None and self.dialogue.dual is not None:
                from .dual import digest
                from .dual_final import capture
                from . import completion
                # Seal the recognizer's sequence separately from the consumer's.
                # A final may have been accepted but never reached on_final.
                snap['asr_binding'] = dict(session=self.who.session_id, epochs=self._epochs.copy(),
                    finals=[dict(turn_id=turn, revision=revision, epoch=epoch, text_digest=digest(text),
                                 intact=intact) for turn, revision, epoch, text, intact in finals])
                from .storage import begin_write
                who = self.who
                # stop() freezes the state before close_input. A line_ended ARI
                # event may precede the media drain; it must not erase evidence.
                with self.db:
                    begin_write(self.db)
                    row = self.db.execute('SELECT run,job_id FROM attempts WHERE attempt_id=?',
                                          (who.attempt_id,)).fetchone()
                    active = row and completion._load(self.db, {'id': row['run']}, row, current=True)
                    if (not active or not completion._current(active)
                            or active['attempt_id'] != who.attempt_id or active['dispatch_id'] != who.dispatch_id
                            or active['reservation_id'] != who.reservation_id or active['line_id'] != who.line_id
                            or active['media_session_id'] != who.session_id or active['call_id'] != who.call_id
                            or active['input_closed'] or active['packet'] or active['voice_drained_at']):
                        raise ValueError('expired line evidence')
                    capture(self.db, self.dialogue.dual, self.dialogue.scope, snap)


def attach(flow, who, plan, dual, db, actor, script):
    from .dual_plan import session_map
    checked = session_map(plan, who=who)
    if checked is None:
        return flow
    mapped = LineQuestions(who, checked, dual, db=db, actor=actor, script=script)

    return bind_questions(flow, mapped)


def bind_questions(flow, mapped):
    """Keep the host's transcript and live authorization; bind one checked queue."""
    def turn(event):
        if mapped.final(event):
            # Existing callers keep their scoped transcript and authorizations.
            flow.on_final(event)

    if mapped.dialogue.free:
        # Keep the application-owned queue, transcript and tool checks.
        mapped.questions = flow.questions
        return replace(flow, on_final=turn, individual=mapped)
    return replace(flow, questions=mapped.questions, current=lambda: mapped.update(flow.current()),
                   on_final=turn, check_session=None, individual=mapped)
