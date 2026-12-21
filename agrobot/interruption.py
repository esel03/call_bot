"""Evidence for a single response, in the capture clock's milliseconds."""

from .interruption_target import PlaybackKey


class InterruptionTrace:
    def __init__(self, key: PlaybackKey, speech_started_ms: int | None):
        self.key = key
        self.speech_started_ms = speech_started_ms
        self._expected = {}
        self._at = {}
        self._audible = None
        self._completed = {}

    def worker(self, name, ended_ms):
        # A worker may have finished between capture and the VAD decision.
        if ended_ms is None:
            self._expected[name] = 'stopped'
        elif self.speech_started_ms is None:
            self._completed[name] = ended_ms
        elif ended_ms > self.speech_started_ms:
            self._expected[name] = 'stopped'
            self.mark('stopped', ended_ms, component=name)

    def captured(self, at_ms):
        if self.speech_started_ms is None and at_ms is not None:
            self.speech_started_ms = at_ms
            if self._audible is not None and self._audible < at_ms:
                self._audible = None
            for name, end in self._completed.items():
                self.worker(name, end)
            self._completed.clear()

    def mark(self, kind, at_ms, *, component=None):
        if kind in ('active', 'buffer'):
            self._expected[component] = 'stopped' if kind == 'active' else 'empty'
            return
        if type(at_ms) is not int or at_ms < 0:
            return
        if self.speech_started_ms is not None and at_ms < self.speech_started_ms:
            return
        if kind == 'audible':
            self._audible = max(self._audible or 0, at_ms)
        elif kind == self._expected.get(component):
            self._at.setdefault(component, at_ms)

    def report(self):
        start = self.speech_started_ms
        elapsed = {name: at - start for name, at in self._at.items() if start is not None}
        missing = [name for name in self._expected if name not in self._at]
        if start is None:
            missing.append('speech_started')
        return dict(key=self.key, speech_started_ms=start, at_ms=self._at.copy(),
                    elapsed_ms=elapsed, missing=missing,
                    violations=[name for name, ms in elapsed.items() if ms > 500],
                    last_audible_ms=self._audible,
                    tail_ms=None if start is None or self._audible is None else self._audible - start)
