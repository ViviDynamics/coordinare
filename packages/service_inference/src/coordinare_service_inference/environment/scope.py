"""Source-only obligations and independently reviewed, pinned scope identity."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self

from pydantic import Field, field_validator, model_serializer, model_validator
from pydantic_core import PydanticCustomError

if TYPE_CHECKING:
    from .models import EnvironmentManifest

from .findings import (
    REVIEW_RATIONALE_BYTES,
    Commit,
    Digest,
    FindingDecisionProposal,
    FindingEvidence,
    FindingId,
    FindingLedger,
    FindingProposal,
    FindingResponse,
    validate_finding_ledger,
)
from .scope_investigation import ScopeInspectionRequest, unique_requests

MAX_SCOPE_CRITERIA = 512
MAX_SCOPE_FINDINGS = 128
SCOPE_DEFINITION_MAX_BYTES = 1024*1024
SCOPE_CONTRACT_MAX_BYTES = 2*1024*1024


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


class ScopeCriterionProposal(FindingEvidence):
    description: str = Field(min_length=1, max_length=2048)
    sources: list[str] = Field(min_length=1, max_length=32)
    applicability: Literal['required', 'not_applicable', 'unknown']
    rationale: str = Field(min_length=1, max_length=2048, description='Nonblank evidence summary, at most 2048 UTF-8 bytes.')
    usability: str = Field(min_length=1, max_length=2048)
    runtime_needs: list[str] = Field(max_length=32)

    @field_validator('description', 'usability')
    @classmethod
    def substantive_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError('scope criterion must contain observable source-backed meaning')
        return value

    @field_validator('sources')
    @classmethod
    def canonical_sources(cls, value: list[str]) -> list[str]:
        return sorted(value)

    @field_validator('runtime_needs')
    @classmethod
    def bounded_needs(cls, value: list[str]) -> list[str]:
        if any(not need.strip() or len(need.encode()) > 2048 for need in value) or len(set(value)) != len(value):
            raise ValueError('runtime needs must be bounded, nonempty and unique')
        return sorted(value)


CriterionId = Annotated[str, Field(pattern=r'^S[0-9a-f]{16}$')]


def criterion_id(criterion: ScopeCriterionProposal) -> str:
    return 'S' + hashlib.sha256(canonical(criterion.model_dump(exclude={'id', 'rationale'}))).hexdigest()[:16]


class ScopeCriterion(ScopeCriterionProposal):
    id: str = Field(pattern=r'^S[0-9a-f]{16}$')

    @model_validator(mode='after')
    def daemon_identity(self) -> Self:
        if self.id != criterion_id(self):
            raise ValueError('scope criterion identity differs from its complete definition')
        return self


class ScopeProposal(FindingEvidence):
    criteria: list[ScopeCriterionProposal] = Field(min_length=1, max_length=MAX_SCOPE_CRITERIA)


class ScopeEnvelope(FindingEvidence):
    scope: ScopeProposal
    finding_responses: list[FindingResponse] = Field(max_length=MAX_SCOPE_FINDINGS)


MAX_CROSS_REFERENCES = 64
MAX_SHARD_QUESTIONS = 16


class ShardSummaryProposal(FindingEvidence):
    """One shard author's cited obligations; the daemon merges shards into one definition."""

    criteria: list[ScopeCriterionProposal] = Field(max_length=MAX_SCOPE_CRITERIA)
    cross_references: list[str] = Field(default_factory=list, max_length=MAX_CROSS_REFERENCES)
    questions: list[str] = Field(default_factory=list, max_length=MAX_SHARD_QUESTIONS)

    @field_validator('questions')
    @classmethod
    def bounded_questions(cls, value: list[str]) -> list[str]:
        if any(not item.strip() or len(item.encode()) > 2048 for item in value):
            raise ValueError('shard questions must be nonblank and at most 2048 UTF-8 bytes')
        return value


class ShardSummaryEnvelope(FindingEvidence):
    shard_summary: ShardSummaryProposal


class ShardSummary(ShardSummaryProposal):
    """A completed shard, bound to the exact inputs its agent inspected."""

    # "spine" is the root-level files' own shard, authored once (issue 376, entry-point scope design).
    shard_id: str = Field(pattern=r'^(?:spine|shard-[0-9]{3}-[0-9a-f]{8})(?:\.r?[0-9]+)*$')
    inputs: dict[str, Digest]


MAX_TRIAGE_VERDICTS = 2048
MAX_SCOPE_EXCLUSIONS = 512


class TriageVerdict(FindingEvidence):
    """A listing-only judgment on a directory (covering its descendants) or a file."""

    path: str = Field(min_length=1, max_length=1024)
    # entry_point (issue 376 entry-point scope): a file that declares operations a person or CI runs.
    verdict: Literal['entry_point', 'environment', 'unrelated', 'unsure']
    rationale: str = Field(min_length=1, max_length=512)


class ListingTriage(FindingEvidence):
    verdicts: list[TriageVerdict] = Field(min_length=1, max_length=MAX_TRIAGE_VERDICTS)


class ListingTriageEnvelope(FindingEvidence):
    listing_triage: ListingTriage


class ScopeExclusion(FindingEvidence):
    """An area left unread because two independent listing triages both judged it unrelated."""

    path: str = Field(min_length=1, max_length=1024)
    files: int = Field(ge=1)
    rationale: str = Field(min_length=1, max_length=1100)


class ConsolidationGroup(FindingEvidence):
    """Criteria describing one environment obligation, replaced by one criterion citing all their sources."""

    member_ids: list[str] = Field(min_length=2, max_length=MAX_SCOPE_CRITERIA)
    criterion: ScopeCriterionProposal


class ScopeConsolidation(FindingEvidence):
    groups: list[ConsolidationGroup] = Field(max_length=MAX_SCOPE_CRITERIA)


class ScopeConsolidationEnvelope(FindingEvidence):
    scope_consolidation: ScopeConsolidation


class ConsolidationRecord(FindingEvidence):
    """Which authored criteria a consolidated criterion replaced, for reviewers."""

    criterion_id: str = Field(pattern=r'^S[0-9a-f]{16}$')
    member_ids: list[str] = Field(min_length=2, max_length=MAX_SCOPE_CRITERIA)
    member_descriptions: list[str] = Field(default_factory=list, max_length=MAX_SCOPE_CRITERIA)


# Issue 376 entry-point scope design: what a repository declares a person or CI runs, each operation in scope or
# excluded by name with one of these reasons. Reviewers adjudicate every exclusion.
# contradicted_by_repository (maintainer ruling 2026-12-03, dettmore-scope-002): the repository's own sources contradict
# the declaration (a script, target or file it names does not exist); it must cite that source.
OperationExclusionReason = Literal['hardware_or_operating_system', 'remote_service_or_secret', 'publish_or_deploy',
                                   'scheduled_maintenance', 'contradicted_by_repository']
MAX_FILE_OPERATIONS = 256
MAX_DECLARED_OPERATIONS = 1024
MAX_OPERATION_REFERENCES = 32
WHOLE_ENVIRONMENT_SCOPE = 'whole_documented_development_test_environment'
DECLARED_OPERATIONS_SCOPE = 'declared_development_test_operations'


class DeclaredOperationProposal(FindingEvidence):
    """One operation an entry-point file declares: a CI job, a task-runner target or a documented command."""

    name: str = Field(min_length=1, max_length=256, description='The name the file gives it, exactly as written.')
    location: str = Field(min_length=1, max_length=512, description='Where in the file it is declared.')
    runs: str = Field(min_length=1, max_length=1024, description='What it runs, in one or two sentences.')
    decision: Literal['in_scope', 'excluded']
    reason: OperationExclusionReason | None = None
    rationale: str = Field(min_length=1, max_length=1024)
    references: list[str] = Field(default_factory=list, max_length=MAX_OPERATION_REFERENCES,
                                  description='Repository files or directories this operation invokes or reads.')
    contradicted_by: list[str] = Field(default_factory=list, max_length=MAX_OPERATION_REFERENCES,
                                       description='For contradicted_by_repository only: the inspected repository files '
                                                   'that contradict the declaration.')

    @field_validator('name', 'location', 'runs', 'rationale')
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError('operation fields must be nonblank')
        return value

    @model_serializer(mode='wrap')
    def omit_empty_contradictions(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.contradicted_by:
            data.pop('contradicted_by', None)  # Operations saved before the field existed keep their digests.
        return data

    @model_validator(mode='after')
    def reason_matches_decision(self) -> Self:
        if (self.decision == 'excluded') != (self.reason is not None):
            raise PydanticCustomError('operation_reason_mismatch',
                                      'an excluded operation needs a reason; an in-scope one has none')
        if (self.reason == 'contradicted_by_repository') != bool(self.contradicted_by):
            raise PydanticCustomError('operation_contradiction_sources',
                                      'contradicted_by_repository cites the contradicting files in contradicted_by, '
                                      'and only that reason does')
        return self


class OperationInventory(FindingEvidence):
    operations: list[DeclaredOperationProposal] = Field(max_length=MAX_FILE_OPERATIONS)


class OperationInventoryEnvelope(FindingEvidence):
    operation_inventory: OperationInventory


def operation_id(source: str, operation: DeclaredOperationProposal) -> str:
    return 'O' + hashlib.sha256(canonical([source, operation.name, operation.location])).hexdigest()[:16]


class DeclaredOperation(DeclaredOperationProposal):
    """A declared operation bound to its entry-point file; the daemon assigns its id."""

    id: str = Field(pattern=r'^O[0-9a-f]{16}$')
    source: str = Field(min_length=1, max_length=1024)

    @model_validator(mode='after')
    def daemon_identity(self) -> Self:
        if self.id != operation_id(self.source, self):
            raise ValueError('operation identity differs from its source, name and location')
        return self


class ScopeDefinition(FindingEvidence):
    schema_version: Literal[1] = 1
    requested_scope: Literal['whole_documented_development_test_environment',
                             'declared_development_test_operations'] = 'whole_documented_development_test_environment'
    source_commit: Commit
    inventory_digest: Digest
    inputs: dict[str, Digest] = Field(min_length=1)
    criteria: list[ScopeCriterion] = Field(min_length=1, max_length=MAX_SCOPE_CRITERIA)
    exclusions: list[ScopeExclusion] = Field(default_factory=list, max_length=MAX_SCOPE_EXCLUSIONS)
    unread_unsure: list[ScopeExclusion] = Field(default_factory=list, max_length=MAX_SCOPE_EXCLUSIONS)
    consolidated: list[ConsolidationRecord] = Field(default_factory=list, max_length=MAX_SCOPE_CRITERIA)
    operations: list[DeclaredOperation] = Field(default_factory=list, max_length=MAX_DECLARED_OPERATIONS)
    # A required criterion a reviewed source correction rewrote in place, mapped to its current replacement
    # (maintainer ruling 2026-12-02, dettmore-scope-001): a replacement, never a removal.
    replacements: dict[CriterionId, CriterionId] = Field(default_factory=dict, max_length=MAX_SCOPE_CRITERIA)

    @model_serializer(mode='wrap')
    def omit_empty_exclusions(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        # Omitted when empty, so a definition saved before a field existed keeps its digest.
        for key in ('exclusions', 'unread_unsure', 'consolidated', 'operations', 'replacements'):
            if not getattr(self, key):
                data.pop(key, None)
        return data

    @model_validator(mode='after')
    def source_owned(self) -> Self:
        if len({c.id for c in self.criteria}) != len(self.criteria):
            raise ValueError('scope criteria must be unique')
        if any(path not in self.inputs for c in self.criteria for path in c.sources):
            raise ValueError('scope criterion cites unread source')
        live = {criterion.id for criterion in self.criteria}
        if any(new not in live or old in live for old, new in self.replacements.items()):
            raise ValueError('a replacement maps a criterion no longer present to its current replacement')
        if len({operation.id for operation in self.operations}) != len(self.operations):
            raise ValueError('declared operations must be unique')
        if self.operations and self.requested_scope != DECLARED_OPERATIONS_SCOPE:
            raise ValueError('declared operations belong to the declared-operations scope')
        if len(canonical(self.model_dump(mode='json'))) > SCOPE_DEFINITION_MAX_BYTES:
            raise ValueError('scope definition exceeds its bound')
        return self

    def digest(self) -> str:
        return hashlib.sha256(canonical(self.model_dump(mode='json'))).hexdigest()


SourceGapKind = Literal['missing_obligation', 'unread_source', 'source_conflict', 'unknown_applicability',
                        'incomplete_runtime_needs', 'incomplete_success_condition', 'remote_state',
                        'runtime_network', 'deployment_image']


def _unique_ids(value: list[str]) -> list[str]:
    if len(set(value)) != len(value):
        raise ValueError('referenced IDs must be unique')
    return value


class ScopeFindingProposal(FindingProposal):
    gap_kind: SourceGapKind
    inspection_requests: list[ScopeInspectionRequest] = Field(max_length=8)

    @field_validator('inspection_requests')
    @classmethod
    def distinct_requests(cls, value: list[ScopeInspectionRequest]) -> list[ScopeInspectionRequest]:
        return unique_requests(value)


class _SourceDecision(FindingEvidence):
    rationale_bytes: ClassVar[int] = REVIEW_RATIONALE_BYTES
    finding_id: FindingId
    rationale: str
    sources: list[str] = Field(min_length=1)


class CoveredDecision(_SourceDecision):
    disposition: Literal['covered']
    criterion_ids: list[str] = Field(min_length=1, max_length=MAX_SCOPE_CRITERIA)

    @field_validator('criterion_ids')
    @classmethod
    def unique_references(cls, value: list[str]) -> list[str]:
        return _unique_ids(value)


class SourceCorrectionDecision(_SourceDecision):
    disposition: Literal['source_correction']


class SourceGapDecision(_SourceDecision):
    disposition: Literal['source_gap']
    gap_kind: SourceGapKind
    affected_ids: list[str] = Field(max_length=MAX_SCOPE_CRITERIA)
    inspection_requests: list[ScopeInspectionRequest] = Field(max_length=8)

    @field_validator('affected_ids')
    @classmethod
    def unique_references(cls, value: list[str]) -> list[str]:
        return _unique_ids(value)

    @field_validator('inspection_requests')
    @classmethod
    def distinct_requests(cls, value: list[ScopeInspectionRequest]) -> list[ScopeInspectionRequest]:
        return unique_requests(value)


class DuplicateDecision(_SourceDecision):
    disposition: Literal['duplicate']
    duplicate_of: FindingId


SourceFindingDecision = Annotated[CoveredDecision | SourceCorrectionDecision | SourceGapDecision | DuplicateDecision,
                                  Field(discriminator='disposition')]


_DECISION_BRANCHES: dict[str, type[_SourceDecision]] = {'covered': CoveredDecision,
    'source_correction': SourceCorrectionDecision, 'source_gap': SourceGapDecision, 'duplicate': DuplicateDecision}


RATIONALE_LIMIT = REVIEW_RATIONALE_BYTES
TRUNCATION_MARK = ' [truncated]'


def bounded_rationale(text: str) -> str:
    """An assessment's explanatory rationale, cut to its limit with an explicit mark.

    The rationale explains a judgment; the verdict, findings, decisions and sources carry it and are never cut.
    """
    if len(text) <= RATIONALE_LIMIT and len(text.encode()) <= RATIONALE_LIMIT:
        return text
    room = RATIONALE_LIMIT - len(TRUNCATION_MARK.encode())
    return text.encode()[:room].decode(errors='ignore').rstrip() + TRUNCATION_MARK


def normalize_source_assessment(data: object) -> object:
    """Map the flat provider wire decision onto its strict branch.

    Only fields outside the chosen disposition whose value is null or empty are dropped;
    any populated inapplicable field is kept so strict validation rejects it.
    """
    assessment = data.get('scope_assessment') if isinstance(data, dict) else None
    if isinstance(data, dict) and isinstance(assessment, dict) and isinstance(assessment.get('rationale'), str):
        assessment = {**assessment, 'rationale': bounded_rationale(assessment['rationale'])}
        data = {**data, 'scope_assessment': assessment}
    decisions = assessment.get('decisions') if isinstance(assessment, dict) else None
    if not isinstance(data, dict) or not isinstance(assessment, dict) or not isinstance(decisions, list):
        return data
    normalized = []
    for decision in decisions:
        disposition = decision.get('disposition') if isinstance(decision, dict) else None
        branch = _DECISION_BRANCHES.get(disposition) if isinstance(disposition, str) else None
        if isinstance(decision, dict) and branch is not None:
            decision = {key: value for key, value in decision.items()
                        if key in branch.model_fields or value not in (None, [])}
        normalized.append(decision)
    return {**data, 'scope_assessment': {**assessment, 'decisions': normalized}}


def derive_finding_decision(decision: SourceFindingDecision) -> FindingDecisionProposal:
    """The disposition alone determines generic ledger status; prose is never inspected."""
    return FindingDecisionProposal(finding_id=decision.finding_id, rationale=decision.rationale,
        sources=list(decision.sources), status='open' if decision.disposition == 'source_gap' else 'resolved',
        duplicate_of=decision.duplicate_of if isinstance(decision, DuplicateDecision) else None)


class ScopeAssessmentProposal(FindingEvidence):
    rationale_bytes: ClassVar[int] = REVIEW_RATIONALE_BYTES
    verdict: Literal['accept', 'revise', 'indeterminate']
    rationale: str = Field(min_length=1, max_length=REVIEW_RATIONALE_BYTES,
                           description=f'Nonblank evidence summary, at most {REVIEW_RATIONALE_BYTES} UTF-8 bytes.')
    sources: list[str] = Field(min_length=1)
    findings: list[ScopeFindingProposal] = Field(max_length=MAX_SCOPE_FINDINGS)
    decisions: list[SourceFindingDecision] = Field(max_length=MAX_SCOPE_FINDINGS)

    @model_validator(mode='after')
    def no_accepted_requests(self) -> Self:
        gaps = [item for item in self.decisions if isinstance(item, SourceGapDecision)]
        if self.verdict == 'accept' and any(item.inspection_requests for item in [*self.findings, *gaps]):
            raise ValueError('accepting judgment cannot require investigation')
        return self


class ScopeAssessmentEnvelope(FindingEvidence):
    scope_assessment: ScopeAssessmentProposal


class SourceAssessmentRecord(FindingEvidence):
    """The typed source judgment bound to the ledger review derived from it."""

    schema_version: Literal[1] = 1
    review_sequence: int = Field(ge=1)
    scope_digest: Digest
    source_commit: Commit
    inventory_digest: Digest
    reviewer_inputs: dict[str, Digest] = Field(min_length=1)
    assessment: ScopeAssessmentProposal


def _criterion_references(assessment: ScopeAssessmentProposal) -> set[str]:
    named = {identifier for finding in assessment.findings for identifier in finding.affected_ids}
    for decision in assessment.decisions:
        if isinstance(decision, CoveredDecision):
            named.update(decision.criterion_ids)
        elif isinstance(decision, SourceGapDecision):
            named.update(decision.affected_ids)
    return named


def validate_source_assessment(record: SourceAssessmentRecord, *, ledger: FindingLedger,
                               definition: ScopeDefinition | None = None) -> None:
    """Require the saved typed assessment to reproduce its ledger review exactly.

    When the reviewed definition is available, the typed criterion references and
    pinned identity must also belong to it, so recovery repeats admission checks.
    """
    if definition is not None and (
            (record.scope_digest, record.source_commit, record.inventory_digest)
                != (definition.digest(), definition.source_commit, definition.inventory_digest)
            or not _criterion_references(record.assessment) <= {c.id for c in definition.criteria}):
        raise PydanticCustomError('source_assessment_binding', 'source assessment differs from its reviewed definition')
    reviews = ledger.reviews
    review = reviews[record.review_sequence-1] if record.review_sequence <= len(reviews) else None
    assessment = record.assessment
    added = {item.id: item.proposal for item in ledger.records}
    if (review is None or ledger.source_commit != record.source_commit
            or review.manifest_digest != record.scope_digest or review.inputs != record.reviewer_inputs
            or [derive_finding_decision(d) for d in assessment.decisions] != review.decisions
            or len(review.added_ids) != len(assessment.findings)
            or any(added[fid] != FindingProposal.model_validate(finding.model_dump(exclude={'inspection_requests', 'gap_kind'}))
                   for fid, finding in zip(review.added_ids, assessment.findings, strict=True))
            or any(path not in record.reviewer_inputs for path in assessment.sources)):
        raise PydanticCustomError('source_assessment_binding', 'source assessment differs from its ledger review')


class ScopeContract(FindingEvidence):
    schema_version: Literal[1, 2] = 2
    definition: ScopeDefinition
    review_inputs: dict[str, Digest] = Field(min_length=1)
    sources: list[str] = Field(min_length=1)
    finding_ledger: FindingLedger
    finding_responses: list[FindingResponse] = Field(max_length=MAX_SCOPE_FINDINGS)
    source_assessment: SourceAssessmentRecord | None = None

    @model_serializer(mode='wrap')
    def serialize_legacy_compatibly(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.schema_version == 1:
            data.pop('source_assessment', None)
        return data

    @property
    def current(self) -> bool:
        return self.schema_version == 2

    @property
    def all_inputs(self) -> dict[str, str]:
        return {**self.definition.inputs, **self.review_inputs}

    @model_validator(mode='after')
    def independent_closure(self) -> Self:
        if len(canonical(self.model_dump(mode='json'))) > SCOPE_CONTRACT_MAX_BYTES:
            raise PydanticCustomError('scope_contract_limit', 'scope contract exceeds its bound')
        if any(c.applicability == 'unknown' for c in self.definition.criteria):
            raise ValueError('scope applicability remains unknown')
        if any(self.review_inputs.get(path) != digest for path, digest in self.definition.inputs.items()):
            raise ValueError('scope reviewer must independently read every author input')
        if any(path not in self.review_inputs for path in self.sources):
            raise ValueError('scope judgment cites unread evidence')
        validate_finding_ledger(self.finding_ledger, manifest_digest=self.definition.digest(),
            source_commit=self.definition.source_commit, inputs=self.review_inputs)
        self._bound_assessment()
        return self

    def _bound_assessment(self) -> None:
        record, definition = self.source_assessment, self.definition
        if self.schema_version == 1:
            if record is not None:
                raise ValueError('legacy scope contract cannot carry a typed source assessment')
            return
        if (record is None or record.review_sequence != len(self.finding_ledger.reviews)
                or record.assessment.verdict != 'accept' or record.assessment.sources != self.sources
                or record.reviewer_inputs != self.review_inputs):
            raise ValueError('scope contract requires its accepting typed source assessment')
        validate_source_assessment(record, ledger=self.finding_ledger, definition=definition)

    def digest(self) -> str:
        return hashlib.sha256(canonical(self.model_dump(mode='json'))).hexdigest()


def validate_scope_mapping(scope: ScopeContract, manifest: EnvironmentManifest) -> None:
    """Bind every required criterion to real, required consumer checks."""
    checked = ScopeContract.model_validate(scope.model_dump(mode='json'))
    if not checked.current:
        raise PydanticCustomError('scope_contract_refresh_required', 'legacy scope contract requires fresh source review')
    if (manifest.scope_contract_digest != checked.digest()
            or manifest.source_commit != checked.definition.source_commit
            or manifest.inventory_digest != checked.definition.inventory_digest
            or any(manifest.inputs.get(path) != digest for path, digest in checked.all_inputs.items())):
        raise PydanticCustomError('scope_identity_mismatch', 'reviewed scope identity differs from manifest')
    commands = [*manifest.install, *manifest.checks]
    for service in manifest.services:
        lifecycle = [c for c in (service.init, service.start, service.health, service.stop) if c is not None]
        if service.required and any(not c.required for c in lifecycle):
            raise PydanticCustomError('scope_required_service', 'required service lifecycle cannot be optional')
        commands.extend(lifecycle)
    records = [*(r.id for r in manifest.requirements), *(s.id for s in manifest.services), *(c.id for c in commands)]
    criteria = {c.id for c in checked.definition.criteria}
    if reused := sorted(criteria.intersection(records)):
        raise PydanticCustomError('scope_id_collision', 'scope, obligation, service and command IDs must be unambiguous',
                                  {'unavailable': reused[:16]})
    # v35: a requirement and a check shared ids; reported as a criterion collision, the author renamed the checks.
    if repeated := sorted(identifier for identifier, count in Counter(records).items() if count > 1):
        raise PydanticCustomError('record_id_collision', 'requirement, service and command IDs must be unambiguous',
                                  {'unavailable': repeated[:16]})
    required = {c.id for c in checked.definition.criteria if c.applicability == 'required'}
    checks = {c.id: c for c in manifest.checks}
    invalid = sorted(criterion for criterion, ids in manifest.criterion_checks.items() if criterion in required and (
        not ids or len(ids) != len(set(ids)) or any(identifier not in checks or not checks[identifier].required
            or checks[identifier].scope for identifier in ids)))
    # Dettmore resume-012k: S9f138 still listed a retired check, and eleven corrections naming only the criterion never
    # said which of its ids was wrong. A declared check listed there that is not required, or is scoped, is named; an id
    # no record declares is the author's own text and stays unnamed.
    unusable = sorted({identifier for criterion in invalid for identifier in manifest.criterion_checks[criterion]
                       if identifier in checks and (not checks[identifier].required or checks[identifier].scope)})
    missing = sorted(required - set(manifest.criterion_checks))
    unexpected = len(set(manifest.criterion_checks) - required)
    if missing or invalid or unexpected:
        # Criterion ids are the reviewed scope's own; unexpected keys are the author's, so only their count is named.
        raise PydanticCustomError('scope_required_check_mapping',
            'every required scope criterion needs required unscoped consumer checks',
            {'missing_criteria': missing[:64], 'invalid_criteria': invalid[:64], 'unexpected_keys': unexpected,
             'invalid_check_ids': unusable[:64]})
