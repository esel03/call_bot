"""Durable, transport-neutral contracts for the second inference circuit."""
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from app.contracts import ContractModel, nonempty
from pydantic import AfterValidator
from integration.contracts import CallScope, FieldAddress

ID = Annotated[str, AfterValidator(nonempty), Field(max_length=256)]
Version = Annotated[int, Field(ge=0)]
TechnicalStatus = Literal['answered', 'busy', 'no_answer', 'rejected', 'failed']
MaterialStatus = Literal['complete', 'partial', 'missing', 'not_applicable']
NextAction = Literal['complete', 'retry', 'callback_evening', 'schedule_date', 'manager_review']
RefusalStatus = Literal['active', 'refused_non_target', 'refused_do_not_call']
Scalar = str | int | float | bool | None


class ClosedMaterials(ContractModel):
    first_seq: Version = 0
    last_seq: Version = 0
    transcript_ref: ID | None = None
    capture_ref: ID | None = None
    audio_refs: tuple[ID, ...] = ()
    transcript_status: MaterialStatus
    audio_status: MaterialStatus
    missing_reasons: tuple[ID, ...] = ()

    @model_validator(mode='after')
    def consistent(self):
        if self.last_seq < self.first_seq:
            raise ValueError('inverted event range')
        if self.transcript_status == 'complete' and not self.transcript_ref:
            raise ValueError('complete transcript has no reference')
        if self.audio_status == 'complete' and not self.audio_refs:
            raise ValueError('complete recording has no reference')
        if any(s != 'complete' for s in (self.transcript_status, self.audio_status)) and not self.missing_reasons:
            raise ValueError('incomplete materials need a reason')
        return self


class AttemptFinished(ContractModel):
    schema_version: Literal[1] = 1
    kind: Literal['attempt.finished'] = 'attempt.finished'
    event_id: ID
    attempt_id: ID
    scope: CallScope
    snapshot_id: ID
    base_card_version: Version
    technical_status: TechnicalStatus
    end_reason: ID
    started_at: str
    answered_at: str | None = None
    ended_at: str
    materials: ClosedMaterials
    packet_digest: Annotated[str, Field(pattern=r'^sha256:[0-9a-f]{64}$')]

    @model_validator(mode='after')
    def own_scope(self):
        if self.attempt_id != self.scope.attempt_id or self.snapshot_id != self.scope.snapshot_id:
            raise ValueError('finish scope mismatch')
        if self.technical_status != 'answered' and self.answered_at is not None:
            raise ValueError('unanswered attempt has answer timestamp')
        if self.technical_status == 'answered' and self.answered_at is None:
            raise ValueError('answered attempt has no answer timestamp')
        return self


class ExtractionChange(ContractModel):
    address: FieldAddress
    operation: Literal['set', 'revoke']
    value: Scalar
    evidence_refs: Annotated[tuple[ID, ...], Field(min_length=1, max_length=16)]
    supersedes: ID | None = None

    @model_validator(mode='after')
    def operation_value(self):
        if self.operation == 'revoke' and (not self.supersedes or self.value is not None):
            raise ValueError('revocation requires a predecessor and null')
        if self.operation == 'set' and self.value is None:
            raise ValueError('set requires a value')
        return self


class NewItemProposal(ContractModel):
    table_key: ID
    fields: dict[str, Scalar]
    evidence_refs: Annotated[tuple[ID, ...], Field(min_length=1, max_length=32)]


class CallbackCandidate(ContractModel):
    callback_at: str
    timezone: ID
    evidence_refs: Annotated[tuple[ID, ...], Field(min_length=1)]


class RefusalCandidate(ContractModel):
    reason: Literal['non_target', 'do_not_call']
    evidence_refs: Annotated[tuple[ID, ...], Field(min_length=1)]


class ExtractionIssue(ContractModel):
    code: ID
    address: FieldAddress | None = None
    evidence_refs: tuple[ID, ...] = ()


class ExtractionProposal(ContractModel):
    schema_version: Literal[1] = 1
    attempt_id: ID
    snapshot_id: ID
    base_card_version: Version
    changes: Annotated[tuple[ExtractionChange, ...], Field(max_length=512)] = ()
    new_item_proposals: Annotated[tuple[NewItemProposal, ...], Field(max_length=64)] = ()
    qualification: dict[str, Scalar] = Field(default_factory=dict)
    callback_candidate: CallbackCandidate | None = None
    refusal_candidate: RefusalCandidate | None = None
    issues: Annotated[tuple[ExtractionIssue, ...], Field(max_length=128)] = ()


class ResultAxes(ContractModel):
    technical_status: TechnicalStatus
    stage: str | None
    next_action: NextAction
    refusal_status: RefusalStatus


class ResultCard(ContractModel):
    contact_id: str | int | None
    version: Version
    fields: dict[str, JsonValue]


class SuccessorPlan(ContractModel):
    job_id: ID
    contact_id: str | int | None
    plan_version: Version
    basis: Literal['retry', 'callback_evening', 'schedule_date']
    due_at: str
    source_decision_id: ID
    timezone: str | None = None
    agreement_ref: ID | None = None


class Review(ContractModel):
    review_id: ID
    reasons: tuple[ID, ...]
    affected_addresses: tuple[FieldAddress, ...] = ()
    evidence_refs: tuple[ID, ...] = ()
    urgent: bool = True


class BusinessDecision(ContractModel):
    schema_version: Literal[1] = 1
    decision_id: ID
    attempt_id: ID
    finish_event_id: ID
    snapshot_id: ID
    axes: ResultAxes
    card: ResultCard
    provenance_ref: ID
    json_ref: ID
    next_plan: SuccessorPlan | None = None
    review: Review | None = None
    refusal_id: ID | None = None
    rule_id: ID | None = None
    reason: ID
    applied_at: str


class FinishReceipt(ContractModel):
    attempt_id: ID
    event_id: ID
    outcome: Literal['accepted', 'duplicate', 'conflict']
    digest: str


class DecisionReceipt(ContractModel):
    attempt_id: ID
    decision_id: ID
    card_version: Version
    outcome: Literal['applied', 'duplicate']
    next_plan_id: str | None = None
