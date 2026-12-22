"""Сроки сверки захвата и ожидания финала ASR. Метки в мс, настройки в с."""


def _deadline_ms(start_ms: int, timeout_s: int) -> int:
    if type(timeout_s) is not int or timeout_s <= 0:
        raise ValueError('timeout_s должен быть положительным целым')
    return start_ms + timeout_s * 1000


def reservation_deadline(
    *, acquired_ms: int, last_activity_ms: int | None, now_ms: int, timeout_s: int = 60
) -> tuple[int, bool]:
    """Вернуть срок и необходимость сверки, не решая вопрос об освобождении."""
    start_ms = acquired_ms if last_activity_ms is None else last_activity_ms
    deadline_ms = _deadline_ms(start_ms, timeout_s)
    return deadline_ms, now_ms >= deadline_ms


def asr_deadline(
    *, ended_ms: int, now_ms: int, final_received_ms: int | None, timeout_s: int = 3
) -> tuple[int, str]:
    """Оценить финал последнего принятого хода по времени его получения."""
    deadline_ms = _deadline_ms(ended_ms, timeout_s)
    if final_received_ms is not None and final_received_ms <= deadline_ms:
        return deadline_ms, 'received'
    if now_ms >= deadline_ms:
        return deadline_ms, 'review'
    return deadline_ms, 'waiting'
