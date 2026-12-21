"""Срок от отправки одного REST-чтения, без привязки к часам транспорта."""

WAIT_PHRASE = 'Секунду, уточню информацию'


class ReadDeadline:
    def __init__(self, tool_call_id: str, sent_ms: int, *, timeout_ms: int = 3000):
        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
            raise ValueError('tool_call_id')
        if type(sent_ms) is not int or sent_ms < 0:
            raise ValueError('sent_ms')
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 3000:
            raise ValueError('timeout_ms')
        self._tool_call_id = tool_call_id
        self._sent_ms = self._last_ms = sent_ms
        self._deadline_ms = sent_ms + timeout_ms
        self._state = 'pending'
        self._prompt_emitted = False

    @property
    def tool_call_id(self):
        return self._tool_call_id

    @property
    def deadline_ms(self):
        return self._deadline_ms

    @property
    def state(self):
        return self._state

    @property
    def prompt_emitted(self):
        return self._prompt_emitted

    def advance(self, now_ms, *, event='tick', active=True, speaking=False):
        """prompt — решение запросить связку, не квитанция о доставке."""
        if type(now_ms) is not int or now_ms < self._last_ms:
            raise ValueError('now_ms')
        if type(event) is not str or event not in ('tick', 'response', 'cancel'):
            raise ValueError('event')
        if type(active) is not bool or type(speaking) is not bool:
            raise ValueError('activity')
        self._last_ms = now_ms
        if self._state != 'pending':
            return ()
        if now_ms >= self._deadline_ms:
            self._state = 'timed_out'
            return ('timeout',)
        if event != 'tick':
            self._state = 'completed' if event == 'response' else 'cancelled'
            return (self._state,)
        if active and not speaking and not self._prompt_emitted and now_ms - self._sent_ms > 1000:
            self._prompt_emitted = True
            return ('prompt',)
        return ()
