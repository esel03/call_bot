"""Политика уже ответившей линии. Не выдаёт разрешений и не выбирает маршрут."""

from dataclasses import dataclass
import re


class VoiceReview(RuntimeError):
    """Call needs reconciliation. Nothing in this error is a transcript."""


def _identifier(value):
    return (type(value) is str and value == value.strip() and 0 < len(value) <= 256
            and value.isprintable())


def channel_id(value):
    """Только один безопасный сегмент ARI, без URL, нормализации или шаблонов."""
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}', value):
        raise ValueError('invalid channel identifier')
    return value


@dataclass(frozen=True, slots=True)
class LinePolicy:
    """Выбранные оператором параметры локальных движков, без путей и ключей."""

    voice: str
    stt_version: str
    llm_model: str
    llm_version: str
    tts_model: str
    tts_version: str
    threshold_ms: int
    pause_ms: int = 400
    model_timeout_ms: int = 10000
    playback_timeout_ms: int = 30000

    def __post_init__(self):
        if not all(_identifier(v) for v in (self.voice, self.stt_version, self.llm_model,
                                            self.llm_version, self.tts_model, self.tts_version)):
            raise ValueError('missing voice or model identity')
        if type(self.threshold_ms) is not int or not 7000 <= self.threshold_ms <= 10000:
            raise ValueError('silence threshold out of range')
        if (type(self.pause_ms) is not int or not 0 < self.pause_ms < self.threshold_ms
                or type(self.model_timeout_ms) is not int or self.model_timeout_ms < 1
                or type(self.playback_timeout_ms) is not int or self.playback_timeout_ms < 1):
            raise ValueError('invalid voice deadlines')


@dataclass(frozen=True, slots=True)
class LineIdentity:
    """Ключ для сверки с независимым источником разрешений приложения."""

    owner_id: str
    campaign_id: str
    run_id: str
    contact_id: str
    attempt_id: str
    line_id: str
    call_id: str
    session_id: str
    bridge_id: str
    media_id: str
    dispatch_id: str
    snapshot_id: str
    manager_id: str
    manager_version: int
    config_version: int
    plan_version: int
    revision: int
    reservation_id: str
    reservation_version: int
    claim_version: int

    def __post_init__(self):
        channel_id(self.line_id)
        channel_id(self.bridge_id)
        if (type(self.session_id) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', self.session_id)
                or self.media_id != 'media-' + self.session_id or self.media_id == self.line_id):
            raise ValueError('invalid media identity')
        for field in ('owner_id', 'campaign_id', 'run_id', 'contact_id', 'attempt_id', 'call_id',
                      'dispatch_id', 'snapshot_id', 'manager_id', 'reservation_id'):
            if not _identifier(getattr(self, field)):
                raise ValueError('incomplete call identity')
        for value in (self.manager_version, self.config_version, self.plan_version, self.revision,
                      self.reservation_version, self.claim_version):
            if type(value) is not int or value < 1:
                raise ValueError('invalid call version')


@dataclass(frozen=True, slots=True)
class LineApproval:
    """Короткая локальная аренда. Отзыв проверяется также перед каждым кадром.

    Возвращается только доверенным приложением по активному разрешению оператора,
    не конструируется на основании тела HTTP-запроса, ответа модели или звука.
    """
    identity: LineIdentity
    policy: LinePolicy
    expires_monotonic_ms: int
    recording_allowed: bool
    speech_allowed: bool
    hangup_allowed: bool
    supports_flush: bool
    local_processing: bool

    def permits(self, identity, policy, now_ms):
        return (type(self.identity) is LineIdentity and self.identity == identity
                and type(self.policy) is LinePolicy and self.policy == policy
                and all(v is True for v in (self.recording_allowed, self.speech_allowed, self.hangup_allowed,
                                            self.supports_flush, self.local_processing))
                and type(now_ms) is int and type(self.expires_monotonic_ms) is int
                and 0 <= now_ms < self.expires_monotonic_ms)
