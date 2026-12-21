"""Сверка всех свидетельств одного намерения, независимо от порядка доставки."""

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Intent:
    source: str
    idempotency_key: str
    call_id: str
    tool_call_ids: tuple[str, ...]
    resource: str
    input_fingerprint: str


@dataclass(frozen=True)
class Evidence:
    source: str
    idempotency_key: str
    call_id: str
    tool_call_id: str
    resource: str
    input_fingerprint: str
    status: str
    external_id: str | None
    http_status: int | None = None


@dataclass(frozen=True)
class Decision:
    state: str
    external_id: str | None
    duplicates: int
    rejected: int
    late: bool


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def reconcile(intent: Intent, evidence: Iterable[Evidence], *, call_ended: bool = False) -> Decision:
    if not isinstance(intent, Intent) or type(call_ended) is not bool:
        raise ValueError('intent or call_ended')
    fields = ('source', 'idempotency_key', 'call_id', 'resource', 'input_fingerprint')
    ids = intent.tool_call_ids
    if (not all(_nonblank(getattr(intent, k)) for k in fields)
            or not isinstance(ids, tuple) or not ids or not all(map(_nonblank, ids))
            or len(set(ids)) != len(ids)):
        raise ValueError('invalid intent identifiers')

    confirmed = set()
    duplicates = rejected = 0
    for row in evidence:
        if (not isinstance(row, Evidence) or row.tool_call_id not in ids
                or any(getattr(row, k) != getattr(intent, k) for k in fields)):
            rejected += 1
            continue
        code = row.http_status
        if code is not None and not (type(code) is int and 200 <= code < 300 and code not in (204, 205, 206)):
            continue
        result = row.external_id
        if (row.status != 'completed' or not _nonblank(result) or not result.isprintable()
                or result in ids or result in (intent.idempotency_key, intent.call_id)):
            continue
        if result in confirmed:
            duplicates += 1
        confirmed.add(result)

    if len(confirmed) != 1:
        return Decision('conflict' if confirmed else 'unknown', None, duplicates, rejected, False)
    return Decision('confirmed', confirmed.pop(), duplicates, rejected, call_ended)
