"""Session-local audio queues driven only by caller-supplied milliseconds."""

from collections import deque
from dataclasses import dataclass, field

from .interruption_target import PlaybackKey


def require_int(value: int, name: str, minimum: int) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError(f'{name} must be an integer >= {minimum}')


@dataclass(frozen=True, slots=True)
class Frame:
    sequence: int
    pcm: bytes
    duration_ms: int
    received_ms: int | None = None
    targets: tuple[PlaybackKey, ...] = ()
    minimum_epoch: int = 0

    def __post_init__(self):
        require_int(self.sequence, 'sequence', 0)
        if type(self.pcm) is not bytes or not self.pcm:
            raise ValueError('pcm must be nonempty bytes')
        require_int(self.duration_ms, 'duration_ms', 1)


@dataclass(frozen=True, slots=True)
class BufferStats:
    queued_frames: int
    queued_ms: int
    peak_frames: int
    peak_ms: int
    dropped_frames: int
    last_loss_range: tuple[int, int] | None
    oldest_age_ms: int | None
    stalled: bool


@dataclass(slots=True)
class _Queue:
    frames: deque[tuple[Frame, int]] = field(default_factory=deque)
    queued_ms: int = 0
    peak_frames: int = 0
    peak_ms: int = 0
    progress_ms: int = 0
    dropped_frames: int = 0
    last_loss_range: tuple[int, int] | None = None
    last_push_failed: bool = False

    def drop(self, first, last):
        self.dropped_frames += last - first + 1
        previous = self.last_loss_range
        if self.last_push_failed and previous and first == previous[1] + 1:
            first = previous[0]
        self.last_loss_range = (first, last)
        self.last_push_failed = True

    def pop(self, now_ms):
        if not self.frames:
            return None
        frame, _ = self.frames.popleft()
        self.queued_ms -= frame.duration_ms
        self.progress_ms = now_ms
        return frame


class AudioBuffers:
    def __init__(self, max_frames: int, max_audio_ms: int, stall_ms: int):
        require_int(max_frames, 'max_frames', 1)
        require_int(max_audio_ms, 'max_audio_ms', 1)
        require_int(stall_ms, 'stall_ms', 1)
        self._max_frames = max_frames
        self._max_audio_ms = max_audio_ms
        self._stall_ms = stall_ms
        self._queues = {'rx': _Queue(), 'tx': _Queue()}
        self._now_ms = 0
        self._tx_ready_ms = 0

    def _queue(self, direction):
        if type(direction) is not str or direction not in self._queues:
            raise ValueError('direction must be rx or tx')
        return self._queues[direction]

    def _advance(self, now_ms):
        require_int(now_ms, 'now_ms', self._now_ms)
        self._now_ms = now_ms

    def push(self, direction: str, frame: Frame, now_ms: int) -> bool:
        queue = self._queue(direction)
        if type(frame) is not Frame:
            raise ValueError('frame must be a Frame')
        self._advance(now_ms)
        total_ms = queue.queued_ms + frame.duration_ms
        if len(queue.frames) >= self._max_frames or total_ms > self._max_audio_ms:
            queue.drop(frame.sequence, frame.sequence)
            return False
        if not queue.frames:
            queue.progress_ms = now_ms
        queue.frames.append((frame, now_ms))
        queue.queued_ms = total_ms
        queue.peak_frames = max(queue.peak_frames, len(queue.frames))
        queue.peak_ms = max(queue.peak_ms, total_ms)
        queue.last_push_failed = False
        return True

    def pop_rx(self, now_ms: int) -> Frame | None:
        self._advance(now_ms)
        return self._queues['rx'].pop(now_ms)

    def pop_tx(self, now_ms: int) -> Frame | None:
        self._advance(now_ms)
        if now_ms < self._tx_ready_ms:
            return None
        frame = self._queues['tx'].pop(now_ms)
        if frame is not None:
            self._tx_ready_ms = now_ms + frame.duration_ms
        return frame

    def tx_sent(self, sent_ms, duration_ms):
        # A blocked transport must not accumulate credit for a burst.
        require_int(duration_ms, 'duration_ms', 1)
        self._advance(sent_ms)
        self._tx_ready_ms = sent_ms + duration_ms

    def tx_delay_ms(self, now_ms):
        self._advance(now_ms)
        if self._queues['tx'].frames:
            return max(0, self._tx_ready_ms - now_ms)
        return None

    def tx_gap(self, first, last):
        require_int(first, 'first', 0)
        require_int(last, 'last', first)
        self._queues['tx'].drop(first, last)

    def clear(self, direction):
        queue = self._queue(direction)
        queue.frames.clear()
        queue.queued_ms = 0
        queue.last_push_failed = False
        if direction == 'tx':
            self._tx_ready_ms = 0

    def stats(self, direction: str, now_ms: int) -> BufferStats:
        queue = self._queue(direction)
        self._advance(now_ms)
        return BufferStats(
            queued_frames=len(queue.frames), queued_ms=queue.queued_ms,
            peak_frames=queue.peak_frames, peak_ms=queue.peak_ms,
            dropped_frames=queue.dropped_frames, last_loss_range=queue.last_loss_range,
            oldest_age_ms=now_ms - queue.frames[0][1] if queue.frames else None,
            stalled=bool(queue.frames) and now_ms - queue.progress_ms >= self._stall_ms,
        )
