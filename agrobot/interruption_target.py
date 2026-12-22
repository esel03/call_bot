"""Resolve an event against one immutable playback snapshot."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PlaybackKey:
    session_id: str
    turn_id: str
    response_id: str
    playback_epoch: int

    def __post_init__(self):
        for value in (self.session_id, self.turn_id, self.response_id):
            if type(value) is not str or not value.strip():
                raise ValueError('Expected a non-empty playback identifier')
        if type(self.playback_epoch) is not int or self.playback_epoch < 0:
            raise ValueError('Expected a non-negative playback epoch')


@dataclass(frozen=True, slots=True)
class TargetDecision:
    target: PlaybackKey | None
    reason: str


def resolve_interruption(active: PlaybackKey | None, event: PlaybackKey) -> TargetDecision:
    if active is None:
        return TargetDecision(None, 'no_active')
    if type(event) is not PlaybackKey:
        return TargetDecision(None, 'invalid_address')
    if event.session_id != active.session_id:
        return TargetDecision(None, 'foreign_session')
    if event.turn_id != active.turn_id:
        return TargetDecision(None, 'wrong_turn')
    if event.response_id != active.response_id:
        return TargetDecision(None, 'wrong_response')
    if event.playback_epoch < active.playback_epoch:
        return TargetDecision(None, 'stale_epoch')
    if event.playback_epoch > active.playback_epoch:
        return TargetDecision(None, 'future_epoch')
    return TargetDecision(active, 'match')


def accepts_event(active: PlaybackKey | None, event: PlaybackKey) -> bool:
    return resolve_interruption(active, event).target is not None
