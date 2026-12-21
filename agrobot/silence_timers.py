"""One line, one outstanding reason for a strictly overdue hangup."""

_SILENCE_EXCLUSIONS = ('own_speech', 'api_wait', 'intra_phrase_pause')
_REVIEW_EVENTS = ('delivery_unknown', 'machine_uncertain')
_EVENTS = (
    'answered', 'question_delivered', 'machine_confirmed', 'human_speech',
    'tick', 'ended', *_SILENCE_EXCLUSIONS, *_REVIEW_EVENTS,
)


class SilenceTimers:
    def __init__(self, threshold_ms=8000):
        if type(threshold_ms) is not int or not 7000 <= threshold_ms <= 10000:
            raise ValueError('threshold_ms must be an integer in [7000, 10000]')
        self._threshold_ms = threshold_ms
        self._last_ms = 0
        self._invalid_through = -1
        self._closed = False
        self._api_calls = set()
        self.reason = None
        self.start_ms = None

    def api_wait(self, call_id, waiting):
        if waiting:
            self._api_calls.add(call_id)
            if self.reason == 'hangup_silence':
                self.reason = self.start_ms = None
        else:
            self._api_calls.discard(call_id)

    def voice_activity(self, now_ms):
        """Voiced input rules out silence, not a confirmed machine."""
        if not self._closed and self.reason == 'hangup_silence' and now_ms >= self.start_ms:
            self.reason = self.start_ms = None

    def handle(self, event, now_ms, *, segment_start_ms=None):
        """The caller orders simultaneous cancellations before tick."""
        if not isinstance(event, str) or event not in _EVENTS:
            raise ValueError('unknown event')
        if type(now_ms) is not int or now_ms < self._last_ms:
            raise ValueError('now_ms must be a nonnegative, nondecreasing integer')
        if event == 'machine_confirmed':
            if type(segment_start_ms) is not int or not 0 <= segment_start_ms <= now_ms:
                raise ValueError('invalid machine segment start')
        elif segment_start_ms is not None:
            raise ValueError('unexpected segment start')

        self._last_ms = now_ms
        if self._closed:
            return None
        if event == 'ended':
            self._closed = True
            self.reason = self.start_ms = None
        elif event == 'machine_confirmed':
            if segment_start_ms <= self._invalid_through:
                return None
            if self.reason == 'hangup_machine' and segment_start_ms <= self.start_ms:
                return None
            self.reason, self.start_ms = 'hangup_machine', segment_start_ms
        elif event == 'question_delivered':
            if not self._api_calls and self.reason != 'hangup_machine' and now_ms > self._invalid_through:
                self.reason, self.start_ms = 'hangup_silence', now_ms
        elif event == 'human_speech' or event in _REVIEW_EVENTS:
            self._invalid_through = now_ms
            self.reason = self.start_ms = None
            if event in _REVIEW_EVENTS:
                return 'review'
        elif event in _SILENCE_EXCLUSIONS:
            self.voice_activity(now_ms)
        elif event == 'tick' and self.reason and now_ms - self.start_ms > self._threshold_ms:
            self._closed = True
            return self.reason
        return None
