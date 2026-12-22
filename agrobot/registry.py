"""Локальный реестр получателей и контактов кампаний."""

import json
from datetime import datetime, timezone
from os import PathLike

from .commands import CommandStore, bind_pending_owner, contact, decision, forbidden, utc
from .phones import normalize_phone


def _now():
    return datetime.now(timezone.utc)


class PhoneRegistry:
    def __init__(self, path: str | PathLike[str], clock=_now):
        self._clock = clock
        self._commands = CommandStore(path, clock)
        self._db = self._commands._db

    def claim(self, actor, command):
        if command.get('kind') != 'claim':
            raise ValueError('Ожидается claim')
        return self._commands.execute(actor, command)

    def release(self, actor, command):
        if command.get('kind') != 'release':
            raise ValueError('Ожидается release')
        return self._commands.execute(actor, command)

    def history(self, actor, contact_id):
        scope = dict(actor, contact_id=contact_id)
        if contact(self._db, actor, scope) is None:
            return forbidden()
        rows = self._db.execute('''SELECT claim_snapshot FROM journal WHERE contact_id=?
                                   AND claim_snapshot IS NOT NULL ORDER BY sequence''', (contact_id,))
        return [json.loads(row[0]) for row in rows]

    def admission(self, actor, contact_id):
        row = contact(self._db, actor, dict(actor, contact_id=contact_id))
        if row is None:
            return forbidden()
        return decision(row, utc(self._clock()))

    def attach(self, owner_id: str, campaign_id: str, raw_phone: str) -> tuple[int, int, bool]:
        if not all(isinstance(key, str) and key.strip() for key in (owner_id, campaign_id)):
            raise ValueError('Ожидаются непустые идентификаторы владельца и кампании')
        phone = normalize_phone(raw_phone)
        with self._db as db:
            # Получаем право записи до чтения, чтобы видеть результат предыдущего импорта.
            db.execute('BEGIN IMMEDIATE')
            return attach_in_transaction(db, owner_id, campaign_id, phone)

    def close(self) -> None:
        self._db.close()


def attach_in_transaction(db, owner_id, campaign_id, phone):
    """Прикрепить проверенный E.164 внутри BEGIN IMMEDIATE вызывающей стороны."""
    recipient = db.execute(
        'SELECT recipient_id FROM recipients WHERE owner_id=? AND phone_e164=?',
        (owner_id, phone),
    ).fetchone()
    if recipient is None:
        recipient_id = db.execute(
            'INSERT INTO recipients (owner_id, phone_e164) VALUES (?, ?)',
            (owner_id, phone),
        ).lastrowid
    else:
        recipient_id = recipient[0]

    card = db.execute(
        'SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND recipient_id=?',
        (campaign_id, recipient_id),
    ).fetchone()
    if card is not None:
        return recipient_id, card[0], False
    contact_id = db.execute(
        'INSERT INTO campaign_contacts (campaign_id, recipient_id) VALUES (?, ?)',
        (campaign_id, recipient_id),
    ).lastrowid
    bind_pending_owner(db, contact_id)
    if db.execute("""SELECT 1 FROM migration_records WHERE owner_id=? AND contact_id=?
                     AND issue<>'' AND entity IN ('calls','plans','history') LIMIT 1""",
                  (owner_id, contact_id)).fetchone():
        from .migration import recheck_attached
        recheck_attached(db, owner_id, contact_id)
    return recipient_id, contact_id, True
