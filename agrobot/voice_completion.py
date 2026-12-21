"""Связь одного владельца звука с подтверждённым поколением вызова."""

import asyncio
from uuid import uuid4

from . import completion
from .commands import utc
from .dispatch import register_voice, unregister_voice
from .operation_input import active_card, origin, require
from .storage import begin_write, handoff


_HEARTBEAT_SECONDS = 10


class VoiceCompletion:
    def __init__(self, db, actor, scope, speech, reads):
        loop = asyncio.get_running_loop()
        self.db, self.actor = db, actor.copy()
        self.speech, self.reads = speech, reads
        self.capture_receipt = None
        self.input_sent = False
        self._draining = False
        self.finished = None
        pipe = speech._pipe
        require(not speech._ended and not pipe.revoked.is_set() and pipe.completion is None, 'inactive_voice')
        with handoff:
            with db:
                begin_write(db)
                source = origin(db, actor, scope)
                require(source and all(source[k] == speech._address[k] for k in ('attempt_id', 'line_id')),
                        'foreign_voice')
                active_card(db, source)
                row = completion._load(db, {'id': source['run']}, source, current=True)
                require(row and completion._current(row) and row['attempt_id'] == source['attempt_id']
                        and not row['voice_drained_at'] and not row['input_closed']
                        and not row['media_session_id'], 'inactive_voice')
                self.address = dict(completion._key(row), **speech._address, call_id=row['call_id'])
                self.dispatch_id = row['dispatch_id']
                db.execute('''UPDATE reservation_progress SET media_session_id=:session_id WHERE run=:run
                              AND reservation_id=:reservation_id AND admission_version=:admission_version''',
                           dict(row, session_id=speech._address['session_id']))
            register_voice(db, self.dispatch_id, pipe)
            pipe.completion = self
            self._pulse = loop.create_task(self._heartbeat())

    def _send(self, kind, *, stamp=None, accepted_final=None, **fields):
        received = stamp or utc(completion._now())
        event = dict(self.address, kind=kind, event_id=uuid4().hex, occurred_at=received, **fields)
        return completion._apply(self.db, self.actor, event, received, accepted_final=accepted_final)

    async def _heartbeat(self):
        while not self.speech._ended:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            if self.speech._pipe.revoked.is_set() or self._send('heartbeat')['outcome'] != 'applied':
                return

    def freeze(self, now_ms, last_sequence):
        self.last_sequence = last_sequence
        self._pulse.cancel()
        self.finished = asyncio.create_task(self._finish(now_ms))
        # Снять привязку и при отмене до первого запуска корутины.
        self.finished.add_done_callback(self._unregister)

    def _unregister(self, task):
        unregister_voice(self.db, self.dispatch_id, self.speech._pipe)

    def input_pending(self, due_at):
        # stop() синхронно закрывает диалог до запуска _finish. Затем не ждём
        # зависшего распознавания: приоритет только у уже принятого финала.
        if not self._draining:
            return True
        speech = self.speech
        received = speech._final_received_at
        return (received is not None and received <= due_at and not speech._loss
                and speech.intact(next(reversed(speech._started.copy()), None)))

    def capture(self, *, view, questions):
        receipt = completion.capture(self.db, self.actor, self.address, view=view, questions=questions)
        self.capture_receipt = receipt.copy()
        return receipt

    def close_input(self):
        """Весь принятый хвост прошёл VAD. Не ждать зависшего STT для фиксации адреса."""
        if self.input_sent:
            return
        speech = self.speech
        turn = speech._turn
        target = turn.turn_id if turn else None
        epoch = turn.playback_epoch if turn else speech._pipe.minimum_epoch
        final = None
        if speech._loss or not turn and self.last_sequence >= 0:
            state = 'input_loss'
        elif self.last_sequence < 0:
            state = 'no_input'
        elif turn.failed:
            state = 'conflict'
        elif not speech._started:
            state = 'no_speech'
        else:
            # Тишина в следующем окне не заменяет последний голосовой ход.
            target = next(reversed(speech._started))
            state = 'conflict' if target in speech._failed_turns else 'speech'
            if state == 'speech' and speech.intact(target):
                _, epoch, _, text, revision = speech._finals[target]
                final = dict(text=text, revision=revision, occurred_at=speech._final_received_at)
        receipt = self._send('input_closed', last_sequence=self.last_sequence, state=state,
                             turn_id=target, playback_epoch=epoch, accepted_final=final)
        self.input_sent = receipt['outcome'] in ('applied', 'duplicate')

    def final(self, turn_id, epoch, revision, text, received):
        if self.input_sent:
            self._send('final', stamp=received, turn_id=turn_id, playback_epoch=epoch,
                       revision=revision, text=text)

    async def _finish(self, now_ms):
        self._draining = True
        # Отмена чтения сети не должна задерживать досылку уже принятого звука.
        if self.reads is not None:
            await asyncio.gather(self.speech.finish(now_ms), self.reads.close())
        else:
            await self.speech.finish(now_ms)
        await self.speech._pipe.wait_drained()
        return self._send('voice_drained')
