"""Versioned contracts for the campaign controller and its transport boundaries."""
from copy import deepcopy
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agrobot.funnel import validate_funnel
from agrobot.collection import collection_routes
from agrobot.schema import validate_schema


Identifier = Annotated[str, Field(min_length=1, max_length=256, pattern=r'^\S+$')]
Version = Annotated[int, Field(ge=0)]
NonNegative = Annotated[int, Field(ge=0)]
JSONScalar = str | int | float | bool | None
RefusalReason = Literal['non_target', 'do_not_call']
Status = Literal['open', 'complete', 'refused', 'manager_review']


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, allow_inf_nan=False)


class CallScope(StrictModel):
    owner_id: Identifier
    manager_id: Identifier
    campaign_id: Identifier
    snapshot_id: Identifier
    attempt_id: Identifier
    mode: Literal['live', 'browser_test']
    session_id: Identifier | None = None
    contact_id: Annotated[int, Field(gt=0)] | None = None
    recipient_id: Annotated[int, Field(gt=0)] | None = None
    run_id: Identifier | None = None
    job_id: Identifier | None = None
    line_id: Identifier | None = None
    call_id: Identifier | None = None
    reservation_id: Identifier | None = None
    reservation_version: Version | None = None
    admission_version: Version | None = None
    claim_version: Version | None = None
    plan_version: Version | None = None
    config_version: Version | None = None
    manager_version: Version | None = None
    base_card_version: Version = 0
    missing_reasons: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode='after')
    def binding(self):
        live_fields = ('contact_id', 'recipient_id', 'run_id', 'job_id', 'line_id', 'call_id',
                       'reservation_id', 'reservation_version', 'admission_version',
                       'claim_version', 'plan_version')
        if self.mode == 'browser_test':
            if not self.session_id or any(getattr(self, name) is not None for name in live_fields):
                raise ValueError('Browser test cannot use an actual contact, reservation or line')
        elif self.session_id and any(getattr(self, name) is None for name in
                                      ('contact_id', 'run_id', 'job_id', 'line_id', 'reservation_id',
                                       'reservation_version', 'claim_version', 'plan_version')):
            raise ValueError('Media session requires the admitted live scope')
        return self


class CampaignSnapshot(StrictModel):
    owner_id: Identifier
    manager_id: Identifier
    campaign_id: Identifier
    snapshot_id: Identifier
    config_version: Version
    manager_version: Version
    kb_versions: dict[str, Version] = Field(default_factory=dict)
    profile: dict[str, Any]
    blocks: dict[str, dict[str, Any]]
    rights: dict[str, Any] = Field(default_factory=dict)
    delivery: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode='after')
    def configuration(self):
        if set(self.blocks) != {'dialogue', 'schema', 'funnel', 'actions', 'delivery'}:
            raise ValueError('Exactly five campaign blocks are required')
        validate_schema(self.blocks['schema'])
        validate_funnel(self.blocks['schema'], self.blocks['funnel'])
        collection_routes(self.blocks)
        return self

    @classmethod
    def from_view(cls, view: dict, scope: CallScope):
        """Adapt the previous publication view without dropping its pinned versions."""
        values = {key: deepcopy(value) for key, value in view.items() if key in cls.model_fields}
        values.setdefault('owner_id', scope.owner_id)
        values.setdefault('snapshot_id', scope.snapshot_id)
        return cls.model_validate(values)


class SessionOpened(StrictModel):
    scope: CallScope
    snapshot: CampaignSnapshot
    contact_context: dict[str, Any] = Field(default_factory=dict)
    voice_profile: dict[str, Any] = Field(default_factory=dict)
    started_at: str

    @model_validator(mode='after')
    def context(self):
        validate_binding(self.scope, self.snapshot)
        if not self.scope.session_id or datetime.fromisoformat(self.started_at).utcoffset() is None:
            raise ValueError('Session requires a bound scope and an aware clock')
        return self


def validate_binding(scope: CallScope, snapshot: CampaignSnapshot):
    if any(getattr(scope, key) != getattr(snapshot, key) for key in
           ('owner_id', 'manager_id', 'campaign_id', 'snapshot_id')):
        raise ValueError('Snapshot and scope mismatch')
    for key in ('config_version', 'manager_version'):
        if getattr(scope, key) is not None and getattr(scope, key) != getattr(snapshot, key):
            raise ValueError('Snapshot version mismatch')


class FieldAddress(StrictModel):
    table_key: Identifier | None = None
    item_id: Identifier | None = None
    field_key: Identifier

    @model_validator(mode='after')
    def address(self):
        if (self.table_key is None) != (self.item_id is None):
            raise ValueError('Field address needs both table_key and item_id')
        if any('/' in v for v in (self.table_key, self.item_id, self.field_key) if v is not None):
            raise ValueError('Slash is not legal in field addresses')
        return self

    def path(self):
        return '/'.join(k for k in (self.table_key, self.item_id, self.field_key) if k is not None)


class FinalTranscript(StrictModel):
    scope: CallScope
    turn_id: Identifier
    capture_epoch: NonNegative = 0
    revision: NonNegative = 0
    text: Annotated[str, Field(max_length=8192)]
    transcript_ref: Identifier
    speaker: Literal['contact'] = 'contact'
    started_ms: NonNegative | None = None
    ended_ms: NonNegative | None = None

    @model_validator(mode='after')
    def timing(self):
        if self.started_ms is not None and self.ended_ms is not None and self.ended_ms < self.started_ms:
            raise ValueError('Reversed transcript span')
        return self


class EvidenceRef(StrictModel):
    evidence_id: Identifier
    kind: Literal['transcript_quote', 'speech_delivery', 'knowledge_fragment', 'external_page',
                  'tool_receipt', 'imported_field', 'prior_fact']
    scope: CallScope
    transcript_ref: Identifier | None = None
    turn_id: Identifier | None = None
    start_char: NonNegative | None = None
    end_char: NonNegative | None = None
    quote: str | None = None
    # A model-interpreted assent is tied to the exact delivered readback.
    # Older captures without this field retain their original proof semantics.
    assent_for: Identifier | None = None
    semantic_field: str | None = None
    semantic_value: JSONScalar = None
    response_id: Identifier | None = None
    playback_epoch: NonNegative | None = None
    segment_index: NonNegative | None = None
    evidence_ref: str | None = None
    tool_call_id: Identifier | None = None
    source_ref: str | None = None
    source_id: str | None = None
    version: Version | None = None
    document_id: str | None = None
    locator: str | None = None
    content_ref: str | None = None
    page_id: Identifier | int | None = None
    title: str | None = None
    url: str | None = None
    excerpt_ref: str | None = None
    receipt_id: Identifier | None = None
    result_ref: str | None = None
    external_id: str | None = None
    import_id: str | None = None
    source_row_ref: str | None = None
    field_key: str | None = None
    card_version: Version | None = None
    fact_id: str | None = None

    @model_validator(mode='after')
    def proof(self):
        if self.assent_for is not None and self.kind != 'transcript_quote':
            raise ValueError('Assent requires a literal transcript span')
        if self.semantic_field is not None and (self.kind != 'transcript_quote' or self.semantic_value is None):
            raise ValueError('Semantic field mapping requires a literal transcript span and a value')
        if self.kind == 'transcript_quote':
            if not (self.transcript_ref and self.turn_id and self.quote and
                    self.start_char is not None and self.end_char is not None and
                    self.end_char - self.start_char == len(self.quote)):
                raise ValueError('A transcript proof requires an exact Unicode character span')
        elif self.kind == 'speech_delivery':
            if not self.response_id or self.playback_epoch is None or not self.evidence_ref:
                raise ValueError('Delivery proof requires a response, epoch and transport reference')
        elif self.kind == 'tool_receipt' and (not self.tool_call_id or not self.receipt_id):
            raise ValueError('Tool receipt provenance requires the intent and receipt IDs')
        return self


class Observation(StrictModel):
    observation_id: Identifier
    address: FieldAddress
    value: JSONScalar
    status: Literal['candidate', 'confirmed', 'disputed', 'revoked']
    evidence_refs: list[Identifier]
    turn_id: Identifier
    question_id: Identifier
    base_card_version: Version
    supersedes: Identifier | None = None

    @model_validator(mode='after')
    def source(self):
        if not self.evidence_refs or len(self.evidence_refs) != len(set(self.evidence_refs)):
            raise ValueError('Observation requires distinct evidence references')
        if self.status == 'confirmed' and self.value is None:
            raise ValueError('Unknown value cannot be confirmed')
        return self


class SpeechResponse(StrictModel):
    scope: CallScope
    response_id: Identifier
    turn_id: Identifier
    playback_epoch: NonNegative
    question_id: Identifier | None = None
    state_version: Version
    text: Annotated[str, Field(min_length=1, max_length=1000)]
    sources: list[str] = Field(default_factory=list)
    terminal: bool = False


class PlaybackObservation(StrictModel):
    scope: CallScope
    response_id: Identifier
    playback_epoch: NonNegative
    status: Literal['delivered', 'interrupted', 'unknown', 'partial']
    delivered_text: str = ''
    segment_index: NonNegative | None = None
    delivered_at_ms: NonNegative | None = None
    evidence_ref: str | None = None


class ToolIntent(StrictModel):
    tool_call_id: Identifier
    scope: CallScope
    turn_id: Identifier
    tool_id: Identifier
    mode: Literal['read', 'write']
    inputs: dict[str, JSONScalar]
    consent_ref: Identifier | None = None
    idempotency_key: Identifier | None = None
    deadline_ms: Annotated[int, Field(gt=0, le=3000)] = 3000

    @model_validator(mode='after')
    def consent(self):
        if self.mode == 'write' and not (self.consent_ref and self.idempotency_key):
            raise ValueError('Write requires consent and an idempotency key')
        return self


class ToolReceipt(StrictModel):
    receipt_id: Identifier
    tool_call_id: Identifier
    scope: CallScope
    mode: Literal['read', 'write']
    outcome: Literal['succeeded', 'conflict', 'rejected', 'timeout', 'unknown', 'forbidden']
    external_id: Identifier | None = None
    result: dict[str, Any] | None = None
    result_ref: str | None = None
    source_refs: list[str] = Field(default_factory=list)
    operation_key: str | None = None
    request_fingerprint: str | None = None
    reason: str | None = None

    @model_validator(mode='after')
    def success(self):
        if self.mode == 'write' and self.outcome == 'succeeded' and not self.external_id:
            raise ValueError('A successful write requires a confirmed external ID')
        return self


class DialogueEffect(StrictModel):
    kind: Literal['speech', 'clarification', 'read', 'prepare_write', 'write', 'refusal',
                  'callback', 'finish', 'review']
    scope: CallScope
    effect_id: Identifier
    turn_id: Identifier
    question_id: Identifier | None = None
    state_version: Version
    intent: ToolIntent | None = None
    refusal_reason: RefusalReason | None = None
    callback_at: str | None = None
    evidence_refs: list[Identifier] = Field(default_factory=list)
    text: str | None = None

    @model_validator(mode='after')
    def effect(self):
        if self.kind in ('read', 'write') and (self.intent is None or self.intent.scope != self.scope or
                                               self.intent.turn_id != self.turn_id or self.intent.mode != self.kind):
            raise ValueError('Tool effect and intent do not match')
        if self.kind == 'refusal' and (not self.refusal_reason or not self.evidence_refs):
            raise ValueError('Refusal requires evidence and reason')
        if self.kind == 'callback' and (not self.callback_at or not self.evidence_refs):
            raise ValueError('Callback requires a confirmed time and evidence')
        return self


class DialogueCapture(StrictModel):
    scope: CallScope
    snapshot_id: Identifier
    base_card_version: Version
    card: dict[str, Any]
    observations: list[Observation] = Field(default_factory=list)
    evidence: list[EvidenceRef] = Field(default_factory=list)
    transcripts: list[FinalTranscript] = Field(default_factory=list)
    playback: list[PlaybackObservation] = Field(default_factory=list)
    speech: list[SpeechResponse] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    refusal_reason: RefusalReason | None = None
    callback_at: str | None = None
    status: Status = 'open'
    tool_receipts: list[ToolReceipt] = Field(default_factory=list)
    callback_evidence_refs: list[Identifier] = Field(default_factory=list)
    refusal_evidence_refs: list[Identifier] = Field(default_factory=list)
    busy_reported: bool = False
    busy_evidence_refs: list[Identifier] = Field(default_factory=list)

    @model_validator(mode='after')
    def invariant(self):
        if self.scope.snapshot_id != self.snapshot_id:
            raise ValueError('Capture and scope use different snapshots')
        for item in self.evidence + self.transcripts + self.playback + self.speech + self.tool_receipts:
            if item.scope != self.scope:
                raise ValueError('Foreign evidence in capture')
        reference_ids = {ref.evidence_id for ref in self.evidence}
        if len(reference_ids) != len(self.evidence):
            raise ValueError('Duplicate evidence IDs')
        if any(not set(obs.evidence_refs) <= reference_ids for obs in self.observations):
            raise ValueError('Unresolvable observation evidence')
        if not set(self.callback_evidence_refs + self.refusal_evidence_refs + self.busy_evidence_refs) <= reference_ids:
            raise ValueError('Unresolvable callback/refusal/busy evidence')
        if self.busy_reported and not self.busy_evidence_refs:
            raise ValueError('Spoken busy condition requires evidence')
        return self


class SemanticFieldProposal(StrictModel):
    address: FieldAddress
    quote: str
    value: JSONScalar = None


class SemanticProposal(StrictModel):
    """Untrusted literal-only proposal; no authoritative values or IDs are generated by the model."""
    action: Literal['answer', 'correct', 'revoke', 'new_item', 'more', 'finish', 'callback',
                    'refusal_non_target', 'clarify', 'read', 'prepare_write', 'unknown',
                    'confirm', 'decline', 'close_table', 'select_option', 'chat', 'busy',
                    'refusal_do_not_call', 'skip', 'collect']
    quote: str = ''
    address: FieldAddress | None = None
    tool_id: Identifier | None = None
    inputs: dict[str, JSONScalar] = Field(default_factory=dict)
    target_quote: str = ''
    reply: Annotated[str, Field(max_length=1000)] = ''
    option_index: Annotated[int, Field(ge=1, le=50)] | None = None
    facts: list[SemanticFieldProposal] = Field(default_factory=list, max_length=12)
    value: JSONScalar = None


class EventEnvelope(StrictModel):
    schema_version: Literal[1] = 1
    event_id: Identifier
    kind: Literal['session.opened', 'line.status', 'transcript.final', 'speech.planned',
                  'speech.delivered', 'speech.interrupted', 'item.bound', 'field.observed',
                  'field.confirmed', 'field.revoked', 'clarification.failed', 'callback.proposed',
                  'callback.confirmed', 'refusal.recorded', 'tool.requested', 'tool.completed',
                  'capture.completed', 'attempt.finished']
    attempt_id: Identifier
    session_id: Identifier | None = None
    producer: Identifier
    seq: NonNegative | None = None
    occurred_at: str
    recorded_at: str | None = None
    correlation_id: Identifier | None = None
    causation_id: Identifier | None = None
    payload: dict[str, Any]

    @model_validator(mode='after')
    def clocks(self):
        for stamp in (self.occurred_at, self.recorded_at):
            if stamp is not None and datetime.fromisoformat(stamp).utcoffset() is None:
                raise ValueError('Event time must be timezone aware')
        return self
