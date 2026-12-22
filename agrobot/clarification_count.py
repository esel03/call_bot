"""Завершённые неудачные переспросы одного поля в одной попытке."""
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class ClarificationEvent:
    question_id: str
    position: str
    field: str
    kind: Literal['initial', 'retry']
    outcome: Literal['failed', 'answered', 'interrupted', 'pending']


@dataclass(frozen=True)
class ClarificationCount:
    count: int
    threshold_reached: bool


def count_clarifications(
    events: Iterable[ClarificationEvent], *, position: str, field: str
) -> ClarificationCount:
    failed = set()
    excluded = set()
    for event in events:
        if event.position != position or event.field != field:
            continue
        if event.kind == 'initial' or event.outcome in ('interrupted', 'answered'):
            excluded.add(event.question_id)
        elif event.kind == 'retry' and event.outcome == 'failed':
            failed.add(event.question_id)
    count = len(failed - excluded)
    return ClarificationCount(count=count, threshold_reached=count >= 2)
