"""Generic, role-agnostic performer dispatch node (019-performer-lifecycle).

Replaces dispatch_card with a stage-driven dispatch that resolves the
performer service from ``performer_services[performer_stage]`` and injects
the matching persona instructions.  Contains ZERO role-specific logic
(FR-003) -- the stage-to-persona-role mapping is the only bridge between
the lifecycle pipeline and the persona system.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from coordinare.env_placeholders import operator_workflow_env
from coordinare.graph.nodes.monitor_performer import _advance_stage
from coordinare.graph.state import _set_current_card
from coordinare.lib.redaction import redact_state_value
from coordinare.models.env_cache import EnvCacheState
from coordinare.services.board_provider import board_of, move_card_or_warn
from coordinare.services.card_lifecycle import record_lifecycle
from coordinare.services.env_cache import (
    DEFAULT_DEVENV_ROOT,
    _cache_dir_has_activate,
    bootstrap_hold_detail,
    daemon_sees_performer_cache,
    get_env_volume_for_symphony,
    get_kubernetes_consumer_volume,
    kubernetes_cache_verified,
    resolve_test_env_vars,
    verify_env_cache_clean,
)
from coordinare.services.export_metrics import EXPORT_METRICS
from coordinare.services.github import PermanentGitHubError, _decode_git_quoted_path
from coordinare.services.http_performer_service import DispatchStoppingError, HTTPPerformerService
from coordinare.services.mounted_file import loaded_performer_mounts
from coordinare.services.observer import observer_enabled
from coordinare.services.persona_service import get_effective_instructions, load_personas_hot
from coordinare.services.pr_lifecycle import retained_pr_is_open
from coordinare.services.run_header import PERSONA_LANGUAGE_SUFFIX, build_run_inputs_bounded
from coordinare.services.security_floor import SCAN_VERSION
from coordinare.services.stage_contract import planned_input_is_current
from coordinare.services.stage_providers import claim_stage_provider, refuse_provider_default
from coordinare.services.test_env_loader import TestEnvFileError
from coordinare.transport.base import TransportError
from coordinare.transport.http_transport import PerformerAuthError
from coordinare.workspace import WorkspaceSetupError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from coordinare.graph.state import AgentServiceProtocol, CoordinareState

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Stage -> persona role mapping
# ---------------------------------------------------------------------------
# The performer pipeline uses stage names (verbs / gerunds) while the persona
# system uses role names (nouns).  This mapping is the *only* place where
# stage identifiers are coupled to persona roles.
_STAGE_TO_ROLE: dict[str, str] = {
    "implementing": "implementer",
    "reviewing": "reviewer",
    "security": "security",
    "qa": "qa",
    "documenting": "tech_writer",
    "architecting": "architect",
    "assessing": "assessor",
    "advocate": "advocate",
    # 042: Closing pass — same persona shape as reviewer but distinct stage
    # so _advance_stage doesn't loop back to the substantive reviewer.
    "closing_review": "closer",
}

_PR_REQUIRED_STAGES: set[str] = {
    "reviewing",
    "security",
    "qa",
    "documenting",
    "closing_review",
}


def _card_labels(state: CoordinareState, card_id: str) -> list[str]:
    """Card labels for *card_id*, stashed by check_board from the poll's
    ``item_labels`` (410).

    A no-brief implementer run infers its lane from these; absent or malformed
    entries return an empty list and the performer keeps its pre-410 inference.
    """
    snapshot_labels = (state.get("_board_item_labels") or {}).get(card_id, [])
    if isinstance(snapshot_labels, list):
        return [
            label for label in (str(item).strip() for item in snapshot_labels if isinstance(item, str)) if label
        ]
    return []


def _persona_role_for_stage(stage: str) -> str | None:
    """Return the persona role name for a pipeline stage, or None if unmapped."""
    return _STAGE_TO_ROLE.get(stage)


def _get_local_test_gate_config(state: CoordinareState) -> Any:
    """Resolve the active symphony's persona_scope.local_test_gate (spec 089).

    Mirrors ``monitor_performer._get_ci_gate_config``. Returns the
    ``LocalTestGateConfig`` if available, else None (legacy single-symphony
    mode), so the implementer local-test gate stays dormant until opt-in.
    """
    sym_name = state.get("current_symphony")
    sym_configs = state.get("symphony_configs") or {}
    sym_cfg = sym_configs.get(sym_name) if sym_name else None
    if sym_cfg is None:
        return None
    persona_scope_cfg = getattr(sym_cfg, "persona_scope", None)
    if persona_scope_cfg is None:
        return None
    return getattr(persona_scope_cfg, "local_test_gate", None)


def _resolve_persona_slice_and_behavior(
    state: CoordinareState,
    card_id: str,
    role: str,
) -> tuple[dict[str, Any] | None, Any]:
    """074 — Resolve the per-card persona slice and matching scope_behavior config.

    Returns ``(slice, scope_behavior)``.  Either may be None: ``slice`` is None
    when no scope was classified for this card/persona; ``scope_behavior`` is
    None when the persona has not opted into scope tiering (FR-010 shadow mode).
    Both lookups walk the same chain (state → active_sessions[card_id] →
    persona_scope → personas[role] / config.personas[role].scope_behavior), so
    factoring them here keeps the skip-routing and tier-injection sites in sync.
    """
    active_sessions = state.get("active_sessions") or {}
    session = active_sessions.get(card_id) if isinstance(active_sessions, dict) else None
    persona_scope = session.get("persona_scope") if isinstance(session, dict) else None
    slice_dict: dict[str, Any] | None = None
    if isinstance(persona_scope, dict):
        raw_slice = (persona_scope.get("personas") or {}).get(role)
        if isinstance(raw_slice, dict):
            slice_dict = raw_slice

    # Scope tiering stays global. Symphony persona instructions affect prompt
    # text, while skip routing and tier budgets keep using the global policy.
    config = state.get("config")
    personas_cfg = getattr(config, "personas", None) if config is not None else None
    persona_cfg = getattr(personas_cfg, role, None) if personas_cfg is not None else None
    scope_behavior = (
        getattr(persona_cfg, "scope_behavior", None) if persona_cfg is not None else None
    )
    return slice_dict, scope_behavior


def _role_runs_workflow(state: Any, role: str | None, workflow_name: str) -> bool:
    """170 — Resolve whether a role is configured to run a specific workflow.

    Returns True only when the role's config carries a workflow field matching
    the given name. Guards every attribute access to tolerate missing config.
    Used to shape the dispatch payload: a security workflow receives its
    intake diff; prose security receives a mandatory performer scan request.
    """
    if role is None:
        return False
    config = state.get("config")
    if config is None or not hasattr(config, "performers"):
        return False
    performers = getattr(config, "performers", None)
    if performers is None or not hasattr(performers, "resolved_role"):
        return False
    try:
        role_config = performers.resolved_role(role)
    except Exception:
        return False
    if role_config is None:
        return False
    role_workflow = getattr(role_config, "workflow", None)
    return role_workflow == workflow_name


def inject_qa_findings(
    card_context: dict[str, Any], state: Any, *, role: str | None,
) -> None:
    """164 (FR-012): carry the previous QA round's repair brief to the implementer.

    Only the implementer receives it: handing QA its own prior findings would
    have it grade its own round, and the brief exists for the stage that can act
    on it.  Absent findings leave the key off entirely rather than setting an
    empty list, so the payload stays the same size it was before 164 on the
    common path.

    Registered in specs/contracts/dispatch-payload.md and declared on ``Score``
    (``extra="ignore"`` would otherwise drop it in transit).
    """
    if role != "implementing":
        return
    raw = state.get("qa_findings") if hasattr(state, "get") else None
    if not isinstance(raw, list):
        return
    findings = [f for f in raw if isinstance(f, dict)]
    if findings:
        card_context["qa_findings"] = findings


# 165: which blueprint fields each reader receives (data-model.md). Nothing
# outside a reader's tuple ever reaches it: docs never reach the implementer
# or QA, milestones never reach the documenter or QA, criteria reach QA only.
_IMPLEMENTATION_BRIEF_FIELDS: tuple[str, ...] = (
    "summary", "milestones", "modules", "data_model", "interfaces", "risks", "size",
)
_DOCUMENTATION_BRIEF_FIELDS: tuple[str, ...] = ("summary", "docs", "modules")
_VERIFICATION_BRIEF_FIELDS: tuple[str, ...] = ("summary", "criteria")
# 412 round 32: the reviewer's docs-scope check reads the blueprint's
# ``docs`` list as affirmative evidence (a docs-scoped blueprint may carry
# ``modules: []``), so the reviewer's slice adds it to the implementation
# fields. The spec-165 invariant is unchanged for every other reader: docs
# never reach the implementer or QA.
_REVIEWER_BRIEF_FIELDS: tuple[str, ...] = (*_IMPLEMENTATION_BRIEF_FIELDS, "docs")
_BRIEF_FOR_ROLE: dict[str, tuple[str, tuple[str, ...]]] = {
    "implementing": ("implementation_brief", _IMPLEMENTATION_BRIEF_FIELDS),
    "documenting": ("documentation_brief", _DOCUMENTATION_BRIEF_FIELDS),
    "qa": ("verification_brief", _VERIFICATION_BRIEF_FIELDS),
    # 412 round 15: the reviewer's FR-008 gate distinguishes a docs-scoped
    # brief from a code-scoped one, so the reviewer must actually receive the
    # implementation brief -- absent this mapping Score.brief stayed {} and
    # the docs-scoped exception was unreachable in production.
    # 412 round 18: inject_briefs receives the ROLE ("reviewer", from
    # _STAGE_TO_ROLE), not the stage -- key it by the value actually passed.
    "reviewer": ("implementation_brief", _REVIEWER_BRIEF_FIELDS),
}


def project_brief(blueprint: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """The reader-specific slice of *blueprint*: listed fields only, copied."""
    return {k: copy.deepcopy(blueprint[k]) for k in fields if k in blueprint}


def blueprint_requirements_signature(state: Any) -> str:
    """Identity of the requirements a blueprint was planned against.

    331: the spec-125 verdict cache cannot cover architecting -- it keys on the
    live PR head, and at planning time there is no PR. So planning reuse is
    keyed on the REQUIREMENTS instead: the card itself, the clarifications
    answered so far, and whether requirements were flagged as changed. Any of
    those moving invalidates the plan, which is exactly when re-architecting is
    the right call.
    """
    # Read the card from state, never from a caller-supplied argument: the
    # first cut of this took a `card` parameter and the two call sites passed
    # DIFFERENT things (the stamping site passed a key that does not exist on
    # CoordinareState), so the stored signature could never match the checked
    # one and reuse silently never fired. One source, no divergence.
    raw_card = state.get("current_card")
    card = raw_card if isinstance(raw_card, dict) else {}
    clarifications = state.get("card_clarifications") or []
    ids = sorted(
        str(c.get("comment_id"))
        for c in clarifications
        if isinstance(c, dict) and c.get("comment_id") is not None
    )
    parts = [
        str(card.get("id") or ""),
        str(card.get("title") or ""),
        "|".join(ids),
        "1" if state.get("requirements_changed") else "0",
    ]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:32]


def stamp_blueprint_signature(state: Any) -> str:
    """Record the requirements the freshly lifted blueprint answers."""
    signature = blueprint_requirements_signature(state)
    state["blueprint_signature"] = signature
    return signature


def _restart_requires_dispatch(state: Any, performer_stage: str | None) -> bool:
    """Keep accepted restart effects active until the target handoff succeeds."""
    override = state.get("pending_override") or {}
    return bool(performer_stage and (
        state.get("override_forced_dispatch") == performer_stage
        or (override.get("action") == "restart" and override.get("applied")
            and override.get("target_stage") == performer_stage)
    ))


def blueprint_reuse_allowed(state: Any, performer_stage: str | None) -> bool:
    """True when a persisted blueprint still answers the current requirements.

    Fail-closed: anything unexpected (no blueprint, no recorded signature,
    queued feedback, changed requirements) re-runs the architect as before.
    """
    if performer_stage != "architecting":
        return False
    blueprint = state.get("blueprint")
    if not isinstance(blueprint, dict) or not blueprint:
        return False
    if state.get("requirements_changed") or _feedback_for_dispatch(state, performer_stage) or _restart_requires_dispatch(state, performer_stage):
        return False
    recorded = str(state.get("blueprint_signature") or "").strip()
    if not recorded:
        return False
    # 403: a provider's plan records the input it answered (the issue body included).
    card = state.get("current_card") if isinstance(state.get("current_card"), dict) else {}
    if not planned_input_is_current(blueprint, card, state.get("card_clarifications")):
        return False
    return recorded == blueprint_requirements_signature(state)


def reset_blueprint_for_architect(state: Any, performer_stage: str | None) -> bool:
    """Dispatching the architect means a new blueprint is coming: drop the old
    one (and its documenter side-run record) so a round that fails to report
    can never leave a stale plan for the implementer, documenter or QA to
    consume (review of #266). Returns True when something was cleared."""
    if performer_stage != "architecting":
        return False
    had = bool(state.get("blueprint")) or state.get("documenting_side") is not None
    state["blueprint"] = None
    if not isinstance(state.get("documenting_side"), dict) or (state["documenting_side"].get("status") != "running" and not state["documenting_side"].get("writer_active")):
        state["documenting_side"] = None
    if had:
        logger.info("blueprint.reset_for_architect", card_id=state.get("card_id"))
    return had


def reset_assessment_for_assessor(state: Any, performer_stage: str | None) -> bool:
    """Dispatching the assessor means a new assessment is coming: drop the old
    one so a round that fails to report can never leave a stale assessment for
    the architect to consume (mirrors reset_blueprint_for_architect). Returns
    True when something was cleared."""
    if performer_stage != "assessing":
        return False
    had = state.get("assessment") is not None
    state["assessment"] = None
    if had:
        logger.info("assessment.reset_for_assessor", card_id=state.get("card_id"))
    return had


def inject_assessment(card_context: dict[str, Any], state: Any, *, performer_stage: str | None) -> None:
    """166 (FR-013): hand the architect the assessor's structured assessment.

    The architect receives the assessment (goal, expected behaviour, out-of-scope
    items, questions, assumptions, criteria with their source, carried
    clarifications) only when dispatching the architecting stage. Absent an
    assessment every key stays off the payload, so the pre-166 dispatch is
    unchanged in shape and size. Registered in specs/contracts/dispatch-payload.md
    and declared on ``Score``.
    """
    if performer_stage != "architecting":
        return
    assessment = state.get("assessment") if hasattr(state, "get") else None
    if not isinstance(assessment, dict) or not assessment.get("goal"):
        return
    from copy import deepcopy
    card_context["assessment"] = deepcopy(assessment)


def reset_review_findings_for_reviewer(state: Any, performer_stage: str | None) -> bool:
    """169 (T039): dispatching the reviewer means a new review is coming: drop the
    old findings so a round that fails to report can never leave stale findings for
    the implementer to consume (mirrors reset_assessment_for_assessor). 170: also
    clear on security dispatch because a security workflow also replaces findings.
    Returns True when something was cleared.
    """
    if performer_stage not in ("reviewing", "security"):
        return False
    had = state.get("review_findings") is not None
    state["review_findings"] = None
    if had:
        logger.info("review_findings.reset_for_reviewer", card_id=state.get("card_id"))
    return had


def inject_review_findings(card_context: dict[str, Any], state: Any, *, performer_stage: str | None) -> None:
    """169 (FR-012): hand the implementer the reviewer's structured findings.

    The implementer receives the findings (changed_files with hunks, findings
    with anchors and categories, survey commands, dispositions, coverage pass
    outcome, verdict, GitHub post result) only when dispatching the implementing
    stage after a reviewing stage reported changes_requested. Absent review_findings
    every key stays off the payload, so the pre-169 dispatch is unchanged in shape
    and size. Registered in specs/contracts/dispatch-payload.md and declared on ``Score``.
    """
    if performer_stage != "implementing":
        return
    review_findings = state.get("review_findings") if hasattr(state, "get") else None
    if not isinstance(review_findings, dict) or not isinstance(review_findings.get("changed_files"), list) or not isinstance(review_findings.get("verdict"), str):
        return
    from copy import deepcopy
    card_context["review_findings"] = deepcopy(review_findings)


def inject_observer_correction(
    card_context: dict[str, Any], state: Any, *, performer_stage: str | None = None,
) -> None:
    """426: merge the pending observer correction into the dispatch payload.

    Merged into the payload's relay_feedback only — never into
    state["relay_feedback"], which is dispatch-causing feedback (rebase-guard
    bypass, verdict-cache bypass, blueprint invalidation). A correction rides
    the next turn; it never triggers or redirects a dispatch of its own, and
    the pending copy is cleared after a successful dispatch by the caller.
    The payload list is always a fresh copy: the flat state's list is shared
    into the payload by _base_card_context, and mutating it here would turn
    the correction into dispatch-causing state feedback.
    """
    correction = state.get("observer_correction") if hasattr(state, "get") else None
    if not isinstance(correction, dict) or not correction.get("body"):
        return
    # 103: a format-repair hint is bound to the stage that failed. Any other stage
    # (after a human moved the card on) never receives it; the successful dispatch
    # then clears it.
    bound_stage = correction.get("stage")
    if bound_stage and performer_stage is not None and bound_stage != performer_stage:
        return
    existing = card_context.get("relay_feedback")
    items = list(existing) if isinstance(existing, list) else []
    # 103: a format-repair hint names its own author; a human observer correction
    # keeps the "observer" attribution it always had.
    author = correction.get("author_login") or "observer"
    item: dict[str, Any] = {"body": correction["body"], "author_login": author}
    if correction.get("kind"):
        item["kind"] = correction["kind"]
    items.append(item)
    card_context["relay_feedback"] = items


def inject_briefs(card_context: dict[str, Any], state: Any, *, role: str | None) -> None:
    """165 (FR-010, FR-013): hand each reader its slice of the blueprint.

    The implementer receives the implementation brief (plus
    ``implementer_single_turn`` when the blueprint is small), the documenter
    side run the documentation brief, QA the verification brief. Absent a
    blueprint every key stays off the payload, so the pre-165 dispatch is
    unchanged in shape and size. Registered in specs/contracts/dispatch-payload.md
    and declared on ``Score``.
    """
    blueprint = state.get("blueprint") if hasattr(state, "get") else None
    if not isinstance(blueprint, dict) or not blueprint.get("milestones"):
        return
    target = _BRIEF_FOR_ROLE.get(role or "")
    if target is None:
        return
    key, fields = target
    card_context[key] = project_brief(blueprint, fields)
    if role == "implementing" and blueprint.get("size") == "small":
        card_context["implementer_single_turn"] = True


def documenter_side_run_wanted(blueprint: dict[str, Any] | None) -> bool:
    """165 (FR-014): a documenter runs only for a non-empty documentation brief."""
    return isinstance(blueprint, dict) and bool(blueprint.get("docs"))


# Persona roles that issue a verdict on an *existing* PR's code and therefore
# need the raw diff to assess it. The diff is injected into card_context so a
# model that does not proactively fetch it (observed: gpt-oss:120b rejecting a
# PR with "no code changes were supplied for review") still sees the changes.
# ``security`` is excluded: its workflow intake parses the injected diff itself.
_DIFF_REVIEW_ROLES: frozenset[str] = frozenset(
    {"reviewer", "closer", "qa", "tech_writer"},
)

# Cap on the inline PR diff injected into review prompts. A diff bloated by
# committed agent-tooling artifacts (.codex/, .tmp/), vendored trees, or binary
# files can blow past the model's context window — observed live: a 573 KB diff
# (99% committed .codex/ Codex-CLI junk) produced a ~169k-token QA prompt that
# tripped LiteLLM's ContextWindowExceededError on a 40,960-token model → HTTP
# 400 → QA returned zero evidence and looped. We FILTER obvious noise per-file
# sections first, THEN cap the remainder — filtering (not a head-truncation)
# because noise paths like `.codex/` sort BEFORE the real change, so a blind
# head-cut would keep the junk and drop the actual diff.
_DIFF_INJECT_MAX_CHARS = 60_000
#: 412: budget for the per-path unread/cut machine lines. A huge PR could
#: otherwise append hundreds of KB of names behind the max_chars slice; the
#: overflow is declared on a ``coordinare-unread-overflow:`` line and the
#: workflows hold on it rather than guessing coverage.
_UNREAD_META_BUDGET_CHARS = 4096
#: 412 round 39: the changed-path list rides the dispatch payload uncapped
#: from the raw GitHub diff (a mega-refactor can carry thousands of headers),
#: so it is sliced to this many entries and the overflow is declared on a
#: ``pr_changed_paths_overflow`` flag. The security workflow holds on the
#: flag instead of classifying a partial list.
_MAX_DISPATCH_CHANGED_PATHS = 512
# 131: agent tool-config dirs + build/vcs noise. Kept as a literal (NOT a runtime
# import of the performer package — it need not be importable in the coordinare
# daemon process). Canonical source of truth is
# `performer.noise_paths.AGENT_CONFIG_DIRS`; `tests/unit/test_diff_noise_drift.py`
# fails if this list ever drops an agent dir the canonical set carries.
_DIFF_NOISE_PATH_MARKERS: tuple[str, ...] = (
    # agent tool-config/state dirs (spec 131)
    ".codex/", ".claude/", ".hermes/", ".junie/", ".opencode/", ".openclaw/", ".pi/",
    ".prime/",
    # build / vcs noise
    ".tmp/", "node_modules/", "vendor/bundle/", ".venv/", "__pycache__/", ".git/",
)


def _diff_section_path(section: str) -> str:
    """Best-effort b/-side path from a diff section.

    412: prefer the ``+++ b/`` line -- it names the target exactly, so a path
    containing `` b/`` (``docs/foo b/bar.md``) cannot fool the split. Rename-
    only sections have no ``+++`` line, so the ``rename to`` path is next; the
    ``diff --git`` header is the last resort. For pure deletions (``+++``
    /dev/null) the exact ``--- a/<path>`` line beats the greedy header split;
    the quoted header form is unambiguous and parsed before the greedy
    unquoted one.
    """
    header = section.split("\n", 1)[0]
    # 412 round 17: quoted payloads carry git escape sequences -- the spans
    # are parsed independently (a quoted rename's sides differ) and the
    # b-side is decoded, matching the performer parser's spelling.
    quoted = re.match(r'^diff --git "a/(?:[^"\\]|\\.)*" "b/((?:[^"\\]|\\.)*)"$', header)
    if quoted:
        fallback = _decode_git_quoted_path(quoted.group(1))
    else:
        m = re.match(r"diff --git a/(.+) b/(.+)$", header)
        if m:
            # 412 round 10: mode-only sections have only the header, and the
            # greedy split reduces a path containing " b/" to its tail. The
            # mode-only sides are the SAME path: verify "a/<X> b/<X>" and
            # take X.
            body = header[len("diff --git "):]
            rest = body[2:] if body.startswith("a/") else ""
            verified = None
            if rest:
                for i in range(len(rest) - 2):
                    if rest[i:i + 3] == " b/" and rest[:i] == rest[i + 3:]:
                        verified = rest[i + 3:]
                        break
            fallback = verified if verified is not None else m.group(2)
        else:
            fallback = ""
    source = ""
    for line in section.split("\n", 8):
        if line.startswith("@@"):
            break
        if line.startswith("--- "):
            # The a/-side metadata line -- the exact source path, unlike the
            # header's greedy split (round 9).
            source = line[4:].strip()
            continue
        if line.startswith("+++ "):
            # 412 round 18: the timestamp split happens before the decode --
            # a real tab separates an optional timestamp suffix, and a quoted
            # payload's escaped tab only becomes real during the decode.
            rest = line[4:].strip().split("\t")[0].strip()
            if rest == "/dev/null":
                # A delete-only section: prefer the exact "--- a/<path>" over
                # the greedy header split. "/dev/null" on both sides (created
                # and deleted within one range) keeps the header fallback.
                if source and source != "/dev/null":
                    # 412 round 18: timestamp split before the decode (same
                    # reasoning as the +++ branch).
                    source = source.split("\t")[0].strip()
                    if source.startswith('"') and source.endswith('"'):
                        source = _decode_git_quoted_path(source[1:-1])
                    source = source.removeprefix("a/")
                    # 412 round 45: no trim after the decode -- the quoted
                    # payload is byte-exact and metadata whitespace was
                    # trimmed pre-decode, matching the performer parser.
                    if source:
                        return source
                return fallback
            if rest.startswith('"') and rest.endswith('"'):
                # 412 round 17: git escapes the quoted payload -- decode it,
                # matching the performer parser's spelling.
                rest = _decode_git_quoted_path(rest[1:-1])
            rest = rest.removeprefix("b/")
            if rest:
                return rest
        if line.startswith(("rename to ", "copy to ")):
            # 412 round 14: copy-only sections carry "copy to" instead of a
            # "+++" line -- the metadata is the authoritative post-image.
            # 412 round 17: a quoted metadata target is git-escaped; decode
            # it rather than stripping the quotes around the raw escapes.
            target = line.split(" ", 2)[2].strip()
            if target.startswith('"') and target.endswith('"'):
                target = _decode_git_quoted_path(target[1:-1])
            if target:
                return target
    return fallback


def _sanitize_pr_diff(raw_diff: str, *, max_chars: int = _DIFF_INJECT_MAX_CHARS) -> str:
    """Drop agent-tooling/vendor/binary per-file sections, then cap total size.

    Keeps any preamble before the first ``diff --git`` header. Appends a short
    ``[coordinare: …]`` note when anything was omitted/truncated so the model
    knows the diff is partial (the persona already instructs fetching the full
    diff via ``gh pr diff`` when needed). 412: when the cap hits, the note names
    the file cut through and every file entirely beyond it, so the reviewer's
    coverage check holds those files unread instead of passing on the visible
    subset.
    """
    sections = re.split(r"(?m)^(?=diff --git )", raw_diff)
    kept: list[tuple[str, str]] = []
    dropped_noise = 0
    dropped_binary = 0
    for sec in sections:
        if not sec.strip():
            continue
        if not sec.startswith("diff --git "):
            kept.append(("", sec))  # preamble before the first file header
            continue
        path = _diff_section_path(sec)
        if path and any(mk in path for mk in _DIFF_NOISE_PATH_MARKERS):
            dropped_noise += 1
            continue
        if "\nBinary files " in sec:
            dropped_binary += 1
            continue
        kept.append((path, sec))
    filtered = "".join(text for _, text in kept)
    truncated = len(filtered) > max_chars
    cut_through: list[str] = []
    unread: list[str] = []
    if truncated:
        filtered = filtered[:max_chars]
        offset = 0
        for path, text in kept:
            start = offset
            offset += len(text)
            if not path:
                continue
            if start < max_chars < offset:
                cut_through.append(path)
            elif start >= max_chars:
                unread.append(path)
    notes: list[str] = []
    if dropped_noise or dropped_binary:
        notes.append(
            f"omitted {dropped_noise} tooling/vendor and {dropped_binary} "
            f"binary file section(s)",
        )
    if truncated:
        notes.append(
            f"diff truncated to {max_chars} chars — run `gh pr diff <pr_url>` "
            f"for the full changes",
        )
        if unread:
            notes.append(f"unread beyond this point: {len(unread)} file(s)")
        if cut_through:
            notes.append(f"cut off inside: {len(cut_through)} file(s)")
    if notes:
        filtered = filtered.rstrip() + "\n\n[coordinare: " + "; ".join(notes) + "]\n"
        if truncated:
            # 412: one path per machine line, exact to the newline -- a path
            # may contain commas, semicolons or " b/", so a prose list would
            # be ambiguous for the parser and the model alike. The parser is
            # diffparse.unread_names_from_note; keep the two in sync. The
            # block is bounded: paths beyond the budget are declared by count
            # on the overflow line, and the workflows hold on it -- unnamed
            # files cannot be held unread by name.
            used = 0
            overflow = 0
            lines: list[str] = []
            for kind, paths in (("unread", unread), ("cut", cut_through)):
                for path in paths:
                    line = f"coordinare-{kind}: {path}"
                    cost = len(line) + 1  # the joining newline
                    if used + cost > _UNREAD_META_BUDGET_CHARS:
                        overflow += 1
                        continue
                    lines.append(line)
                    used += cost
            filtered += "".join(f"{line}\n" for line in lines)
            if overflow:
                filtered += f"coordinare-unread-overflow: {overflow}\n"
    return filtered


async def _fetch_pr_data(
    state: CoordinareState, card: dict[str, Any],
) -> tuple[str | None, list[str] | None, str]:
    """125 US3 (F1/F2): the single PR-diff fetch per dispatch evaluation.

    Returns ``(sanitized_diff, changed_files)`` from ONE ``get_pr_diff`` call;
    the documenting gate consumes ``changed_files`` and the review-role prompt
    injection consumes the sanitized diff (previously two independent fetches
    that each discarded half the result).

    Best-effort, per-consumer failure semantics preserved: any failure returns
    ``(None, None, status)`` so the gate fails open (dispatch) and the inline
    diff is omitted — the hardened review persona instructs the model to fetch
    the diff itself as a fallback, so dispatch must never be blocked by this.
    An empty diff still yields the (possibly empty) ``changed_files`` list —
    the 123 gate treats "no textual changes" as skippable.

    412: the third element tells the workflow roles why the diff is absent —
    ``"empty"`` when the fetch succeeded and produced no reviewable diff, and
    ``"unavailable"``/``"failed"`` when it could not be fetched at all. The
    workflows must not read an outage as an empty diff: an advance verdict on
    a diff that was never seen is a vacuous pass.

    FR-011: the raw diff text is NEVER logged (only length summaries at the
    injection site and an error type on failure).
    """
    github = state.get("github_service")
    pr_url = str(card.get("pr_url") or "").strip()
    card_id = str(card.get("id", ""))

    if github is None or not hasattr(github, "get_pr_diff") or not pr_url:
        return None, None, "unavailable"

    try:
        raw_diff, changed_files = await github.get_pr_diff(pr_url)
    except Exception as exc:
        logger.warning(
            "dispatch_performer.pr_data_fetch_failed",
            card_id=card_id,
            error_type=type(exc).__name__,
        )
        return None, None, "failed"

    raw_diff = raw_diff or ""
    files = [str(f) for f in (changed_files or [])]
    if not raw_diff.strip():
        return None, files, "empty"

    # Filter noise + cap so a bloated diff can't overflow the model context.
    sanitized = _sanitize_pr_diff(raw_diff)
    if not sanitized.strip():
        return None, files, "empty"
    return sanitized, files, "injected"


async def _fetch_security_pr_data(
    state: CoordinareState, card: dict[str, Any],
) -> tuple[tuple[str | None, list[str] | None, str], str | None]:
    """Bind the mutable PR diff to a head verified before and after fetching."""
    github = state.get("github_service")
    try:
        if github is None:
            return (None, None, "unavailable"), None
        before = await github.check_mergeability(card["pr_node_id"])
        head = before.get("head_ref_oid")
        data = await _fetch_pr_data(state, card)
        after = await github.check_mergeability(card["pr_node_id"])
        if isinstance(head, str) and head and head == after.get("head_ref_oid"):
            return data, head
    except Exception as exc:
        logger.warning("security_floor.head_fetch_failed", error_type=type(exc).__name__)
    return (None, None, "failed"), None


def _pending_disputes(state: CoordinareState, stage: str) -> list[dict[str, Any]]:
    """126 (D1/D6): current-round disputed ledger records raised by ``stage``.

    Scoped to ``round_status == "current"`` so a stale/corrupted previous-round
    ``disputed`` entry can't veto the verdict-cache skip or leak into the
    raiser's dispatch context.
    """
    return [
        dict(r)
        for r in (state.get("feedback_ledger") or [])
        if isinstance(r, dict)
        and r.get("raiser") == stage
        and r.get("disposition") == "disputed"
        and r.get("round_status") == "current"
    ]


async def _verdict_cache_check(
    state: CoordinareState, card: dict[str, Any], stage: str,
) -> tuple[bool, str | None]:
    """125 (contract V1-V7): decide whether a verdict stage can be skipped.

    Returns ``(should_skip, live_head)``. ``live_head`` is the remote
    ``head_ref_oid`` when it was fetched (hit or SHA-mismatch), so the
    documenting gate can reuse it without a second mergeability call.

    Skip ⇔ a recorded passing verdict for this stage matches the LIVE remote
    head exactly, with no pending feedback and no operator override forcing a
    run. Every uncertainty (missing record, wrong marker, unresolvable head,
    fetch error) dispatches — the cache can only save work, never skip on
    doubt (FR-003).
    """
    from coordinare.graph.nodes.monitor_performer import (
        EXPECTED_STAGE_MARKER,
        VERDICT_STAGES,
    )

    if stage not in VERDICT_STAGES:
        return False, None
    card_id = str(card.get("id", ""))
    # V1: an operator-forced restart always dispatches; the flag is one-shot.
    if _restart_requires_dispatch(state, stage):
        state["override_forced_dispatch"] = None
        logger.info(
            "dispatch_performer.verdict_cache_bypassed",
            reason="override_forced",
            card_id=card_id,
            performer_stage=stage,
        )
        return False, None
    # V2: queued feedback is explicit work for the stage.
    if _feedback_for_dispatch(state, stage):
        return False, None
    # V2b (126 D6): a pending dispute for this stage must be adjudicated by a
    # real run — a cached verdict never silently swallows a dispute.
    if _pending_disputes(state, stage):
        logger.info(
            "dispatch_performer.verdict_cache_bypassed",
            reason="pending_dispute",
            card_id=card_id,
            performer_stage=stage,
        )
        return False, None
    # V3/V5: a recorded verdict must exist and carry the stage's own passing
    # marker (cross-wired markers never skip).
    record = (state.get("stage_verdicts") or {}).get(stage)
    if not isinstance(record, dict):
        return False, None
    recorded_head = str(record.get("head_sha") or "").strip()
    if not recorded_head or record.get("verdict") not in EXPECTED_STAGE_MARKER.get(stage, frozenset()):
        return False, None
    # V4: compare against the LIVE remote head — never coordinare's own
    # bookkeeping, so an out-of-band push can never be skipped over.
    github = state.get("github_service")
    pr_node_id = str(card.get("pr_node_id") or "").strip()
    if github is None or not hasattr(github, "check_mergeability") or not pr_node_id:
        return False, None
    try:
        mc = await github.check_mergeability(pr_node_id)
    except Exception as exc:
        logger.warning(
            "dispatch_performer.verdict_cache_head_fetch_failed",
            card_id=card_id,
            performer_stage=stage,
            error_type=type(exc).__name__,
        )
        return False, None
    live_head = (
        str((mc or {}).get("head_ref_oid") or "").strip()
        if isinstance(mc, dict)
        else ""
    )
    if not live_head:
        return False, None
    # V6: exact SHA match required.
    if recorded_head != live_head:
        return False, live_head
    # V7: skip — distinguishable from the 123 doc gate's no_doc_changes (N3).
    logger.info(
        "dispatch_performer.stage_skipped",
        reason="verdict_cached",
        card_id=card_id,
        performer_stage=stage,
        head_sha=live_head,
    )
    return True, live_head


def _should_skip_documenting(changed_files: list[str]) -> bool:
    """123 US1 (FR-001/FR-002): True when the PR diff changes no ``docs/`` path.

    When a PR touches no documentation, the documenting (tech_writer) stage has
    nothing to do and can be skipped.  An empty ``changed_files`` list (no
    textual changes — e.g. a diff of only binary/image files) also skips, since
    there is likewise no doc content for the tech_writer to maintain.
    """
    return not any(str(path).startswith("docs/") for path in changed_files)


async def _documenting_sha_gate(
    state: CoordinareState,
    card: dict[str, Any],
    live_head: str | None,
) -> tuple[bool, str, int] | None:
    """125 US2 (contract D1-D3): the SHA-keyed documenting gate.

    When a prior documentation pass exists (``stage_verdicts["documenting"]``)
    and the live head is known, ask the compare API what changed between the
    last documented SHA and the current head.  Returns ``(skip, reason,
    file_count)`` when the compare ANSWERED the question (D1 skip / D2
    dispatch), or ``None`` when it could not (no prior pass, no live head,
    compare failure/cap) — the caller then falls back to the 123 whole-PR
    gate (D3→D4) and ultimately to dispatch (D5).
    """
    verdicts = state.get("stage_verdicts") or {}
    record = verdicts.get("documenting")
    s_doc = (
        str(record.get("head_sha") or "").strip()
        if isinstance(record, dict)
        else ""
    )
    if not s_doc or not live_head:
        return None
    github = state.get("github_service")
    pr_url = str(card.get("pr_url") or "").strip()
    if github is None or not hasattr(github, "compare_changed_files") or not pr_url:
        return None
    try:
        delta_files = await github.compare_changed_files(pr_url, s_doc, live_head)
    except Exception as exc:
        logger.warning(
            "dispatch_performer.doc_gate_compare_failed",
            card_id=str(card.get("id", "")),
            error_type=type(exc).__name__,
        )
        return None
    skip = _should_skip_documenting(delta_files)
    return skip, "no_doc_changes_since_last_pass", len(delta_files)


async def _pre_dispatch_rebase_guard(state: CoordinareState, card_id: str) -> bool:
    """097/555: route a conflicting/behind in-flight branch to the implementer.

    Returns ``True`` to proceed with dispatch, ``False`` to skip this cycle.

    555: coordinare never rebases. This guard only *classifies* the open-PR
    branch from the platform's mergeability verdict. On divergence it queues a
    divergence instruction for the implementer (who brings the branch up to
    date in its own container) and either dispatches right away (the stage is
    already the implementer) or reroutes and dispatches on the NEXT cycle (so
    ``check_inflight`` re-validates the mutated stage — 097 FR-004).

    Fail-open (555 FR-005): disabled, no open PR, missing deps, unknown
    mergeability, unreadable main, unidentifiable branch or any error all return
    ``True``. The one refusal is the anti-thrash case: the implementer was
    already asked about this exact (main, head) and neither moved (FR-007).
    That is not a silent wait: the card is escalated to ``blocked`` with the
    reason, so a human sees it (FR-013).
    A dispatch already carrying pending feedback (incl. the divergence
    instruction) is let through unchanged so resolution is never starved.
    """
    from coordinare.services.rebase import implementer_rebase_enabled

    if not implementer_rebase_enabled(state.get("config")):
        return True
    gate = _rebase_guard_gate(state)
    if gate is None:
        return True
    _card, pr_node_id, github, config = gate
    try:
        return await _rebase_guard_classify(state, card_id, github, config, pr_node_id)
    except Exception as exc:  # a guard bug must never block dispatch
        logger.warning(
            "dispatch_performer.pre_dispatch_guard_failed",
            card_id=card_id, error=str(exc),
        )
        return True


def _rebase_guard_gate(state: CoordinareState) -> tuple[dict[str, Any] | None, str | None, Any, Any] | None:
    """Sync gate: stage-owned unfinished feedback + prerequisites."""
    # A feedback-driven dispatch (review feedback, or the 555 divergence
    # instruction) carries explicit work for the performer — let it through so the
    # guard never starves the resolution path it set up on a prior cycle.
    # A delivered batch remains pending until confirmed completion, including
    # replacement after restart. Once acknowledged, the anti-thrash marker
    # applies again; a different stage's batch never bypasses this guard.
    if _feedback_for_dispatch(state, str(state.get("performer_stage") or "implementing")):
        return None

    card = state.get("current_card") or {}
    pr_url = card.get("pr_url") if isinstance(card, dict) else None
    pr_node_id = str(card.get("pr_node_id") or "").strip() if isinstance(card, dict) else ""
    github = state.get("github_service")
    config = state.get("config")
    # Guard N/A → dispatch as today: no open published PR (first run that will
    # create the branch), or missing deps (FR-006).
    if not (pr_url and pr_node_id and github is not None and config is not None):
        return None
    return card, pr_node_id, github, config


async def _rebase_guard_classify(state: CoordinareState, card_id: str, github: Any, config: Any, pr_node_id: str | None) -> bool:
    """Classify the branch; True = dispatch now, False = skip this cycle."""
    import contextlib

    from coordinare.services.rebase import (
        _live_pr_allows_rebase,
        classify_pre_dispatch,
        fetch_main_sha,
        request_implementer_rebase,
        side_writer_active,
    )

    current_main = state.get("last_known_main_sha")
    if not current_main:
        with contextlib.suppress(Exception):
            current_main = await fetch_main_sha(github)
    if not current_main:
        return True  # main unknown: no anti-thrash anchor, so never classify on a guess

    mc = await github.check_mergeability(pr_node_id)
    raw = mc.get("mergeable_raw") or ""
    mss = mc.get("merge_state_status") or ""
    head = mc.get("head_ref_oid") or ""
    decision = classify_pre_dispatch(raw, mss, head, state, current_main)

    if decision == "proceed":
        return True
    if decision == "unknown":
        logger.info(
            "dispatch_performer.pre_dispatch_mergeability_unknown",
            card_id=card_id, mergeable=raw or "?",
        )
        return True
    if decision == "blocked_thrash":
        # Confirmed CONFLICTING/BEHIND and the implementer was already asked
        # about this same (main, head): do NOT dispatch a fresh performer onto
        # it, and do not wait silently either — block the card so a human sees it.
        branch = str(mc.get("head_ref_name") or "")
        logger.warning(
            "dispatch_performer.pre_dispatch_held_on_conflict",
            card_id=card_id, branch=branch, escalated=True,
        )
        verdict = "conflicts with" if raw.upper() == "CONFLICTING" else "is behind"
        state["phase"] = "blocked"
        state["slot_queued_since"] = None
        state["open_questions"] = redact_state_value([
            f"Branch `{branch or '?'}` still {verdict} main (`{current_main[:8]}`) after the "
            f"implementer was asked to rebase it at head `{head[:8]}`, and neither has moved "
            "since. Rebase the branch onto main by hand and push, or leave an instruction on "
            "the issue, then unblock the card.",
        ])
        return False

    # decision == "request". Source the branch from the PR (head_ref_name), NOT
    # workspace_branch (which may be unset pre-dispatch).
    branch = str(mc.get("head_ref_name") or state.get("workspace_branch") or "")
    if not branch.startswith("coordinare/"):
        logger.warning(
            "dispatch_performer.pre_dispatch_branch_unknown",
            card_id=card_id, mergeable=raw or "?",
        )
        return True
    if side_writer_active(state):
        # 165: a documenter side run may still push to this branch; rewriting
        # history under it would strand that push. Dispatch as usual, ask later.
        logger.info("dispatch_performer.pre_dispatch_side_writer_active", card_id=card_id)
        return True
    if not await _live_pr_allows_rebase(state, github, card_id):
        return True  # PR closed or lifecycle unreadable: nothing to ask for

    prior_stage = str(state.get("performer_stage") or "")
    request_implementer_rebase(
        state, card_id=card_id, branch=branch, main_sha=current_main, head_sha=head,
        conflicting=raw.upper() == "CONFLICTING", reason="pre_dispatch",
        prev_main_sha=current_main,
    )
    # Record the main we reconciled against (mirror check_board), so the
    # marker comparison stays consistent across cycles.
    state["last_known_main_sha"] = current_main
    if prior_stage == "implementing":
        return True  # same (card, stage) mutex: dispatch now, carrying the instruction
    # Another stage was due. Defer exactly one cycle so check_inflight
    # re-validates the implementer stage; the queued feedback then passes the gate.
    logger.info(
        "dispatch_performer.pre_dispatch_rerouted_to_implementer",
        card_id=card_id, from_stage=prior_stage,
    )
    return False


async def _inflight_gates(state: CoordinareState, card_id: str, performer_stage: str) -> CoordinareState | None:
    """Side-writer probe, in-flight check and multi-PR divergence guard."""
    from coordinare.services.dispatch_guard import check_inflight
    side_writer = state.get("documenting_side") or {}
    if performer_stage == "documenting" and isinstance(side_writer, dict):
        if side_writer.get("status") == "running":
            logger.info("documenting_side.final_waiting", card_id=card_id)
            return state
        if side_writer.get("writer_active"):
            state["phase"] = "blocked"
            state["system_error_reason"] = "Early documenter status is unavailable; confirm that its writer has stopped before final documentation can run."
            logger.warning("documenting_side.writer_unconfirmed", card_id=card_id)
            return state

    guard = await check_inflight(state, card_id, performer_stage)
    if guard.advice == "refuse":
        # Another in-flight session for this (card, stage) already
        # exists and is live.  Return state UNMODIFIED so the graph
        # loops back through monitor_performer for the existing
        # session.  The structured log event is emitted from
        # check_inflight (`dispatch_performer.in_flight_guard_tripped`).
        return state

    # 076 (T112, FR-024): multi-PR detection at the DISPATCH trigger.
    # If we'd be about to launch a performer for a card with > 1
    # open PR on the canonical prefix, refuse with a structured
    # event so the operator can resolve the divergence manually.
    try:
        from coordinare.services.dispatch_guard import detect_multi_pr_divergence

        github = state.get("github_service")
        current_card = state.get("current_card") or {}
        pr_url = current_card.get("pr_url") if isinstance(current_card, dict) else None
        owner, repo = _owner_repo_from_pr_url(pr_url) if pr_url else (None, None)
        if github is not None and owner and repo:
            divergence = await detect_multi_pr_divergence(
                state,
                card_id,
                github_service=github,
                owner=owner,
                repo=repo,
                trigger="dispatch",
            )
            if divergence is not None:
                logger.warning(
                    "dispatch_performer.multi_pr_divergence_refused",
                    card_id=card_id,
                    pr_numbers=divergence.get("pr_numbers"),
                )
                return state
    except Exception as _exc:  # pragma: no cover — exercised via test_multi_pr_check_crash
        # Detection failure MUST NOT block dispatch — that path
        # historically produced today's bug.  Log and proceed.
        logger.warning(
            "dispatch_performer.multi_pr_divergence_check_crashed",
            card_id=card_id,
            error=str(_exc),
        )
    return None


def _dispatch_stopping(state: CoordinareState) -> bool:
    # The event is shared even when LangGraph or session fanout copied state
    # before stop() set the top-level boolean. stop() logs this once per daemon.
    stop_event = state.get("stop_event")
    return bool(state.get("stopping") or (stop_event is not None and stop_event.is_set()))


async def dispatch_performer(state: CoordinareState) -> CoordinareState:
    """Refuse shutdown work before applying overrides or acquiring slots."""
    if _dispatch_stopping(state):
        # Preserve dispatching, card, stage and feedback for boot reconciliation.
        return state
    return await _dispatch_performer_guarded(state)


async def _dispatch_performer_guarded(state: CoordinareState) -> CoordinareState:
    """Apply operator overrides and enforce per-card dispatch admission.

    076 (FR-001, FR-006, T034): acquire the per-``(card_id, performer_stage)``
    mutex and check the in-flight guard BEFORE delegating to the underlying
    dispatch body.  The mutex prevents two concurrent graph invocations
    from both passing the guard.  The guard prevents a second dispatch when
    a session is already in flight for the same ``(card, stage)``.

    If either identifier is unavailable (e.g. cold start with no current_card),
    the dispatch falls through to the existing body unguarded — the
    body's own missing-prerequisites check will handle it.

    The pending-override path (031) runs before the mutex on purpose:
    operator skip/restart signals must not be blocked by a stuck mutex,
    and they explicitly mutate ``performer_stage`` / ``current_card`` so
    their identifiers are not stable until they have been applied.
    """
    from coordinare.graph.nodes.monitor_performer import _apply_pending_override
    from coordinare.services.dispatch_guard import dispatch_mutex

    # Apply any operator override OUTSIDE the mutex.  Override return values
    # are honoured directly (some terminate dispatch entirely; the
    # `dispatching` branch falls through into the guarded body below).
    override_result = _apply_pending_override(state)
    if override_result is not None:
        new_phase = override_result.get("phase")
        if new_phase != "dispatching":
            # Override produced a terminal-for-this-cycle state (blocked /
            # monitoring_pr); honour it directly.  The body in
            # _dispatch_performer_body will not run.
            # 354: leaving dispatching ends the current queue stint — the
            # next queue (after an unblock or restart) re-stamps from
            # scratch, so the board never reports a wait that spans the
            # block.
            override_result["slot_queued_since"] = None
            github_for_override = state.get("github_service")
            return await _apply_override_terminal(override_result, state.get("current_card"), github_for_override)
        # Override kept us in dispatching with mutated state — proceed.
        state = override_result
        # 354: the override may move the card to another role — any prior
        # queued-for-slot wait belongs to the old queue, not this one. The
        # next at-capacity cycle re-stamps from now.
        state["slot_queued_since"] = None

    card = state.get("current_card")
    performer_stage = str(state.get("performer_stage") or "")
    card_id = str(card.get("id", "")) if isinstance(card, dict) else ""

    if not card_id or not performer_stage:
        # No identifiers → cannot acquire a per-card mutex.  The body's
        # missing-prerequisites branch handles this safely (sets phase=idle).
        return await _dispatch_performer_body(state)

    from coordinare.services.pipeline_budget import dispatch_has_pipeline_slot

    if not dispatch_has_pipeline_slot(state, card_id):
        logger.info("dispatch_performer.pipeline_capacity", card_id=card_id)
        state["phase"] = "dispatching"
        return state

    async with dispatch_mutex(card_id, performer_stage):
        inflight = await _inflight_gates(state, card_id, performer_stage)
        if inflight is None and not await _retained_feedback_retry_is_open(state, performer_stage):
            state["phase"] = "monitoring_pr"
            state["slot_queued_since"] = None
            inflight = state
        if inflight is not None:
            return inflight
        # 097/555: pre-dispatch divergence guard. We are past check_inflight (no
        # performer is running for this (card, stage) — FR-004 holds by
        # construction) and about to start one. If this in-flight card's open-PR
        # branch is CONFLICTING/BEHIND main, the implementer is asked to bring it
        # up to date; coordinare itself never rebases. Opt-in, and fails open
        # (proceeds with a normal dispatch) on any error or when it cannot act.
        if not await _pre_dispatch_rebase_guard(state, card_id):
            # Rerouted to the implementer (phase stays "dispatching"; it is
            # dispatched next cycle), or escalated to "blocked" because this
            # exact (main, head) was already handed out and nothing moved.
            return state

        return await _dispatch_performer_body(state)


async def _retained_feedback_retry_is_open(state: CoordinareState, performer_stage: str) -> bool:
    card = state.get("current_card") or {}
    batch = state.get("dispatched_feedback") or {}
    if batch.get("stage") != performer_stage or not batch.get("items") or not card.get("pr_url"):
        return True
    return await retained_pr_is_open(state.get("github_service"), card, state=state)


def _owner_repo_from_pr_url(pr_url: str | None) -> tuple[str | None, str | None]:
    """Extract (owner, repo) from a github.com PR URL.  None on failure."""
    if not isinstance(pr_url, str):
        return None, None
    import re
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/\d+", pr_url)
    if not m:
        return None, None
    return m.group(1), m.group(2)


async def _apply_override_terminal(
    override_result: CoordinareState,
    card: dict[str, Any] | None,
    github: Any,
) -> CoordinareState:
    """Handle the non-`dispatching` outcomes of `_apply_pending_override`.

    Extracted from the original dispatch_performer body so the guarded
    body itself never sees an override-finalising state.  Mirrors the
    pre-076 behaviour exactly.
    """
    board_provider = board_of(override_result, github)
    new_phase = override_result.get("phase")
    if new_phase == "monitoring_pr" and github is not None:
        effective_card = override_result.get("current_card", card)
        if not isinstance(effective_card, dict):
            return override_result
        card_id = str(effective_card.get("id", ""))
        pr_url = effective_card.get("pr_url")
        pr_node_id = effective_card.get("pr_node_id")
        if pr_url and pr_node_id:
            try:
                await move_card_or_warn(board_provider, card_id, "IN_REVIEW")
            except Exception:
                logger.warning("override.skip_move_card_failed", card_id=card_id)
        else:
            override_result["phase"] = "system_error"
            override_result["system_error_count"] = override_result.get("system_error_count", 0) + 1
            override_result["system_error_reason"] = (
                "Skip override reached final stage but pr_url or pr_node_id is missing"
            )
            override_result["system_error_last_at"] = datetime.now(UTC)
            override_result["system_error_notified"] = False
            updated_card = override_result.get("current_card")
            if isinstance(updated_card, dict):
                previous_status = updated_card.get("previous_status")
                if previous_status is not None:
                    updated_card["status"] = previous_status
                override_result["current_card"] = updated_card
        return override_result
    # Blocked or any other non-dispatching terminal — return as-is.
    return override_result


async def _run_dispatch_gates(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Sequential dispatch gates; each returns a terminal state or None."""
    # Each gate returns a terminal CoordinareState to short-circuit the
    # dispatch, or None to proceed to the next gate.
    for gate in (
        _persona_scope_skip,
        _stage_advance_gates,
        _documenting_gate_skip,
        _closed_pr_churn_gate,
        _recover_pr_context,
        _acquire_via_slot_manager,
    ):
        terminal = await gate(state, ctx)
        if terminal is not None:
            return terminal
    return None


async def _dispatch_performer_body(state: CoordinareState) -> CoordinareState:
    """Original dispatch_performer body (pre-076 logic).

    Reads ``performer_stage`` from state, resolves the service from
    ``performer_services[performer_stage]``, performs a health check,
    prepares the workspace, and dispatches the card.  On success the phase
    transitions to ``monitoring_performer``.

    If the resolved service is ``None`` the stage is skipped by calling
    ``_advance_stage`` from ``monitor_performer``.

    Called by the public ``dispatch_performer`` only after the in-flight
    guard + per-card mutex have authorised the dispatch (T034).  The
    pending-override handling that used to live here has been hoisted
    into ``dispatch_performer`` so the override path runs outside the
    mutex (overrides MUST NOT block on a stuck dispatch).
    """
    card: dict[str, Any] | None = state.get("current_card")
    github = state.get("github_service")
    board_provider = board_of(state)
    # 076 (T034): The pending-override handler used to live here.  It has
    # been hoisted into the public ``dispatch_performer`` wrapper so the
    # override path runs OUTSIDE the per-card mutex.  By the time this
    # body runs, the override (if any) has already been applied to state.
    performer_stage: str = state.get("performer_stage", "")
    performer_services: dict[str, Any] = state.get("performer_services", {})
    if not isinstance(card, dict) or github is None or not performer_stage:
        logger.warning(
            "dispatch_performer.missing_prerequisites",
            has_card=isinstance(card, dict),
            has_github=github is not None,
            performer_stage=performer_stage,
        )
        state["phase"] = "idle"
        return state
    # PR-dependent stages cannot run without PR identifiers. If they're missing,
    # recover from the linked issue's open PR when possible; otherwise route
    # back to implementing so a fresh PR can be created.
    card_id = str(card.get("id", ""))
    issue_id = str(card.get("issue_id") or "").strip()
    ctx: dict[str, Any] = {
        "card": card,
        "github": github,
        "board_provider": board_provider,
        "performer_stage": performer_stage,
        "card_id": card_id,
        "issue_id": issue_id,
        "performer_services": performer_services,
    }
    terminal = await _run_dispatch_gates(state, ctx)
    if terminal is not None:
        return terminal
    service = ctx["service"]
    # 048: If we acquired a slot from the SlotManager, we must release it
    # on any early error return (health check, workspace, transport failure)
    # to prevent slot leaks.
    def _release_slot_on_error() -> None:
        slot_manager = ctx.get("slot_manager")
        if slot_manager is not None and hasattr(slot_manager, "release") and service is not None:
            slot_manager.release(ctx["performer_stage"], ctx["card_id"])

    terminal = await _check_service_health(
        state, service, ctx["performer_stage"], ctx["card_id"],
        _release_slot_on_error,
    )
    if terminal is not None:
        return terminal
    # --- Workspace setup (011) ---
    workspace_manager = state.get("workspace_manager")
    workspace_info = None
    # 402: a stage provider works from GitHub: no clone, no env cache, no mounts.
    external_stage = getattr(service, "external_stage", False) is True
    if workspace_manager is not None and not external_stage:
        workspace_info, terminal = await _setup_workspace(
            state, ctx["card"], ctx["card_id"], ctx["performer_stage"],
            workspace_manager, ctx["board_provider"], _release_slot_on_error,
            service=service,
        )
        if terminal is not None:
            return terminal
        ctx["workspace_info"] = workspace_info
        ctx["workspace_manager"] = workspace_manager
    card_context, role = _base_card_context(
        state, ctx["card"], ctx["card_id"], ctx["performer_stage"],
    )
    ctx["card_context"] = card_context
    ctx["role"] = role
    await _inject_documentation_findings(state, ctx)
    reset_blueprint_for_architect(state, performer_stage)
    inject_briefs(card_context, state, role=role)
    await _inject_pr_context(state, ctx)
    _apply_role_tuning(state, card_context, role)
    _apply_persona_scope_tier(state, ctx["card_id"], role, ctx["card_context"])
    _apply_local_test_gate(state, card_context, role)
    # 428: LAST in the tuning sequence — a retuned knob is the final word on
    # its payload key, over both the role tuning and the persona tier.
    _apply_observer_retune_overrides(state, card_context)
    _extra_volumes, terminal = (None, None) if external_stage else await _prepare_env_dispatch(
        state, service, ctx["card_id"], ctx["performer_stage"], card_context,
        _release_slot_on_error,
    )
    if terminal is not None:
        return terminal
    return await _execute_dispatch(state, ctx, _extra_volumes, _release_slot_on_error)


async def _persona_scope_skip(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Persona scope tiering: advance past skip-depth roles (FR-008/FR-010)."""
    performer_stage = ctx["performer_stage"]
    card_id = ctx["card_id"]
    # Persona scope skip routing (FR-008, FR-010): if the persona has opted
    # into scope tiering and the classifier set depth=skip, advance past it.
    # Closer is scope-invariant (FR-009) so applying uniformly is safe.
    scope_role = _persona_role_for_stage(performer_stage)
    if scope_role is not None and card_id:
        slice_dict, scope_behavior = _resolve_persona_slice_and_behavior(
            state, card_id, scope_role,
        )
        if (
            slice_dict is not None
            and scope_behavior is not None
            and slice_dict.get("depth") == "skip"
        ):
            logger.info(
                "persona_scope.persona_skipped",
                card_id=card_id,
                persona=scope_role,
                performer_stage=performer_stage,
                focus=slice_dict.get("focus"),
                overrides=slice_dict.get("overrides") or [],
            )
            updates = _advance_stage(state)
            for key, value in updates.items():
                state[key] = value  # type: ignore[literal-required]
            return state
    return None


async def _stage_advance_gates(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Blueprint dispatch and verdict-cache short-circuit (125 US3)."""
    performer_stage = ctx["performer_stage"]
    card_id = ctx["card_id"]
    card = ctx["card"]
    # NOTE (125 rebase onto 124): spec 124 removed the docs-path skip so its
    # living-wiki documenter always runs. Per an explicit product decision,
    # 125 RESTORES conditional documenting with the SHA-keyed gate below —
    # this reverses 124's always-run behaviour and needs 124-owner sign-off.
    # Caveat: 124's documenter derives the wiki from CODE changes, so a
    # docs/-path-only skip can under-run the wiki on code-only PRs; revisit
    # the skip predicate with the 124 owner if that matters.
    # 125 (contract V1-V7): verdict-cache skip. A verdict stage whose recorded
    # passing verdict matches the LIVE remote head exactly has nothing new to
    # verify — advance as if it completed. Fail-open everywhere: any missing
    # record/override/pending-feedback/head uncertainty dispatches normally.
    # ``live_head`` (when fetched) is reused by the documenting gate below so
    # one mergeability call powers both decisions.
    # 331: a blueprint planned against unchanged requirements is still valid,
    # so re-running the architect after a restart is pure waste (website #160
    # produced the same "add architecture plan" commit three times). Placed
    # BEFORE reset_blueprint_for_architect so reuse short-circuits the reset.
    if blueprint_reuse_allowed(state, performer_stage):
        logger.info(
            "dispatch_performer.stage_skipped",
            reason="blueprint_reused",
            card_id=card_id,
            performer_stage=performer_stage,
        )
        updates = _advance_stage(state)
        for key, value in updates.items():
            state[key] = value  # type: ignore[literal-required]
        return state

    live_head: str | None = None
    if isinstance(card, dict) and card_id:
        cache_skip, live_head = await _verdict_cache_check(
            state, card, performer_stage,
        )
        if cache_skip:
            updates = _advance_stage(state)
            for key, value in updates.items():
                state[key] = value  # type: ignore[literal-required]
            return state
    ctx["live_head"] = live_head
    return None


async def _documenting_gate_skip(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Documenting-stage SHA gate; stashes the shared PR fetch in ctx."""
    performer_stage = ctx["performer_stage"]
    card_id = ctx["card_id"]
    card = ctx["card"]
    live_head = ctx["live_head"]
    # Documenting gate (123 US1 + 125 US2, contract D0-D5).  D0: queued relay
    # feedback is explicit work — never gate it away.  D1-D2: with a prior
    # documentation pass, the compare between the last documented SHA and the
    # live head decides (this is what stops tech_writer's own earlier commits
    # from re-triggering the stage forever).  D3→D4: compare unavailable falls
    # back to the 123 whole-PR gate (also the no-prior-pass path).  D5: when
    # nothing can be fetched, dispatch — never skip on an unknown diff.
    # ``pr_data`` is the shared single fetch (125 US3): the gate's fallback and
    # the review-role diff injection below both consume it.
    pr_data: tuple[str | None, list[str] | None, str] | None = None
    if performer_stage == "documenting" and not _feedback_for_dispatch(state, performer_stage) and not _restart_requires_dispatch(state, performer_stage):
        sha_gate = await _documenting_sha_gate(state, card, live_head)
        skip_doc = False
        skip_reason = ""
        skip_count = 0
        if sha_gate is not None:
            skip_doc, skip_reason, skip_count = sha_gate
        else:
            pr_data = await _fetch_pr_data(state, card)
            changed_files = pr_data[1]
            if changed_files is not None and _should_skip_documenting(changed_files):
                skip_doc = True
                skip_reason = "no_doc_changes"
                skip_count = len(changed_files)
        if skip_doc:
            logger.info(
                "dispatch_performer.stage_skipped",
                reason=skip_reason,
                card_id=card_id,
                performer_stage=performer_stage,
                changed_file_count=skip_count,
            )
            updates = _advance_stage(state)
            for key, value in updates.items():
                state[key] = value  # type: ignore[literal-required]
            return state
    ctx["pr_data"] = pr_data
    return None


async def _closed_pr_churn_gate(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Defers dispatch when the linked PR is closed or merged (churn)."""
    performer_stage = ctx["performer_stage"]
    card_id = ctx["card_id"]
    card = ctx["card"]
    issue_id = ctx["issue_id"]
    github = ctx["github"]
    board_provider = ctx["board_provider"]
    # 053: Guard against repeated PR churn for the same issue.
    config = state.get("config")
    raw_closed_pr_limit = getattr(config, "max_closed_pr_attempts_per_issue", 0) if config else 0
    closed_pr_limit = raw_closed_pr_limit if isinstance(raw_closed_pr_limit, int) else 0
    raw_transport_timeout = getattr(config, "transport_timeout_seconds", 30) if config else 30
    closed_pr_count_timeout_seconds = (
        float(raw_transport_timeout)
        if isinstance(raw_transport_timeout, int | float) and raw_transport_timeout > 0
        else 30.0
    )
    if performer_stage == "implementing" and issue_id and closed_pr_limit > 0:
        pr_url = str(card.get("pr_url") or "").strip()
        pr_node_id = str(card.get("pr_node_id") or "").strip()
        has_open_pr = bool(pr_url and pr_node_id)
        if not has_open_pr and hasattr(github, "find_pr_for_issue"):
            recovered = None
            try:
                recovered = await github.find_pr_for_issue(issue_id)
            except Exception as exc:
                logger.warning(
                    "dispatch_performer.pr_recovery_check_failed",
                    card_id=card_id,
                    issue_id=issue_id,
                    error=str(exc),
                )
            if recovered and recovered.get("pr_url") and recovered.get("pr_node_id"):
                card["pr_url"] = recovered["pr_url"]
                card["pr_node_id"] = recovered["pr_node_id"]
                _set_current_card(state, card)
                has_open_pr = True
        if not has_open_pr and hasattr(github, "count_closed_prs_for_issue"):
            closed_count = 0
            try:
                closed_count = await asyncio.wait_for(
                    github.count_closed_prs_for_issue(issue_id),
                    timeout=closed_pr_count_timeout_seconds,
                )
            except TimeoutError:
                logger.warning(
                    "dispatch_performer.closed_pr_count_timeout",
                    card_id=card_id,
                    issue_id=issue_id,
                    timeout_seconds=closed_pr_count_timeout_seconds,
                )
            except Exception as exc:
                logger.warning(
                    "dispatch_performer.closed_pr_count_failed",
                    card_id=card_id,
                    issue_id=issue_id,
                    error=str(exc),
                )
            if closed_count >= closed_pr_limit:
                logger.warning(
                    "dispatch_performer.closed_pr_limit_reached",
                    card_id=card_id,
                    issue_id=issue_id,
                    closed_pr_count=closed_count,
                    limit=closed_pr_limit,
                )
                try:
                    await move_card_or_warn(board_provider, card_id, "BLOCKED")
                except Exception as exc:
                    logger.warning(
                        "dispatch_performer.move_card_to_blocked_failed",
                        card_id=card_id,
                        error=str(exc),
                    )
                state["phase"] = "blocked"
                state["open_questions"] = redact_state_value([
                    (
                        f"Card has {closed_count} closed {'PR' if closed_count == 1 else 'PRs'} (limit: {closed_pr_limit}). "
                        "Blocking new PR creation. Please review prior PRs and decide whether to "
                        "resume manually, reset branch strategy, or close the card."
                    ),
                ])
                return state
    return None


async def _recover_pr_context(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Recovers PR identifiers from the linked issue when missing."""
    performer_stage = ctx["performer_stage"]
    card = ctx["card"]
    issue_id = ctx["issue_id"]
    github = ctx["github"]
    if performer_stage in _PR_REQUIRED_STAGES and issue_id:
        pr_url = str(card.get("pr_url") or "").strip()
        pr_node_id = str(card.get("pr_node_id") or "").strip()
        if not (pr_url and pr_node_id):
            recovered_pr: dict[str, str] | None = None
            if hasattr(github, "find_pr_for_issue"):
                try:
                    recovered_pr = await github.find_pr_for_issue(issue_id)
                except Exception as exc:
                    logger.warning(
                        "dispatch_performer.pr_recovery_failed",
                        card_id=str(card.get("id", "")),
                        performer_stage=performer_stage,
                        issue_id=issue_id,
                        error=str(exc),
                    )
            if recovered_pr and recovered_pr.get("pr_url") and recovered_pr.get("pr_node_id"):
                card["pr_url"] = recovered_pr["pr_url"]
                card["pr_node_id"] = recovered_pr["pr_node_id"]
                _set_current_card(state, card)
            else:
                lifecycle: list[str] = list(state.get("lifecycle_sequence") or [])
                fallback_stage = "implementing" if "implementing" in lifecycle else ""
                if fallback_stage and fallback_stage != performer_stage:
                    logger.warning(
                        "dispatch_performer.missing_pr_context_fallback",
                        card_id=str(card.get("id", "")),
                        from_stage=performer_stage,
                        to_stage=fallback_stage,
                    )
                    state["performer_stage"] = fallback_stage
                    state["phase"] = "dispatching"
                    state["agent_dispatch"] = {}
                    state["agent_dispatch_at"] = None
                    return state
                logger.error(
                    "dispatch_performer.missing_pr_context_blocked",
                    card_id=str(card.get("id", "")),
                    performer_stage=performer_stage,
                )
                state["phase"] = "blocked"
                state["open_questions"] = redact_state_value([
                    (
                        f"Cannot run stage '{performer_stage}' because PR context is missing "
                        "(`pr_url`/`pr_node_id`) and no open PR could be recovered from "
                        "the linked issue."
                    ),
                ])
                return state
    return None


async def _acquire_via_slot_manager(state: CoordinareState, ctx: dict[str, Any]) -> CoordinareState | None:
    """Acquires a service slot (048) and stashes service/slot in ctx."""
    performer_stage = ctx["performer_stage"]
    card_id = ctx["card_id"]
    performer_services = ctx["performer_services"]
    # 048: Resolve the service for this stage via SlotManager if available.
    # The SlotManager enforces per-role max_concurrency and returns a free
    # service instance, or None if at capacity (card retries next cycle).
    slot_manager = state.get("slot_manager")
    service: AgentServiceProtocol | None = None
    # 402: a role a stage provider fills (Scrutare for reviewer) dispatches to it, and
    # takes no performer slot. The symphony's effective config decides.
    handled, terminal = await claim_stage_provider(state, ctx)
    if handled:
        return terminal
    if slot_manager is not None and hasattr(slot_manager, "acquire"):
        service = slot_manager.acquire(
            performer_stage, card_id, config=state.get("config"),
        )
        if service is None and hasattr(slot_manager, "is_at_capacity") and slot_manager.is_at_capacity(performer_stage):
            # At capacity — card waits. Return without changing phase so
            # the next poll cycle retries.
            # 354: stamp the FIRST cycle this card wanted a slot and none
            # was free; the dashboard renders the real wait from it. Later
            # queued cycles must not overwrite the stamp, and it clears
            # the moment the card acquires a slot below.
            if state.get("slot_queued_since") is None:
                state["slot_queued_since"] = datetime.now(UTC)
            logger.info(
                "dispatch_performer.at_capacity",
                performer_stage=performer_stage,
                card_id=card_id,
            )
            return state
        # 354: a slot is in hand (acquired, or the stage falls back to the
        # legacy single-service path) — whatever wait the card endured is
        # over, so the queued marker resets.
        state["slot_queued_since"] = None
        # If slot_manager returned None but NOT at capacity:
        # - Stage has no pool (unknown) → fall through to legacy
        # - Stage has pool with max=0 (disabled) → don't fall through
        #   (skip the role, same as if not configured)
        if service is None:
            pool = slot_manager.pools.get(performer_stage) if hasattr(slot_manager, "pools") else None
            if pool is not None and pool.max_concurrency <= 0:
                service = None  # disabled — will be skipped below
            else:
                service = performer_services.get(performer_stage)
    else:
        # Legacy path: single service per stage (backward compatible)
        service = performer_services.get(performer_stage)

    # Fallback to legacy agent_service only when performer_services is empty
    # (backward compatibility with pre-019 configurations).
    if service is None and not performer_services:
        service = state.get("agent_service")

    # 402: a symphony that names no provider is never sent to the global one.
    refused = await refuse_provider_default(state, ctx, service, slot_manager)
    if refused is not None:
        return refused

    if service is None:
        # No service configured for this stage -- skip to the next role.
        logger.info(
            "dispatch_performer.no_service_for_stage",
            performer_stage=performer_stage,
        )
        updates = _advance_stage(state)
        for key, value in updates.items():
            state[key] = value  # type: ignore[literal-required]
        return state
    ctx["service"] = service
    ctx["slot_manager"] = slot_manager
    return None


async def _check_service_health(state: CoordinareState, service: Any, performer_stage: str, card_id: str, _release_slot_on_error: Callable[[], None]) -> CoordinareState | None:
    """Health check with retry (033); returns terminal state on failure."""
    config = state.get("config")
    max_attempts = 3
    backoff_base = 1.0
    if config is not None and hasattr(config, "health_check"):
        max_attempts = config.health_check.max_attempts
        backoff_base = config.health_check.backoff_seconds

    health: dict[str, Any] = {}
    health_status = "unknown"
    from time import monotonic as _monotonic
    _t0 = _monotonic()

    for attempt in range(1, max_attempts + 1):
        try:
            health = await service.check_health()
            health_status = str(health.get("status", "unknown"))
        except asyncio.CancelledError:
            raise
        except Exception:
            health_status = "unreachable"

        if health_status not in {"unknown", "unreachable"}:
            if attempt > 1:
                logger.info(
                    "dispatch_performer.health_check_retry_succeeded",
                    performer_stage=performer_stage,
                    attempt=attempt,
                    elapsed_seconds=round(_monotonic() - _t0, 1),
                )
            break

        if attempt < max_attempts:
            delay = backoff_base * (2 ** (attempt - 1))
            await asyncio.sleep(delay)

    state["agent_health_status"] = health_status

    if health_status in {"unknown", "unreachable"}:
        logger.warning(
            "dispatch_performer.health_check_retries_exhausted",
            health_status=health_status,
            performer_stage=performer_stage,
            attempts=max_attempts,
            elapsed_seconds=round(_monotonic() - _t0, 1),
        )
        _release_slot_on_error()
        state["phase"] = "idle"
        return state

    if health_status == "error":
        health_reason = health.get("reason", "") if isinstance(health, dict) else ""
        state["phase"] = "blocked"
        state["open_questions"] = redact_state_value([
            f"Performer health check failed for stage {performer_stage!r} "
            f"(status: {health_status}). "
            + (f"Reason: {health_reason}" if health_reason else
               "Check performer logs for details."),
        ])
        _release_slot_on_error()
        return state
    return None


# How many service wrappers _performer_clones_own_workspace looks through.
_SERVICE_WRAPPER_DEPTH = 5


def _performer_clones_own_workspace(service: Any) -> bool:
    """107: True when the dispatch target clones the repository itself.

    Looks through service wrappers (``ResilientAgentService`` keeps the real
    service on ``_inner``). Only an explicit ``True`` counts: an unknown
    service keeps the daemon clone it has always had.
    """
    seen = 0
    while service is not None and seen < _SERVICE_WRAPPER_DEPTH:
        marker = getattr(service, "clones_own_workspace", None)
        if marker is True:
            return True
        service = getattr(service, "__dict__", {}).get("_inner")
        seen += 1
    return False


def _daemon_clone_needed(state: CoordinareState, performer_stage: str, service: Any) -> bool:
    """107: only the development subprocess performer uses a daemon clone."""
    config = state.get("config")
    return getattr(config, "agent_transport", "subprocess") == "subprocess" and not _performer_clones_own_workspace(service)


async def _setup_workspace(state: CoordinareState, card: dict[str, Any] | None, card_id: str, performer_stage: str, workspace_manager: Any, board_provider: Any, _release_slot_on_error: Callable[[], None], service: Any = None) -> tuple[Any | None, CoordinareState | None]:
    """Prepares the workspace; returns (workspace_info, terminal_state)."""
    import inspect

    try:
        # 107: skip the daemon-side clone when the performer clones for itself
        # and nothing here needs the tree. The keyword is passed only to
        # managers that accept it (protocol boundary; test doubles may not).
        prepare_kwargs: dict[str, Any] = {}
        if (
            "local_clone" in inspect.signature(workspace_manager.prepare).parameters
            and not _daemon_clone_needed(state, performer_stage, service)
        ):
            prepare_kwargs["local_clone"] = False
            logger.info("workspace.daemon_clone_skipped", card_id=card_id, performer_stage=performer_stage)
        workspace_info = await workspace_manager.prepare(card, **prepare_kwargs)
        state["workspace_path"] = workspace_info.path
        state["workspace_branch"] = workspace_info.branch
    except WorkspaceSetupError as exc:
        logger.error(
            "workspace_setup_failed.card_blocked",
            card_id=card_id,
            performer_stage=performer_stage,
            error=str(exc),
        )
        try:
            await move_card_or_warn(board_provider, card_id, "BLOCKED")
        except Exception as move_exc:
            logger.warning(
                "dispatch_performer.move_card_to_blocked_failed",
                card_id=card_id,
                error=str(move_exc),
            )
        state["workspace_path"] = None
        state["workspace_branch"] = None
        _release_slot_on_error()
        state["phase"] = "blocked"
        state["open_questions"] = redact_state_value([str(exc)])
        return None, state
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = (
            f"Workspace setup failed unexpectedly ({type(exc).__name__}). "
            "Check coordinare logs for details."
        )
        logger.error(
            "workspace_setup_unexpected_error.card_blocked",
            card_id=card_id,
            performer_stage=performer_stage,
            error=f"{type(exc).__name__}: {exc}",
        )
        try:
            await move_card_or_warn(board_provider, card_id, "BLOCKED")
        except Exception as move_exc:
            logger.warning(
                "dispatch_performer.move_card_to_blocked_failed",
                card_id=card_id,
                error=str(move_exc),
            )
        state["workspace_path"] = None
        state["workspace_branch"] = None
        _release_slot_on_error()
        state["phase"] = "blocked"
        state["open_questions"] = redact_state_value([reason])
        return None, state
    terminal = await _validate_workspace_fields(
        state, card_id, performer_stage, workspace_info,
        workspace_manager, board_provider, _release_slot_on_error,
    )
    if terminal is not None:
        return None, terminal
    return workspace_info, None


async def _validate_workspace_fields(state: CoordinareState, card_id: str, performer_stage: str, workspace_info: Any, workspace_manager: Any, board_provider: Any, _release_slot_on_error: Callable[[], None]) -> CoordinareState | None:
    """Blocks dispatch when required workspace fields are missing."""
    if workspace_info is not None:
        required: list[tuple[str, str]] = [
            ("repo_url", workspace_info.repo_url),
            ("branch", workspace_info.branch),
        ]
        if workspace_info.path is not None:
            required.append(("github_token", workspace_info.github_token))
        missing = [field for field, value in required if not value]
        if missing:
            reason = (
                f"Workspace context incomplete -- missing required fields: "
                f"{', '.join(missing)}"
            )
            logger.error(
                "dispatch_performer.incomplete_workspace",
                card_id=card_id,
                performer_stage=performer_stage,
                missing=missing,
            )
            try:
                await move_card_or_warn(board_provider, card_id, "BLOCKED")
            except Exception as move_exc:
                logger.warning(
                    "dispatch_performer.move_card_to_blocked_failed",
                    card_id=card_id,
                    error=str(move_exc),
                )
            if workspace_info.path is not None:
                try:
                    await workspace_manager.teardown(workspace_info.path)
                except Exception:
                    logger.warning(
                        "workspace_teardown_failed.after_incomplete_workspace",
                        card_id=card_id,
                    )
            state["workspace_path"] = None
            state["workspace_branch"] = None
            _release_slot_on_error()
            state["phase"] = "blocked"
            state["open_questions"] = redact_state_value([reason])
            return state
    return None


def _feedback_for_dispatch(state: CoordinareState, performer_stage: str) -> list[dict[str, Any]]:
    """Replay the unfinished batch only to its owning stage, then add queued feedback."""
    from copy import deepcopy

    batch = state.get("dispatched_feedback") or {}
    items = list(batch.get("items") or []) if batch.get("stage") == performer_stage else []
    for item in state.get("relay_feedback") or []:
        if item not in items:
            items.append(item)
    return deepcopy(items)


def _base_card_context(state: CoordinareState, card: dict[str, Any] | None, card_id: str, performer_stage: str) -> tuple[dict[str, Any], str | None]:
    """Builds card context with persona instructions and prior-QA ride."""
    personas = load_personas_hot(state.get("config_path"), state.get("config"))
    symphony = (state.get("symphony_configs") or {}).get(str(state.get("current_symphony") or ""))
    if symphony is not None:
        personas = symphony.effective_personas(personas)
    card_context: dict[str, Any] = dict(card or {})

    role = _persona_role_for_stage(performer_stage)
    if role is not None:
        card_context["persona_instructions"] = get_effective_instructions(role, personas)
        card_context["persona_instructions"] += PERSONA_LANGUAGE_SUFFIX

    # Include relay feedback when present (reviewer / QA feedback loops).
    relay_feedback = _feedback_for_dispatch(state, performer_stage)
    if relay_feedback:
        card_context["relay_feedback"] = relay_feedback
    # 426: the observer's pending correction rides the payload's feedback list
    # (appended after any bounce feedback) without touching state["relay_feedback"].
    inject_observer_correction(card_context, state, performer_stage=performer_stage)

    # 020: Include architecture plan in dispatch payload for downstream roles (FR-007).
    # The plan_path is set on the card by monitor_performer when the architect
    # returns plan_committed.
    plan_path = (card or {}).get("plan_path")
    if plan_path and performer_stage != "architecting":
        # Include plan path reference; downstream performers read from branch.
        card_context["architecture_plan_path"] = plan_path

    # 410: card labels ride the payload so a no-brief implementer run can infer
    # the lane from them. The board snapshot carries item_labels keyed by item
    # id; absent there (or for a non-GitHub board), no labels ride and the
    # performer keeps its pre-410 inference.
    labels = _card_labels(state, card_id)
    if labels:
        card_context["labels"] = labels

    # Pass the performer role so the performer can gate behavior on it.
    card_context["role"] = performer_stage
    # 396: coordinare posts work item comments through its provider, so the QA
    # performer hands its evidence comment back instead of posting it.
    if performer_stage == "qa":
        card_context["work_item_comments_by_coordinare"] = True

    # 123 US4 (FR-011): on an assessor (re-)dispatch, carry forward answered Q&A
    # from prior assessor runs so the assessor doesn't re-ask questions already
    # answered on an earlier bounce. Injected as ``prior_clarifications`` only
    # when non-empty; absent on the first dispatch (empty list). Persisted by
    # monitor_performer after each successful assessor run (FR-010).
    # 166 (FR-007, FR-008): also inject the full clarification history so the
    # assessor can check for already-answered questions and the gate can dedupe
    # questions against the card's clarifications. Filter to dict entries only
    # (skip any legacy/malformed entries).
    if performer_stage == "assessing":
        prior_qa = state.get("assessor_open_questions") or []
        if prior_qa:
            card_context["prior_clarifications"] = [dict(q) for q in prior_qa]
    # Human comments may arrive after the original card snapshot. Every stage
    # needs the current history, while prior assessor Q&A stays assessor-only.
    card_clarifications = state.get("card_clarifications") or []
    if card_clarifications:
        card_context["clarifications"] = [dict(c) for c in card_clarifications if isinstance(c, dict)]
    return card_context, role


def _record_dispatch_lifecycle(
    state: CoordinareState, card_id: str, performer_stage: str, items: list[Any],
) -> None:
    """147: a dispatch, and the review feedback it carries to the agent, are lifecycle events."""
    record_lifecycle(state, "dispatched", card_id, stage=performer_stage)
    if items:
        record_lifecycle(state, "feedback_relayed", card_id, stage=performer_stage, detail={"items": len(items)})


async def _dispatch_run_inputs(state: CoordinareState, ctx: dict[str, Any]) -> dict[str, Any]:
    """130: the daemon-side inputs of the run header (persona version, routing rule).

    The persona text sent is the card context's ``persona_instructions``. The language
    directive appended to it is removed again, so the persona history versions the text
    the persona itself holds. The transcript folder matches the monitor's
    ``transcript_target``, so the header and the later records land in one file. The
    persona history runs off the event loop under a bound. Never raises.
    """
    card_context = ctx["card_context"]
    role = ctx.get("role")
    sent = card_context.get("persona_instructions") if role else None
    return await build_run_inputs_bounded(
        config=state.get("config"),
        role=role,
        persona_sent=sent if isinstance(sent, str) else None,
        transcript_target={
            "symphony": str(state.get("current_symphony") or ""),
            "card_id": str(ctx.get("card_id") or ""),
            "stage": str(state.get("performer_stage") or ""),
        },
    )


async def _inject_documentation_findings(state: CoordinareState, ctx: dict[str, Any]) -> None:
    """170 security floor + 164/166/169/165 findings injection (async)."""
    performer_stage = ctx["performer_stage"]
    card_context = ctx["card_context"]
    role = ctx["role"]
    # 107: scan evidence comes from this job's response, never prior state.
    if role == "security":
        state["scanner_findings"] = []
        card_context["scanner_findings"] = []

    # 164: hand the previous QA round's repair brief to the implementer.
    from coordinare.services.documentation_findings import inject as inject_documentation
    from coordinare.services.documentation_findings import reset as reset_documentation
    reset_documentation(state, str(performer_stage or ""))
    inject_documentation(card_context, state, str(performer_stage or ""))
    inject_qa_findings(card_context, state, role=role)
    # 166: a re-dispatched assessor replaces the assessment; until it reports,
    # there is none. Then inject into architecting only.
    reset_assessment_for_assessor(state, performer_stage)
    inject_assessment(card_context, state, performer_stage=performer_stage)
    # 169: a re-dispatched reviewer replaces the findings; until it reports,
    # there is none. Then inject into implementing only.
    reset_review_findings_for_reviewer(state, performer_stage)
    inject_review_findings(card_context, state, performer_stage=performer_stage)
    # 165: a re-dispatched architect replaces the blueprint; until it reports,
    # there is none. Then hand each reader its slice.


def _security_floor_request(
    pr_data: tuple[str | None, list[str] | None, str], head: str | None,
) -> dict[str, Any]:
    files = pr_data[1] or []
    status = "ok" if pr_data[2] == "injected" else pr_data[2]
    if len(files) > _MAX_DISPATCH_CHANGED_PATHS:
        status = "overflow"
    return {"version": SCAN_VERSION, "files": files[:_MAX_DISPATCH_CHANGED_PATHS],
            "diff_status": status, "head_sha": head}


async def _inject_pr_context(state: CoordinareState, ctx: dict[str, Any]) -> None:
    """PR diff for review roles, disputes, QA main sha, GitHub URLs."""
    performer_stage = ctx["performer_stage"]
    card = ctx["card"]
    card_context = ctx["card_context"]
    role = ctx["role"]
    card_id = ctx["card_id"]
    pr_data = ctx.get("pr_data")
    # Inject the raw PR diff for review roles so a model that does not fetch the
    # diff itself still has the changes to assess (drive-by fix: reviewer was
    # rejecting PRs with "no code changes were supplied for review"). Best-effort:
    # on any fetch failure the diff is omitted and the persona fallback applies.
    # 125 US3 (F1): reuse the doc gate's fetch when it already ran — at most
    # one get_pr_diff per dispatch evaluation.
    # 170: also inject pr_diff for the security role when it runs the workflow,
    # since the workflow intake needs to parse the diff (R-b).
    inject_pr_diff = role in _DIFF_REVIEW_ROLES or role == "security"
    if inject_pr_diff:
        security_head = None
        prose_security = role == "security" and not _role_runs_workflow(state, role, "security")
        if prose_security:
            pr_data, security_head = await _fetch_security_pr_data(state, card)
        elif pr_data is None:
            pr_data = await _fetch_pr_data(state, card)
        pr_diff_text = pr_data[0]
        if prose_security:
            card_context["security_floor"] = _security_floor_request(pr_data, security_head)
        # 412: the workflow decides "empty" from a delivered-and-empty diff.
        # An outage ("failed"/"unavailable") is not an empty diff — the status
        # rides along so the workflow holds instead of advancing on nothing.
        card_context["pr_diff_status"] = pr_data[2]
        # 412 round 25: the GitHub-side changed-path list survives
        # sanitization, so the security workflow can tell a binary-only
        # change set (all paths non-scannable → not_applicable) from content
        # it never saw (a scannable path → hold).
        if pr_data[1]:
            card_context["pr_changed_paths"] = pr_data[1][:_MAX_DISPATCH_CHANGED_PATHS]
            if len(pr_data[1]) > _MAX_DISPATCH_CHANGED_PATHS:
                card_context["pr_changed_paths_overflow"] = True
        if pr_diff_text:
            card_context["pr_diff"] = pr_diff_text
            logger.info(
                "dispatch_performer.review_diff_injected",
                card_id=card_id,
                diff_length=len(pr_diff_text),
            )

    # 126 (D1): a raising stage with pending disputes receives them as
    # context — its verdict adjudicates (pass = withdrawn, bounce = rejected).
    _disputes = _pending_disputes(state, performer_stage)
    if _disputes:
        card_context["disputed_feedback"] = [
            {
                "id": str(d.get("id", "")),
                "body": str(d.get("body_digest", "")),
                "reason": str(d.get("dispute_reason", "")),
            }
            for d in _disputes
        ]

    if performer_stage == "qa":
        latest_main_sha = state.get("last_known_main_sha")
        if latest_main_sha:
            card_context["latest_main_sha"] = latest_main_sha

    # 036: Include GitHub API URL so the performer connects to the same instance.
    config = state.get("config")
    if config is not None and hasattr(config, "github_api_url"):
        card_context["github_api_url"] = config.github_api_url
    # 151: GraphQL URL rides the same card_context → metadata → Score path (no
    # payload-model/env change); the performer applies it via a main.py override.
    if config is not None and hasattr(config, "github_graphql_url"):
        card_context["github_graphql_url"] = config.github_graphql_url
    ctx["pr_data"] = pr_data


def _apply_role_tuning(state: CoordinareState, card_context: dict[str, Any], role: str | None) -> None:
    """Applies role-specific model/instruction tuning from config."""
    config = state.get("config")
    if config is not None and hasattr(config, "performers") and role is not None:
        role_config = config.performers.resolved_role(role)
        if role_config is not None:
            from coordinare.services.performer_tuning import translate_tuning
            card_context["backend"] = role_config.backend
            # 164: role workflow, when configured. Absent/empty means the
            # pre-164 path. Registered in specs/contracts/dispatch-payload.md.
            if getattr(role_config, "workflow", None):
                card_context["workflow"] = role_config.workflow
            if getattr(role_config, "workflow_env", None):
                card_context["workflow_env"] = operator_workflow_env(role_config)
            # 080: model + endpoint come from the role's mode (modes → model_endpoints
            # → endpoints), resolved against the root catalogs. Yields the same
            # card_context keys the downstream payload builder already consumes.
            card_context.update(config.resolve_performer_dispatch_model(role))
            # 080: for non-`single` strategies, carry the full orchestration block
            # (strategy + resolved upstream refs + params) so the performer can
            # launch the DualModelProxy. Rides card_context → metadata, like the
            # other per-role dispatch fields. Absent for single (no proxy).
            _orch = config.resolve_performer_orchestration(role)
            if _orch is not None:
                card_context["orchestration"] = _orch
            card_context.update(translate_tuning(role_config))


def _apply_observer_retune_overrides(state: CoordinareState, card_context: dict[str, Any]) -> None:
    """428: retuned orchestration knobs override the dispatch tuning.

    The retune store is symphony-scoped transient state written by the
    monitor's observer phase; a session retirement (or a restart) clears it,
    so the retuned values survive the session and reset with it. Called LAST
    in the tuning sequence — after the role tuning and the persona scope
    tier, which also write these keys — so a retuned knob is the final word
    on its payload key. Absent store (observer off, nothing retuned) means
    zero writes and a byte-identical dispatch.
    """
    sym_name = state.get("current_symphony")
    overrides = (state.get("observer_retunes") or {}).get(sym_name or "") if sym_name else None
    if overrides:
        for knob, value in overrides.items():
            card_context[knob] = value


def _apply_persona_scope_tier(state: CoordinareState, card_id: str, role: str | None, card_context: dict[str, Any]) -> None:
    """Records persona-scope tier metadata on the card context."""
    # Apply per-persona scope_behavior tier (FR-007, FR-009, FR-010).
    # max_tool_calls + prompt_addon land as structured card_context fields;
    # the base persona prompt is never mutated.  Closer is scope-invariant
    # and only consumes `focus` as advisory context.
    if role is not None and card_id:
        slice_dict, scope_behavior = _resolve_persona_slice_and_behavior(
            state, card_id, role,
        )
        if slice_dict is not None:
            focus = slice_dict.get("focus")
            if focus:
                card_context["scope_focus"] = focus
            if role != "closer":
                depth = slice_dict.get("depth")
                if scope_behavior is not None and depth:
                    tier = getattr(scope_behavior, depth, None)
                    if tier is not None:
                        max_tc = getattr(tier, "max_tool_calls", None)
                        if max_tc is not None:
                            card_context["max_tool_calls"] = max_tc
                        addon = getattr(tier, "prompt_addon", None)
                        if addon:
                            card_context["scope_addon"] = addon
                    else:
                        logger.debug(
                            "persona_scope.dispatch.tier_missing",
                            card_id=card_id,
                            persona=role,
                            depth=depth,
                        )


def _apply_local_test_gate(state: CoordinareState, card_context: dict[str, Any], role: str | None) -> None:
    """Applies local-test gating metadata for the dispatching role."""
    # 089: implementer local-test gate — coordinare-configured but executes in
    # the performer, so the enable flag + timeout must ride the dispatch payload
    # (Score.local_test_gate). Implementer-only; max_fix_attempts stays
    # coordinare-side (consumed by the monitor self-fix loop).
    if role == "implementer":
        gate_cfg = _get_local_test_gate_config(state)
        if gate_cfg is not None:
            # 409: the operator overrides (command/lint_command/
            # test_path_patterns/roots) ride the same payload. Omitted keys
            # keep the performer's detection-only behaviour, so the payload
            # shape stays additive for pre-409 configurations.
            card_context["local_test_gate"] = {
                "enabled": bool(getattr(gate_cfg, "enabled", False)),
                "timeout_seconds": int(getattr(gate_cfg, "timeout_seconds", 600)),
                "command": getattr(gate_cfg, "command", None),
                "lint_command": getattr(gate_cfg, "lint_command", None),
                "test_path_patterns": list(getattr(gate_cfg, "test_path_patterns", []) or []),
                "roots": list(getattr(gate_cfg, "roots", []) or []),
            }
        # 090-L3: when the CI gate built an autonomous baseline-repair mandate
        # (INHERITED failures, gate enabled, budget not exhausted), ride it into
        # the implementer payload so the performer scopes its work to repairing
        # the inherited red checks. Present only on a repair-dispatch cycle.
        repair_mandate = state.get("repair_mandate")
        if repair_mandate:
            card_context["repair_mandate"] = repair_mandate


async def _prepare_env_dispatch(state: CoordinareState, service: Any, card_id: str, performer_stage: str, card_context: dict[str, Any], _release_slot_on_error: Callable[[], None]) -> tuple[list[Any] | None, CoordinareState | None]:
    """Env-cache gates + volume/test-env injection (060/077/093)."""
    _extra_volumes = None
    _symphony_name_for_ec = state.get("current_symphony")
    _env_cache_for_ec = state.get("env_cache")
    if _symphony_name_for_ec is not None and _env_cache_for_ec:
        _ec_state_for_sym = _env_cache_for_ec.get(_symphony_name_for_ec)

        _is_bootstrap_dispatch = performer_stage == "env_bootstrap"
        terminal = await _env_cache_hold(
            state, card_id, performer_stage, _symphony_name_for_ec,
            _ec_state_for_sym, _is_bootstrap_dispatch, _release_slot_on_error,
        )
        if terminal is not None:
            return _extra_volumes, terminal
        terminal = await _env_readiness_gate(
            state, service, card_id, performer_stage, _symphony_name_for_ec,
            _ec_state_for_sym, _is_bootstrap_dispatch, _release_slot_on_error,
        )
        if terminal is not None:
            return _extra_volumes, terminal
        # 234 review: the frozen payload is taken in the same step as the verification, immediately before the
        # mount is resolved, so the mount and the steps come from one verified state.
        terminal, provenance = await _env_provenance_gate(
            state, card_id, performer_stage, _symphony_name_for_ec,
            _ec_state_for_sym, _is_bootstrap_dispatch, _release_slot_on_error,
            container_path=_provenance_container_path(service, _ec_state_for_sym),
        )
        if terminal is not None:
            return _extra_volumes, terminal
        _extra_volumes = await _resolve_env_volumes(
            state, service, card_id, performer_stage, card_context,
            _symphony_name_for_ec, _env_cache_for_ec, _is_bootstrap_dispatch,
        )
        # 234: the frozen steps travel with the mount they describe. A persistent performer mounts nothing and
        # carries no payload.
        if card_context.get("env_cache_path") and _ec_state_for_sym is not None:
            card_context["environment_execution_source"] = _ec_state_for_sym.environment_execution_source
            card_context["environment_runtime_artifacts"] = None if _is_bootstrap_dispatch else _ec_state_for_sym.environment_runtime_artifacts
            card_context["environment_attempt_expires_at"] = ((_ec_state_for_sym.environment_attempt or {}).get("expires_at")
                                                             if _is_bootstrap_dispatch else None)
            card_context["environment_manifest"] = _ec_state_for_sym.environment_manifest
            card_context["environment_assessment"] = _ec_state_for_sym.environment_assessment
            card_context["environment_manifest_digest"] = (_ec_state_for_sym.environment_assessment or {}).get("manifest_digest")
            if _is_bootstrap_dispatch:

                try:
                    from coordinare.services.environment_capabilities import installer_capabilities

                    target = installer_capabilities(_ec_state_for_sym)
                except ValueError:
                    _ec_state_for_sym.last_bootstrap_error = "installer target identity is missing or differs; rediscovery required"
                    _release_slot_on_error()
                    return _extra_volumes, state
                card_context["environment_verification_image"] = target.image_ref
                card_context["environment_verification_platform"] = target.platform
            if provenance is not None:
                card_context["env_provenance"] = provenance
                card_context["environment_verification_image"] = (_ec_state_for_sym.environment_verification or {}).get("image_ref")
                card_context["environment_verification_platform"] = (_ec_state_for_sym.environment_verification or {}).get("platform")
        await _inject_test_env_vars(
            state, card_context, card_id, _symphony_name_for_ec,
            _ec_state_for_sym, _is_bootstrap_dispatch,
        )
    return _extra_volumes, None


def _cache_volume_for_dispatch(
    state: CoordinareState,
    symphony_name: str,
    env_cache: dict[str, Any],
    *,
    is_bootstrap: bool,
    devenv_root: str,
) -> tuple[Any, str] | None:
    """265: the cache mount for a dispatch. On Kubernetes a consumer is gated on the bootstrap's verified success.

    The daemon's own activate.sh cannot speak for the claim the consumer mounts there. Docker keeps the daemon-side check.
    """
    if not is_bootstrap and not daemon_sees_performer_cache(state):
        return get_kubernetes_consumer_volume(
            symphony_name, env_cache,
            performer_mounts=_performer_mounts(state), container_devenv_root=devenv_root,
        )
    return get_env_volume_for_symphony(
        symphony_name, env_cache,
        is_bootstrap=is_bootstrap, performer_mounts=_performer_mounts(state),
        container_devenv_root=devenv_root,
    )


def _performer_mounts(state: CoordinareState) -> tuple[Path, ...]:
    """Every host directory a performer can see, from the global config (219 review, 220).

    ``state["config"]`` is the symphony's *effective* config, which a symphony override can
    shorten. The mount list is built from the global config instead, so a volume dropped by an
    override still counts. Passing the full list makes the outermost performer mount the trusted
    start of each anchored walk. Without a loaded daemon config, the state's own config is used.
    """
    coordinare_cfg = state.get("coordinare_config")
    if coordinare_cfg is not None:
        return loaded_performer_mounts(coordinare_cfg.global_config)
    return loaded_performer_mounts(state.get("config"))


def env_cache_current(state: CoordinareState, cache_state: EnvCacheState) -> bool:
    """266: the env-cache gate's predicate. A consumer dispatch runs only while this holds.

    The gate (``_env_cache_hold``) and the dashboard's hold reason both call it, so a card is named
    as held exactly when the gate would hold it.
    """
    return bool(
        cache_state.cache_dir_ready
        and bool(cache_state.last_bootstrap_succeeded)
        and not cache_state.bootstrap_in_flight
        and (
            # 265: on Kubernetes the daemon cannot see the claim; readiness is the verifier-backed state.
            _cache_dir_has_activate(
                cache_state.cache_dir,
                performer_mounts=_performer_mounts(state),
                expected_activate=cache_state.rendered_activate_sh,
            ) if daemon_sees_performer_cache(state) else kubernetes_cache_verified(cache_state)
        )
        and cache_state.last_seen_spec_sha is not None
        and cache_state.readme_sha == cache_state.last_seen_spec_sha,
    )


async def _env_cache_hold(state: CoordinareState, card_id: str, performer_stage: str, _symphony_name_for_ec: Any, _ec_state_for_sym: Any, _is_bootstrap_dispatch: bool, _release_slot_on_error: Callable[[], None]) -> CoordinareState | None:
    """077: holds consumer dispatch until the env cache is CURRENT+VERIFIED."""
    if not _is_bootstrap_dispatch and isinstance(_ec_state_for_sym, EnvCacheState):
        _current_and_verified = env_cache_current(state, _ec_state_for_sym)
        if not _current_and_verified:
            logger.info(
                "dispatch_performer.env_cache_not_current",
                card_id=card_id,
                performer_stage=performer_stage,
                symphony=_symphony_name_for_ec,
                cache_dir_ready=_ec_state_for_sym.cache_dir_ready,
                last_bootstrap_succeeded=_ec_state_for_sym.last_bootstrap_succeeded,
                bootstrap_in_flight=_ec_state_for_sym.bootstrap_in_flight,
                readme_sha=_ec_state_for_sym.readme_sha,
                last_seen_spec_sha=_ec_state_for_sym.last_seen_spec_sha,
                bootstrap_exhausted=_ec_state_for_sym.bootstrap_exhausted,
                # 088 (FR-010): names the exhausted breaker when tripped.
                detail=bootstrap_hold_detail(_ec_state_for_sym),
            )
            _release_slot_on_error()
            return state
    return None


async def _env_provenance_gate(
    state: CoordinareState,
    card_id: str,
    performer_stage: str,
    _symphony_name_for_ec: Any,
    _ec_state_for_sym: Any,
    _is_bootstrap_dispatch: bool,
    _release_slot_on_error: Callable[[], None],
    container_path: str,
) -> tuple[CoordinareState | None, dict[str, Any] | None]:
    """234: a consumer dispatch that would mount the cache runs only against the frozen, verified copy.

    The cache is checked against the daemon-owned manifest, and the consumer payload is taken from that same
    manifest (``resolve_provenance``). Returns ``(terminal, payload)``. A drifted, altered, missing or unfrozen
    cache refuses dispatch (``terminal`` is the state), releases the slot, logs and records an activity entry,
    and schedules a re-bootstrap through the existing forced-regeneration seam. The bootstrap is never gated.
    """
    if _is_bootstrap_dispatch or not isinstance(_ec_state_for_sym, EnvCacheState):
        return None, None
    service = state.get("env_cache_service")
    transient = False
    if service is None:
        reason = "no env-cache service to verify the frozen provenance; dispatch refused"
    else:
        if not daemon_sees_performer_cache(state):
            service.bind_kubernetes_state(state)
        check, payload = await service.resolve_provenance(
            _symphony_name_for_ec, _ec_state_for_sym, container_path=container_path,
        )
        if check.ok and payload is not None:
            return None, payload
        reason = check.reason or "frozen provenance check failed"
        # 234 review 5: an I/O failure, a race or a timeout refuses this dispatch only. It is not drift, so it does not
        # schedule a re-bootstrap.
        transient = check.transient
    logger.error(
        "dispatch_performer.env_provenance_refused",
        card_id=card_id,
        performer_stage=performer_stage,
        symphony=_symphony_name_for_ec,
        reason=reason,
    )
    activity_log = state.get("activity_log")
    if activity_log is not None:
        activity_log.record(
            activity_type="env_provenance_refused",
            card_id=card_id,
            stage=performer_stage,
            text=f"env cache refused: {reason}; a re-bootstrap is scheduled",
        )
    _release_slot_on_error()
    if service is not None and not transient:
        service.mark_runtime_health_failed(_symphony_name_for_ec, state)
    return state, None


def _provenance_container_path(service: Any, ec_state: Any) -> str:
    """The in-container path the consumer mounts this cache at (234). Mirrors ``_resolve_env_volumes``."""
    devenv_root = DEFAULT_DEVENV_ROOT
    if isinstance(service, HTTPPerformerService):
        devenv_root = service.devenv_root
    return f"{devenv_root}/{ec_state.sanitised_name}"


async def _env_readiness_gate(state: CoordinareState, service: Any, card_id: str, performer_stage: str, _symphony_name_for_ec: Any, _ec_state_for_sym: Any, _is_bootstrap_dispatch: bool, _release_slot_on_error: Callable[[], None]) -> CoordinareState | None:
    """093: toolchain-readiness gate keyed on the live bootstrap state."""
    if not _is_bootstrap_dispatch and isinstance(_ec_state_for_sym, EnvCacheState):
        if isinstance(service, HTTPPerformerService) and service.mode == "persistent":
            _ec_state_for_sym.last_bootstrap_error = (
                "reviewed environments require an ephemeral per-job performer container; "
                "persistent containers cannot guarantee detached-process cleanup"
            )
            _release_slot_on_error()
            return state
        # 093: Toolchain-readiness dispatch gate. The "current + verified"
        # guard above keys on last_bootstrap_succeeded — a persisted flag from
        # the LAST bootstrap, which can be true while the toolchain for THIS
        # spec sha is still being built (the live website-symphony race: QA
        # dispatched against a cache whose ruby wasn't installed yet). Re-run
        # the manifest-driven verify.sh checklist in a clean-context container
        # on EVERY code-running dispatch (no cached verdict, FR-006) so the
        # decision keys on what is actually present/running/usable now.
        #   True  (exit 0)  ⇒ proceed with dispatch.
        #   False (nonzero) ⇒ withhold + release slot; the FAIL falls into the
        #     same env_cache_not_current hold (re-bootstrap is triggered by the
        #     bootstrap-completion path / budget machinery — single hold point).
        #   None  (verification could not run) ⇒ hold until execution is confirmed.
        # The shared verifier checks cache integrity before resolving current
        # capabilities; keep one admission path for both runtime transports.
        _readiness_passed, _readiness_detail = await verify_env_cache_clean(
            state, _symphony_name_for_ec, service, performer_mounts=_performer_mounts(state),
        )
        if _readiness_passed is True and isinstance(service, HTTPPerformerService):
            from coordinare.services.environment_acceptance import consumer_image_matches

            if not consumer_image_matches(_ec_state_for_sym.environment_verification, service._config.image or ""):
                _readiness_passed = False
                _readiness_detail = "consumer image differs from the clean verification image"
        if _readiness_passed is not True:
            _ec_state_for_sym.last_bootstrap_error = redact_state_value(f"consumer verification held: {_readiness_detail}")
            logger.info(
                "dispatch_performer.env_cache_not_current",
                card_id=card_id,
                performer_stage=performer_stage,
                symphony=_symphony_name_for_ec,
                # 093: the readiness gate (not the current+verified guard) is
                # the deciding factor here — the toolchain for this spec sha is
                # not yet usable. Keys/paths only (secret invariant).
                readiness="fail" if _readiness_passed is False else "indeterminate",
                readme_sha=_ec_state_for_sym.readme_sha,
                last_seen_spec_sha=_ec_state_for_sym.last_seen_spec_sha,
                bootstrap_exhausted=_ec_state_for_sym.bootstrap_exhausted,
                detail=_readiness_detail,
            )
            # 093 (FR-007): kick the cache back to env-bootstrap. Reuse the
            # existing forced-regen seam (the same one monitor_performer uses
            # for a services-health failure) — mark_runtime_health_failed
            # flags the cache so the next check_and_trigger cycle dispatches a
            # re-bootstrap for the current spec sha and the dispatch falls
            # into the existing bootstrap_in_flight hold. The loop is bounded
            # by the EXISTING env_bootstrap_max_attempts budget (check_and_trigger
            # gates the forced regen on `not bootstrap_exhausted`), so a
            # genuinely-broken cache surfaces the existing bootstrap_exhausted
            # env-blocked verdict instead of thrashing — no new counter.
            _env_cache_svc = state.get("env_cache_service")
            if _env_cache_svc is not None and _readiness_passed is False:
                try:
                    _env_cache_svc.mark_runtime_health_failed(
                        _symphony_name_for_ec, state,
                    )
                except Exception as _exc:  # pragma: no cover - defensive
                    logger.warning(
                        "dispatch_performer.readiness_rebootstrap_error",
                        symphony=_symphony_name_for_ec,
                        error=str(_exc),
                    )
            _release_slot_on_error()
            return state
    return None


async def _resolve_env_volumes(state: CoordinareState, service: Any, card_id: str, performer_stage: str, card_context: dict[str, Any], _symphony_name_for_ec: Any, _env_cache_for_ec: Any, _is_bootstrap_dispatch: bool) -> list[Any] | None:
    """Resolves the per-symphony env-cache volume mount (060)."""
    _extra_volumes = None
    _devenv_root = DEFAULT_DEVENV_ROOT
    if isinstance(service, HTTPPerformerService):
        _devenv_root = service.devenv_root
    if isinstance(service, HTTPPerformerService) and service.mode == "persistent":
        _has_ready_caches = any(
            isinstance(s, EnvCacheState)
            and _cache_dir_has_activate(
                s.cache_dir,
                performer_mounts=_performer_mounts(state),
                expected_activate=s.rendered_activate_sh,
            )
            for s in _env_cache_for_ec.values()
        )
        if _has_ready_caches:
            logger.warning(
                "env_cache.persistent_performer_volumes_not_live_mountable",
                performer_stage=performer_stage,
                detail=(
                    "Env-cache volumes cannot be added to a running persistent container. "
                    "Restart the performer container to pick up the mount."
                ),
            )
        # Do not pass volumes to persistent performers — the container is
        # already running and Docker cannot hot-add mounts.
    else:
        _ec_result = _cache_volume_for_dispatch(
            state, _symphony_name_for_ec, _env_cache_for_ec,
            is_bootstrap=_is_bootstrap_dispatch, devenv_root=_devenv_root,
        )
        if _ec_result is not None:
            _ec_vol, _ec_container_path = _ec_result
            _extra_volumes = [_ec_vol]
            card_context["env_cache_path"] = _ec_container_path
    return _extra_volumes


async def _inject_test_env_vars(state: CoordinareState, card_context: dict[str, Any], card_id: str, _symphony_name_for_ec: Any, _ec_state_for_sym: Any, _is_bootstrap_dispatch: bool) -> None:
    """Injects curated test-env vars for the consumer/QA dispatch (092)."""
    # 092 US2: inject the symphony's configured (or agent-discovered) test-env
    # vars into the consumer/QA-runtime dispatch via the redacted `secrets`
    # channel (http_performer_service routes card_context["test_env_vars"] →
    # secrets, BEFORE operational secrets so a test file can never clobber
    # them). The configured `test_env` block always wins (resolve_test_env_vars
    # ignores fallback_source when test_env is set); absent one, the persisted
    # agent-discovered path is reloaded. Bootstrap dispatch is exempt — it
    # receives test-env vars through the BootstrapJobPayload secrets seam.
    if not _is_bootstrap_dispatch:
        _sym_cfg_for_te = (state.get("symphony_configs") or {}).get(
            _symphony_name_for_ec,
        )
        _config_for_te = state.get("config")
        _github_for_te = state.get("github_service")
        if (
            _sym_cfg_for_te is not None
            and _config_for_te is not None
            and _github_for_te is not None
        ):
            # state["config"] is already the ProjectConfiguration (the
            # global config), not a CoordinareConfiguration wrapper — pass it
            # directly to effective_config(), which expects a
            # ProjectConfiguration as its base.
            _eff_for_te = _sym_cfg_for_te.effective_config(_config_for_te)
            _fallback_src = (
                _ec_state_for_sym.test_env_source
                if isinstance(_ec_state_for_sym, EnvCacheState)
                else None
            )
            try:
                _test_env_vars = await resolve_test_env_vars(
                    symphony_name=_symphony_name_for_ec,
                    test_env=getattr(_sym_cfg_for_te, "test_env", None),
                    github_org=_eff_for_te.github_org,
                    repo=_eff_for_te.project_name or _symphony_name_for_ec,
                    github_service=_github_for_te,
                    fallback_source=_fallback_src,
                    performer_mounts=_performer_mounts(state),
                )
            except TestEnvFileError as exc:
                # A configured-but-missing file is a clear coordinare-side
                # error (logged), never a silent empty dict. The consumer
                # proceeds without the var and the genuinely-unset var still
                # trips the services-start.sh exit-75 gate downstream.
                logger.warning(
                    "dispatch_performer.test_env_load_failed",
                    card_id=card_id,
                    symphony=_symphony_name_for_ec,
                    error=str(exc),
                )
                _test_env_vars = {}
            if _test_env_vars:
                card_context["test_env_vars"] = _test_env_vars


async def _execute_dispatch(state: CoordinareState, ctx: dict[str, Any], _extra_volumes: list[Any] | None, _release_slot_on_error: Callable[[], None]) -> CoordinareState:
    """Dispatches the card and routes failures to their handlers."""
    card_context = ctx["card_context"]
    card_id = ctx["card_id"]
    board_provider = ctx["board_provider"]
    service = ctx["service"]
    workspace_info = ctx.get("workspace_info")
    try:
        await move_card_or_warn(board_provider, card_id, "IN_PROGRESS")
        _dispatch_kwargs: dict[str, Any] = {"workspace_info": workspace_info}
        if _extra_volumes is not None and isinstance(service, HTTPPerformerService):
            _dispatch_kwargs["extra_volumes"] = _extra_volumes
        if isinstance(service, HTTPPerformerService):
            # 130: the daemon-side inputs of the run header. Not on the wire: the service
            # uses them for the transcript header only, so the payload is unchanged.
            _dispatch_kwargs["run_inputs"] = await _dispatch_run_inputs(state, ctx)
        # Recheck after preparation awaits, immediately before a service
        # can start a container. A refusal must not consume feedback or a slot.
        if _dispatch_stopping(state):
            _release_slot_on_error()
            return state
        result = await service.dispatch_card(card_context, **_dispatch_kwargs)
    except DispatchStoppingError:
        _release_slot_on_error()
        return state
    except PerformerAuthError as exc:
        return await _dispatch_auth_error(state, exc, ctx, _release_slot_on_error)
    except TransportError as exc:
        return await _dispatch_transport_error(state, exc, ctx, _release_slot_on_error)
    except PermanentGitHubError as exc:
        return await _dispatch_permanent_error(state, exc, ctx, _release_slot_on_error)
    if result.get("status") == "error":
        state = await _dispatch_result_error(state, result, ctx, _release_slot_on_error)
    else:
        state = await _finalise_success(state, result, ctx)
    return state


async def _dispatch_auth_error(state: CoordinareState, exc: Exception, ctx: dict[str, Any], _release_slot_on_error: Callable[[], None]) -> CoordinareState:
    """044/048: permanent config error; blocks the card."""
    card_id = ctx["card_id"]
    performer_stage = ctx["performer_stage"]
    board_provider = ctx["board_provider"]
    workspace_manager = state.get("workspace_manager")
    workspace_info = ctx.get("workspace_info")
    logger.error(
        "dispatch_performer.permanent_config_error",
        card_id=card_id,
        performer_stage=performer_stage,
        error=str(exc),
    )
    try:
        await move_card_or_warn(board_provider, card_id, "BLOCKED")
    except Exception as move_exc:
        logger.warning(
            "dispatch_performer.move_card_to_blocked_failed",
            card_id=card_id,
            error=str(move_exc),
        )
    if workspace_manager is not None and workspace_info is not None and workspace_info.path is not None:
        try:
            await workspace_manager.teardown(workspace_info.path)
        except Exception:
            logger.warning("workspace_teardown_failed.after_permanent_error", card_id=card_id)
    state["workspace_path"] = None
    state["workspace_branch"] = None
    _release_slot_on_error()
    state["phase"] = "blocked"
    state["open_questions"] = redact_state_value([f"Performer config error: {exc}"])
    return state


async def _dispatch_transport_error(state: CoordinareState, exc: Exception, ctx: dict[str, Any], _release_slot_on_error: Callable[[], None]) -> CoordinareState:
    """048: transport failure; releases the slot for a later re-dispatch."""
    card_id = ctx["card_id"]
    performer_stage = ctx["performer_stage"]
    card = ctx["card"]
    workspace_manager = state.get("workspace_manager")
    workspace_info = ctx.get("workspace_info")
    reason = f"Transport failure during dispatch: {type(exc).__name__}"
    logger.warning(
        "dispatch_performer.transport_error",
        card_id=card_id,
        performer_stage=performer_stage,
        exc_type=type(exc).__name__,
    )
    # Reset stale error state from a previous card so this card gets
    # its full retry budget.
    if state.get("system_error_notified"):
        state["system_error_count"] = 0
        state["system_error_notified"] = False
    state["system_error_count"] = state.get("system_error_count", 0) + 1
    state["system_error_last_at"] = datetime.now(UTC)
    state["system_error_reason"] = redact_state_value(reason)
    _release_slot_on_error()
    state["phase"] = "system_error"
    card["previous_status"] = card.get("status", "TODO")
    card["status"] = "IN_PROGRESS"
    _set_current_card(state, card)
    # Tear down workspace to avoid leaking temp directories.
    if workspace_manager is not None and workspace_info is not None and workspace_info.path is not None:
        try:
            await workspace_manager.teardown(workspace_info.path)
        except Exception:
            logger.warning(
                "workspace_teardown_failed.after_transport_error",
                card_id=card_id,
            )
    state["workspace_path"] = None
    state["workspace_branch"] = None
    return state


async def _dispatch_permanent_error(state: CoordinareState, exc: Exception, ctx: dict[str, Any], _release_slot_on_error: Callable[[], None]) -> CoordinareState:
    """Permanent GitHub error; blocks the card and releases the slot."""
    card_id = ctx["card_id"]
    performer_stage = ctx["performer_stage"]
    board_provider = ctx["board_provider"]
    workspace_manager = state.get("workspace_manager")
    workspace_info = ctx.get("workspace_info")
    logger.error(
        "permanent_service_failure.card_blocked",
        card_id=card_id,
        performer_stage=performer_stage,
        error=str(exc),
    )
    try:
        await move_card_or_warn(board_provider, card_id, "BLOCKED")
    except Exception as move_exc:
        logger.warning(
            "dispatch_performer.move_card_to_blocked_failed",
            card_id=card_id,
            error=str(move_exc),
        )
    # Tear down workspace to avoid leaking temp directories.
    if workspace_manager is not None and workspace_info is not None and workspace_info.path is not None:
        try:
            await workspace_manager.teardown(workspace_info.path)
        except Exception:
            logger.warning("workspace_teardown_failed.after_permanent_error", card_id=card_id)
    state["workspace_path"] = None
    state["workspace_branch"] = None
    _release_slot_on_error()
    state["phase"] = "blocked"
    state["open_questions"] = redact_state_value([f"Permanent service failure: {exc}"])
    return state


async def _dispatch_result_error(state: CoordinareState, result: Any, ctx: dict[str, Any], _release_slot_on_error: Callable[[], None]) -> CoordinareState:
    """Non-success dispatch result: blocked card, slot released."""
    card_id = ctx["card_id"]
    performer_stage = ctx["performer_stage"]
    workspace_manager = state.get("workspace_manager")
    workspace_info = ctx.get("workspace_info")
    reason = str(result.get("reason", "Performer returned an error on dispatch."))
    logger.error(
        "dispatch_performer.performer_error",
        card_id=card_id,
        performer_stage=performer_stage,
        reason=reason,
    )
    # Tear down workspace to avoid leaking temp directories.
    if workspace_manager is not None and workspace_info is not None and workspace_info.path is not None:
        try:
            await workspace_manager.teardown(workspace_info.path)
        except Exception:
            logger.warning("workspace_teardown_failed.after_dispatch_error", card_id=card_id)
    state["workspace_path"] = None
    state["workspace_branch"] = None
    if result.get("reason_code") == "environment_identity_mismatch":
        symphony = state.get("current_symphony")
        cache_service = state.get("env_cache_service")
        if symphony is not None and cache_service is not None:
            cache_service.mark_runtime_health_failed(symphony, state)
            _release_slot_on_error()
            state["phase"] = "idle"
            return state
    # Reset stale error state from a previous card.
    if state.get("system_error_notified"):
        state["system_error_count"] = 0
        state["system_error_notified"] = False
    state["system_error_count"] = state.get("system_error_count", 0) + 1
    state["system_error_last_at"] = datetime.now(UTC)
    state["system_error_reason"] = redact_state_value(f"Performer dispatch failed ({performer_stage}): {reason}")
    _release_slot_on_error()
    state["phase"] = "system_error"
    return state


async def _finalise_success(state: CoordinareState, result: Any, ctx: dict[str, Any]) -> CoordinareState:
    """Successful dispatch: records PR artefacts and advance metadata."""
    card_context = ctx["card_context"]
    performer_stage = ctx["performer_stage"]
    card = ctx["card"]
    EXPORT_METRICS.run_started(str(performer_stage))
    # --- Success ---
    # 034: Reset token counters when dispatching the first role for a new card.
    lifecycle = list(state.get("lifecycle_sequence") or [])
    if lifecycle and performer_stage == lifecycle[0]:
        state["card_tokens_total"] = 0
        state["card_cost_estimate"] = 0.0
        state["card_budget_alert_sent"] = False
        from coordinare.metrics import METRICS
        METRICS.card_cost_estimate_dollars.set(0)

    # Attempts begin with implementation even when assessment/architecture
    # precedes it in the lifecycle. A failed dispatch never reaches this point.
    if performer_stage == "implementing":
        from coordinare.services.attempt_telemetry import start_attempt
        start_attempt(state, card, card_context.get("model"))

    # Dispatch acceptance is not completion. Retain the batch for replacement
    # workers of this stage while keeping the next role's queue separate.
    items = _feedback_for_dispatch(state, performer_stage)
    _record_dispatch_lifecycle(state, str(card.get("id") or ""), performer_stage, items)
    state["dispatched_feedback"] = {"stage": performer_stage, "items": items} if items else {}
    state["relay_feedback"] = []
    state["reconciled_dispatch_pending"] = False
    state["pending_pr_handoff"] = None
    override = state.get("pending_override") or {}
    if override.get("action") == "restart" and override.get("applied") and override.get("target_stage") == performer_stage:
        state["pending_override"] = None
        state["override_forced_dispatch"] = None
    # 426: the correction was just delivered — consume it. A failed dispatch
    # never reaches this point, so the correction stays pending for the retry.
    # Written only when actually pending so the absent-key contract holds.
    if state.get("observer_correction") is not None:
        state["observer_correction"] = None
    state["agent_dispatch"] = result
    state["agent_dispatch_at"] = datetime.now(UTC)
    state["performer_events"] = []
    state["performer_metrics"] = None
    # 380: the production clock summarises performer_events, so it is reset
    # with them. A fingerprint left over from the previous run sits above a
    # freshly empty stream and suppresses every reset until the new run
    # exceeds the old run's command count; a leftover timestamp measures the
    # new run from the old one's last command. Both kill healthy performers.
    state["last_production_at"] = None
    state["last_production_fingerprint"] = None
    # 380: the reprieve budget belongs to ONE performer run, exactly like the
    # production clock above it. Left behind, a run that spent its reprieve in
    # an earlier stage silently denies it to every stage after.
    state["convergence_reprieves"] = 0
    # 425: the observer's repetition streak and last verdict belong to ONE
    # performer run, exactly like the production clock above them. Left
    # behind, a streak from the prior stage would wake the observer on the
    # new stage's first poll. Guarded so the default-off path stays
    # byte-identical: dispatch must not write observer keys at all.
    if observer_enabled(state):
        state["observer_repetition_count"] = 0
        state["observer_verdict"] = None
    # 072 FR-072-5(c): snapshot the pre-turn clarifications count so the
    # per-role zero-progress guardrail can tell whether new clarifications
    # arrived during this performer turn (via route_issue_comments or
    # check_board).  A growth in this count is a "progress" signal.
    _clarifications = state.get("card_clarifications") or []
    state["clarifications_count_at_dispatch"] = len(_clarifications) if isinstance(_clarifications, list) else 0
    card["previous_status"] = card.get("status", "TODO")
    card["status"] = "IN_PROGRESS"
    _set_current_card(state, card)
    state["phase"] = "monitoring_performer"
    # 065 Fix 18: preserve the retry counter across a handle_system_error
    # re-dispatch on the same card+stage. The dispatch itself succeeding
    # doesn't mean the card made progress — if the model keeps returning
    # empty / unparseable output on the same stage, monitor_performer will
    # re-flip phase to `system_error` and handle_system_error needs the
    # count to accumulate so it can eventually escalate to BLOCKED.
    # Mid-retry signal: system_error_last_at is set (handle_system_error
    # keeps it; fresh check_board pickup has it None) AND notified is False
    # (notified=True means the prior card already exhausted its budget — that
    # is the genuine "stale from previous card" case, handled here as before).
    mid_retry = (
        state.get("system_error_last_at") is not None
        and not state.get("system_error_notified")
    )
    if not mid_retry:
        state["system_error_count"] = 0
        state["system_error_last_at"] = None
        state["system_error_notified"] = False
        state["system_error_reason"] = None
    return state
