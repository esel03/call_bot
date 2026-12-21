"""Pure classification of a suggestion against its original speech and current draft."""
from dataclasses import dataclass
from decimal import Decimal
import re


@dataclass(frozen=True)
class Address:
    owner_id: str
    campaign_id: str
    contact_id: str
    attempt_id: str
    session_id: str
    line_id: str
    request_id: str
    turn_id: str
    revision: int
    table_key: str
    item_id: str
    field: str
    draft_version: int

    @property
    def target(self):
        return (self.owner_id, self.campaign_id, self.contact_id, self.attempt_id,
                self.session_id, self.line_id, self.table_key, self.item_id, self.field)

    def __post_init__(self):
        if any(type(x) is not str or not x.strip() for x in (*self.target, self.request_id, self.turn_id)):
            raise ValueError('Missing draft address')
        if any(type(n) is not int or n < 0 for n in (self.revision, self.draft_version)):
            raise ValueError('Invalid draft version')


@dataclass(frozen=True)
class Request:
    address: Address
    fragment: str
    value_type: type

    @property
    def price_parts(self):
        text = self.fragment.casefold().removesuffix('.')
        amount, _, suffix = text.partition(' за ')
        currency = '₽' if amount.endswith((' рублей', ' рубля', ' рубль', ' руб', ' ₽')) else None
        basis = {'тонну': 'т', 'партию': 'партия'}.get(suffix)
        return currency, basis

    @property
    def unit(self):
        if self.address.field == 'volume':
            text = self.fragment.casefold().rstrip('.')
            if text.endswith(' кг'):
                return 'кг'
            if text.endswith((' тонн', ' тонна', ' тонны')):
                return 'т'
        if self.address.field == 'price':
            currency, basis = self.price_parts
            if currency and basis:
                return f'{currency}/{basis}'
        return None


@dataclass(frozen=True)
class Proposal:
    address: Address
    value: str | int | float | bool
    source_start: int
    source_end: int
    quote: str

    def __eq__(self, other):
        if not isinstance(other, Proposal):
            return NotImplemented
        # A seen True must not suppress 1, including in the offsets.
        return (self.address == other.address and self.quote == other.quote
                and type(self.value) is type(other.value) and self.value == other.value
                and type(self.source_start) is type(other.source_start) and self.source_start == other.source_start
                and type(self.source_end) is type(other.source_end) and self.source_end == other.source_end)


@dataclass(frozen=True)
class Snapshot:
    address: Address
    current_value: str | int | float | bool | None
    confirmed: bool
    ended: bool
    seen: frozenset[Proposal]
    current_unit: str | None = None


def supported(fragment, value, start, end, quote, *, field):
    if (type(fragment) is not str or type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(fragment) or type(quote) is not str
            or quote != fragment[start:end] or not quote.strip()):
        return False
    if field == 'vat':
        text = quote.casefold().replace('ё', 'е')
        statement = fragment.casefold().replace('ё', 'е').removesuffix('.')
        if value == 'без НДС':
            return statement == text == 'без ндс'
        return (value == 'включён' and statement in ('ндс включен', 'включен')
                and text in (statement, 'включен'))
    if type(value) is bool:
        return quote.lower() == ('да' if value else 'нет')
    if type(value) is str:
        return value == quote
    if type(value) not in (int, float):
        return False
    if (re.search(r'(?:[\w+−-]|\d[., ])$', fragment[:start])
            or re.match(r'(?:\w|[., ]\d)', fragment[end:])):
        return False
    return bool(re.fullmatch(r'-?[0-9]+(?: [0-9]{3})*(?:[.,][0-9]+)?', quote)
                and Decimal(quote.replace(' ', '').replace(',', '.')) == Decimal(str(value)))


def classify_proposal(request: Request, proposal: Proposal, snapshot: Snapshot) -> str:
    original, current = request.address, snapshot.address
    if proposal.address != original or current.target != original.target:
        return 'foreign'
    if type(proposal.value) is not request.value_type or not supported(
            request.fragment, proposal.value, proposal.source_start, proposal.source_end, proposal.quote,
            field=original.field):
        return 'invalid'
    if proposal in snapshot.seen:
        return 'duplicate'
    if snapshot.ended:
        return 'ended'
    if current != original:
        return 'stale'
    if snapshot.confirmed:
        # JSON numbers compare by magnitude, but booleans are not numbers.
        if (isinstance(snapshot.current_value, bool) != isinstance(proposal.value, bool)
                or snapshot.current_value != proposal.value):
            return 'conflict'
        if snapshot.current_unit:
            unit = snapshot.current_unit.strip().casefold()
            if original.field == 'price':
                currency, _, basis = unit.partition('/')
                if currency == 'rub':
                    currency = '₽'
                spoken_currency, spoken_basis = request.price_parts
                if currency and spoken_currency and currency != spoken_currency:
                    return 'conflict'
                if basis and spoken_basis and basis != spoken_basis:
                    return 'conflict'
            elif request.unit and unit != request.unit:
                return 'conflict'
    return 'eligible'
