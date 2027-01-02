"""Phase-specific provider schemas; independent local validation remains authoritative."""
from __future__ import annotations

import inspect
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from coordinare_service_inference.environment.models import ShardChecksEnvelope
from coordinare_service_inference.environment.scope import (
    ListingTriageEnvelope,
    OperationInventoryEnvelope,
    ScopeAssessmentEnvelope,
    ScopeConsolidationEnvelope,
    ScopeEnvelope,
    ShardSummaryEnvelope,
)
from coordinare_service_inference.environment.scope_revision import ScopeRevisionEnvelope

from coordinare.services.conductor_calls import ModelOutputTruncatedError, ModelRequestFailedError
from coordinare.services.environment_attempt import (
    EnvironmentDiscoveryError,
    request_failure_detail,
    truncation_message,
)
from coordinare.services.environment_delta_schema import MANIFEST_DELTA_ENVELOPE
from coordinare.services.environment_discovery_prompts import (
    _MANIFEST_ENVELOPE,
    assessment_envelope_schema,
)
from coordinare.services.environment_evidence import check_evidence_context
from coordinare.services.environment_findings import MAX_FINDINGS
from coordinare.services.environment_probes import ProbeEnvelope
from coordinare.services.environment_proposal_patch import PATCH_SCHEMA
from coordinare.services.model_output_cap import (
    output_token_cap,
    phase_output_cap,
    provider_outage_seconds,
    repetition_guard,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from coordinare_service_inference.environment.scope import ScopeContract

    from coordinare.services.environment_attempt import AttemptBudget, DiscoveryChatReply


def _require_scope_mapping(declaration: dict[str, Any], scope: ScopeContract) -> None:
    identifiers = [criterion.id for criterion in scope.definition.criteria if criterion.applicability == 'required']
    manifest = declaration['$defs']['EnvironmentManifestProposal']
    manifest['required'].append('criterion_checks')
    manifest['properties']['criterion_checks'] = {
        'type': 'object', 'additionalProperties': False, 'required': identifiers,
        'properties': {identifier: {'type': 'array', 'minItems': 1, 'items': {'type': 'string'}}
                       for identifier in identifiers},
    }


@dataclass(frozen=True)
class ProbeRepairSchema:
    command_ids: Sequence[str]
    inspected_sources: Sequence[str]


_SOURCE_DECISIONS = ('CoveredDecision', 'SourceCorrectionDecision', 'SourceGapDecision', 'DuplicateDecision')


def _flat_source_decision(definitions: dict[str, Any]) -> dict[str, Any]:
    """One wire object per decision: providers cannot compile the four-branch union's grammar.

    The disposition selects the strict branch; local validation rejects populated inapplicable fields.
    """
    covered, gap = definitions['CoveredDecision']['properties'], definitions['SourceGapDecision']['properties']
    duplicate = definitions['DuplicateDecision']['properties']
    properties = {
        'finding_id': covered['finding_id'], 'disposition': {'type': 'string', 'enum': [
            definitions[name]['properties']['disposition']['const'] for name in _SOURCE_DECISIONS]},
        'rationale': covered['rationale'], 'sources': covered['sources'],
        'criterion_ids': {'type': 'array', 'items': {'type': 'string'}},
        'gap_kind': {'anyOf': [{key: value for key, value in gap['gap_kind'].items() if key != 'title'}, {'type': 'null'}]},
        'affected_ids': {'type': 'array', 'items': {'type': 'string'}},
        'inspection_requests': gap['inspection_requests'],
        'duplicate_of': {'anyOf': [{key: value for key, value in duplicate['duplicate_of'].items() if key != 'title'},
                                   {'type': 'null'}]},
    }
    return {'type': 'object', 'additionalProperties': False, 'properties': properties, 'required': list(properties)}


def _source_review_constraints(definitions: dict[str, Any], identifiers: Sequence[str] | None) -> None:
    decisions = definitions['ScopeAssessmentProposal']['properties']['decisions']
    definitions['SourceDecisionWire'] = _flat_source_decision(definitions)
    for name in _SOURCE_DECISIONS:
        del definitions[name]
    decisions['items'] = {'$ref': '#/$defs/SourceDecisionWire'}
    if identifiers is not None:
        decisions.update(minItems=len(identifiers), maxItems=len(identifiers))
        definitions['ScopeAssessmentProposal']['properties']['findings']['maxItems'] = MAX_FINDINGS-len(identifiers)
        if identifiers:
            wire = definitions['SourceDecisionWire']['properties']
            wire['finding_id'] = {'type': 'string', 'enum': list(identifiers)}
            wire['duplicate_of'] = {'anyOf': [{'type': 'string', 'enum': list(identifiers)}, {'type': 'null'}]}


def constrain_source_criteria(schema: dict[str, Any], criterion_ids: Sequence[str]) -> dict[str, Any]:
    """Limit source review criterion references to the reviewed definition; local validation stays authoritative."""
    definitions = schema['$defs']
    for name, field in (('SourceDecisionWire', 'criterion_ids'), ('SourceDecisionWire', 'affected_ids'),
                        ('ScopeFindingProposal', 'affected_ids')):
        definitions[name]['properties'][field]['items'] = {'type': 'string', 'enum': list(criterion_ids)}
    return schema


def constrain_scope_contests(schema: dict[str, Any], contest_ids: Sequence[str], *, limit: int) -> dict[str, Any]:
    """Offer scope_contests to a review part, limited to the exclusions it was shown; local validation stays
    authoritative."""
    properties = schema['$defs']['CoverageAssessmentProposal']['properties']
    contests = {'type': 'array', 'maxItems': limit, 'items': {'type': 'string', 'enum': list(contest_ids)},
                'description': 'Ids from scope_exclusions whose exclusion a source you read shows is wrong. Usually empty.'}
    # Before the long evidence map, which a reviewer writes last.
    schema['$defs']['CoverageAssessmentProposal']['properties'] = {
        **{key: value for key, value in properties.items() if key != 'outcome_evidence'}, 'scope_contests': contests,
        **({'outcome_evidence': properties['outcome_evidence']} if 'outcome_evidence' in properties else {})}
    return schema


def _review_constraints(declaration: dict[str, Any], phase: str, identifiers: Sequence[str] | None) -> None:
    definitions = declaration['$defs']
    if phase == 'scope_assessment':
        _source_review_constraints(definitions, identifiers)
        return
    assessment = definitions['CoverageAssessmentProposal']
    decision = definitions['FindingDecisionProposal']
    # Offered only to a review part told it may contest a scope exclusion (constrain_scope_contests).
    assessment['properties'].pop('scope_contests', None)
    if identifiers is not None:
        assessment['properties']['decisions'].update(minItems=len(identifiers), maxItems=len(identifiers))
        assessment['properties']['findings']['maxItems'] = MAX_FINDINGS-len(identifiers)
        if identifiers:
            decision['properties']['finding_id']['enum'] = list(identifiers)
            decision['properties']['duplicate_of'] = {'anyOf': [
                {'type': 'string', 'enum': list(identifiers)}, {'type': 'null'}]}
        else:
            decision['properties']['duplicate_of'] = {'type': 'null'}
    open_decision, resolved_decision = deepcopy(decision), deepcopy(decision)
    open_decision['properties']['status'] = {'const': 'open', 'type': 'string'}
    open_decision['properties']['duplicate_of'] = {'type': 'null'}
    resolved_decision['properties']['status'] = {'const': 'resolved', 'type': 'string'}
    definitions['FindingDecisionProposal'] = {'anyOf': [open_decision, resolved_decision]}


def response_schema(phase: str, *, allow_patch: bool = False, scope_contract: ScopeContract | None = None,
                    review_decision_ids: Sequence[str] | None = None,
                    probe_repair: ProbeRepairSchema | None = None) -> dict[str, Any]:
    tools = [
        {'type': 'object', 'additionalProperties': False, 'required': ['tool', 'path'],
         'properties': {'tool': {'const': 'read_file'}, 'path': {'type': 'string'}}},
        {'type': 'object', 'additionalProperties': False, 'required': ['tool', 'paths'],
         'properties': {'tool': {'const': 'read_files'}, 'paths': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'items': {'type': 'string'}}}},
        {'type': 'object', 'additionalProperties': False, 'required': ['tool', 'path', 'cursor'],
         'properties': {'tool': {'const': 'list_files'}, 'path': {'type': 'string'}, 'cursor': {'type': 'integer', 'minimum': 0}}},
    ]
    if allow_patch:
        tools.append(PATCH_SCHEMA)
    if phase == 'source_tool':
        return {'type': 'object', 'anyOf': tools}
    declaration = final_response_schema(phase, scope_contract=scope_contract,
        review_decision_ids=review_decision_ids, probe_repair=probe_repair)
    definitions = declaration.pop('$defs', {})
    return {'type': 'object', 'anyOf': [*tools, declaration], '$defs': definitions}


def final_response_schema(phase: str, *, scope_contract: ScopeContract | None = None,
                          review_decision_ids: Sequence[str] | None = None,
                          probe_repair: ProbeRepairSchema | None = None) -> dict[str, Any]:
    """The unchanged domain declaration, without the obsolete JSON source-tool protocol."""
    final: dict[str, Callable[[], dict[str, Any]]] = {'probe': ProbeEnvelope.model_json_schema, 'manifest': _MANIFEST_ENVELOPE.model_json_schema,
             'assessment': assessment_envelope_schema, 'scope': ScopeEnvelope.model_json_schema,
             'scope_assessment': ScopeAssessmentEnvelope.model_json_schema, 'scope_revision': ScopeRevisionEnvelope.model_json_schema,
             'shard_summary': ShardSummaryEnvelope.model_json_schema,
             'listing_triage': ListingTriageEnvelope.model_json_schema,
             'operation_inventory': OperationInventoryEnvelope.model_json_schema,
             'scope_consolidation': ScopeConsolidationEnvelope.model_json_schema,
             'shard_checks': ShardChecksEnvelope.model_json_schema, 'manifest_delta': MANIFEST_DELTA_ENVELOPE.model_json_schema}
    declaration = final[phase]()
    if phase in {'scope_assessment', 'assessment'}:
        _review_constraints(declaration, phase, review_decision_ids)
    if phase == 'probe' and probe_repair is not None:
        properties = declaration['$defs']['ProbeRequest']['properties']
        citation = {'type': 'array', 'minItems': 1, 'items': {'type': 'string', **(
            {'enum': list(probe_repair.inspected_sources)} if probe_repair.inspected_sources else {})}}
        question = {'type': 'string', 'minLength': 1, 'maxLength': 512, 'pattern': r'\S'}
        for name, value in [('citations', citation), ('questions', question)]:
            properties[name] = {'type': 'object', 'additionalProperties': False,
                'required': list(probe_repair.command_ids), 'properties': dict.fromkeys(probe_repair.command_ids, value)}
    if phase == 'manifest' and scope_contract is not None:
        _require_scope_mapping(declaration, scope_contract)
    return declaration


# Maintainer ruling 2026-10-31, raised 2026-11-05: a discovery call rides out a provider outage for up to thirty minutes
# before the attempt holds (Dettmore e2e-57 lost a 2.6 hour attempt to a gateway outage longer than the first ten).
# The waits spend the attempt's own clock, never a repair budget, and stay within each call's phase timeout.
PROVIDER_OUTAGE_SECONDS = 1800.0


async def invoke_recorded(budget: AttemptBudget, chat: Callable[..., Awaitable[str | DiscoveryChatReply]],
                          messages: list[dict[str, str]], **request: Any) -> str:
    """One model call (``invoke_chat``'s keywords), timed, recorded against its phase and bounded by its output cap."""
    phase = str(request['context_phase'])
    started = time.monotonic()
    token = output_token_cap.set(phase_output_cap(phase))
    guard = repetition_guard.set(True)
    outage = provider_outage_seconds.set(PROVIDER_OUTAGE_SECONDS)
    try:
        reply = await invoke_chat(chat, messages, **request)
    except ModelOutputTruncatedError as exc:
        # A chat that raises for a cut-off or failed request is reported as such, never as malformed JSON (416).
        # The daemon's own chat returns the finish reason and error with the reply instead.
        raise EnvironmentDiscoveryError(truncation_message(phase, exc.max_tokens)) from exc
    except ModelRequestFailedError as exc:
        message = f"{phase} model request failed" + (request_failure_detail(exc.error, exc.max_tokens) or f": {exc.error}")
        raise EnvironmentDiscoveryError(message, code="provider_request_failed") from exc
    finally:
        provider_outage_seconds.reset(outage)
        repetition_guard.reset(guard)
        output_token_cap.reset(token)
    return budget.record_reply(reply, phase=phase, seconds=time.monotonic() - started)


async def invoke_chat(chat: Callable[..., Awaitable[str | DiscoveryChatReply]], messages: list[dict[str, str]],
                      *, schema: dict[str, Any], max_context_bytes: int | None = None,
                      context_phase: str = "discovery") -> str | DiscoveryChatReply:
    """Pass schema and final-context admission through capable transport boundaries."""
    if max_context_bytes is not None:
        check_evidence_context(messages, max_bytes=max_context_bytes, phase=context_phase)
    parameters = inspect.signature(chat).parameters
    kwargs: dict[str, Any] = {}
    if 'response_schema' in parameters:
        kwargs['response_schema'] = schema
    if 'max_context_bytes' in parameters:
        kwargs['max_context_bytes'] = max_context_bytes
    if 'context_phase' in parameters:
        kwargs['context_phase'] = context_phase
    return await chat(messages, **kwargs)
