# Contract: Dispatch Payload (Coordinare → Performer)

**Last updated**: 2026-10-20
**Boundary**: `AgentService.dispatch_card()` → wire (subprocess stdin) → `Score(**payload)` in performer

## Overview

The dispatch payload is the primary data contract between the coordinare and performer.
It flows through `AgentService.dispatch_card()`, is serialized as JSON over the subprocess
transport, and deserialized into the performer's `Score` pydantic model.

**Critical rule**: `AgentService.dispatch_card()` MUST pass through ALL `card_context` fields.
It MUST NOT selectively filter fields. The `Score` model on the performer side is the
authoritative schema — any field not on `Score` is silently dropped by pydantic (`extra="ignore"`).

## Field Registry

### Card Identity (set by check_board)

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `id` | str | yes | check_board | performer logging |
| `title` | str | yes | check_board | backend prompt, PR title |
| `description` | str | yes | check_board | backend prompt |
| `acceptance_criteria` | list[str] | no | check_board | backend prompt |
| `status` | str | no | check_board | informational |
| `previous_status` | str | no | check_board | informational |
| `issue_id` | str | no | check_board | issue details lookup |
| `issue_number` | int | no | check_board | informational |
| `issue_url` | str | no | check_board | informational |
| `work_item_ref` | str | no | check_board (items with no GitHub issue) | `docs/cards/{ref}-{slug}` path (397) |
| `work_item_pr_line` | str | no | check_board (items with no GitHub issue) | pull request body, in place of `Closes #N` (397) |

### Workspace (set by WorkspaceManager, overlaid by AgentService)

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `repo_url` | str | yes | WorkspaceManager | git clone/push, Score validation |
| `branch` | str | yes | WorkspaceManager | git checkout, push, PR head |
| `github_token` | str | yes* | WorkspaceManager | git auth, GitHub API calls |
| `workspace_path` | str | no | WorkspaceManager | informational (not used by performer) |

*Empty string allowed when K8s transport injects auth via secrets.

### Performer Lifecycle (set by dispatch_performer)

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `role` | str | yes | dispatch_performer | role-specific status handling (architect, reviewer, security, QA, assessor, etc.) |
| `persona_instructions` | str | no | dispatch_performer | backend prompt — role-specific behavior |
| `work_item_comments_by_coordinare` | bool | no | dispatch_performer (QA dispatches, 396) | the QA performer returns its evidence comment as `work_item_comment` on the response, and coordinare posts it on the work item through its provider. Absent or false (an older coordinare): the performer posts it on the GitHub issue itself. MUST be declared on `Score` |
| `workflow` | str | no | dispatch_performer (from role config, spec 164) | performer selects a role workflow from `performer.workflows` registry; absent/None means the pre-164 single-backend path. MUST be declared on `Score` — `extra="ignore"` would otherwise drop it and the workflow would silently never run |
| `reasoning_policy` | str or null | no | resolved model_endpoint (163) | optional `disable_thinking`; workflow gateway calls apply it directly, CLI calls carry it per model in `orchestration` through the canonical proxy. Omitted policy preserves existing routing and requests. |
| `workflow_env` | dict[str,str] | no | dispatch_performer and daemon bootstrap dispatch (from role config `workflow_env`, specs 164/174) | role workflow boot env, layered over the env cache's activation env: `QA_APP_START_COMMAND`, `QA_APP_SEED_COMMAND`, `PORT`. The operator channel for an app start command `infer_app_start_command` cannot infer. MUST be declared on `Score` |
| `verify_provided` | bool | no | env bootstrap manifest builder (174) | Score flag: coordinare supplied verify.sh; opted-in bootstrap protects it |
| `activate_provided` | bool | no | env bootstrap manifest builder (174) | Score flag: coordinare supplied activate.sh; opted-in bootstrap protects it |
| `project_id` | str | no | intake dispatch (spec 173, card-less curator run) | the project board's node id for the curator's add-to-board call. The mutation silently no-ops without it, so the run must report an empty value rather than appear to succeed. MUST be declared on `Score` |
| `repair_mandate` | dict or null | no | dispatch_performer (090 L3) | all implementer backend prompts: inherited check names and attempt/max_attempts; instruction omitted because the standing persona already carries the test-integrity rule |
| `scope_focus` | str | no | dispatch_performer (074) | structured prompt context in every backend and workflow model call; closer receives this advisory field alone |
| `scope_addon` | str | no | dispatch_performer (074) | structured prompt context, without changing base persona text |
| `max_tool_calls` | int or null | no | dispatch_performer (074) | Claude Code on POSIX: atomic PreToolUse hook caps admitted calls across relays and parallel calls. Other backends and workflows reject a configured cap explicitly; omitted cap preserves behavior. |
| `qa_findings` | list[dict] | no | dispatch_performer (from prior QA `WorkflowResult`, spec 164) | implementer backend prompt — structured repair brief from the previous QA round. Shape mirrors `scanner_findings`: `file`/`line`/`category`/`severity` plus `criterion`, `plan_check_id`, `expected`, `observed`, `evidence`, `repro_command`. Reports only; never prescribes a fix |
| `implementation_brief` | dict | no | dispatch_performer (projection of `PersistedSession.blueprint`, spec 165) | implementer backend prompt via `_card_docs`: summary, milestones, modules, data_model, interfaces, risks, size |
| `documentation_brief` | dict | no | dispatch_performer (projection of the blueprint, spec 165) | documenter side-run prompt: summary, docs, modules |
| `documentation_findings` | dict | no | completed analysing workflows, persisted per role (175) | early and final documenters: bounded attributed findings `{role, source_head, content_hash, terminal_marker, findings, truncated}`, five roles, 12,000 JSON characters per findings record |
| `completed_documentation` | dict | no | completed early documenter (175) | implementing legacy prompts and workflow turn briefs: `{head_sha, paths}`, consult if present in checkout; implementation brief remains authoritative |
| `documenting_side_run` | bool or null | no | side dispatch sets true; final dispatch false (175) | explicit early docs-only writer guard; null retains legacy inference from documentation_brief |

| `verification_brief` | dict | no | dispatch_performer (projection of the blueprint, spec 165) | QA workflow plan step: criteria, summary |
| `implementer_single_turn` | bool | no | dispatch_performer (from `blueprint.size == "small"`, spec 165) | implementer persona: no milestone loop, no PARTIAL_PROGRESS |
| `assessment` | dict or absent | no | dispatch_performer (from `PersistedSession.assessment`, spec 166) | architecting workflow: structured product reading (goal, expected behaviour, out-of-scope items, questions, assumptions, criteria with their source, carried clarifications). Injected ONLY into architecting stage dispatch; absent from all other stages. When present, architect intake renders it as the first section. |
| `review_findings` | dict or absent | no | dispatch_performer (from `PersistedSession.review_findings`, spec 169); monitor_performer on `security_failed` from the security stage when findings route to the implementer (spec 170 R-g), lifting the blocking findings in the same record shape | implementing workflow: structured findings from the reviewer (changed_files with hunks, findings with anchors and categories, survey commands, dispositions, coverage pass outcome, verdict, GitHub post result). Injected ONLY into implementing stage dispatch when a prior reviewing stage reported changes_requested with findings; absent from reviewing and all other stages. When present, implementer plan selects the repair lane and groups findings by file. Additionally lifted from security workflow findings routed to implementer in the same shape so the repair lane handles both security and review findings identically. |
| `relay_feedback` | list[dict] | no | dispatch_performer | backend prompt — human review comments to address. 126: entries MAY carry `id` (str, `fb-N`), `raiser` (str stage name or `ci`) and `re_raised` (bool) — the feedback-ledger contract keys the implementer echoes back via `feedback_dispositions` |
| `disputed_feedback` | list[dict] | no | dispatch_performer | 126: `{id, body, reason}` items the implementer disputed, injected ONLY into the raising stage's dispatch so its verdict adjudicates them |
| `pr_url` | str | no | dispatch_performer (from card) | reviewer/security post reviews to PR |
| `pr_node_id` | str | no | dispatch_performer (from card) | terminal status response for coordinare |
| `pr_diff` | str | no | dispatch_performer (fetched via get_pr_diff for review roles; also injected for the `security` stage when the security role's configured workflow is `security`, since the workflow's intake needs to parse the diff; spec 170 R-b) | backend prompt — raw unified diff for review roles (reviewer/closer/qa/tech_writer) so the model has the changes inline; omitted on fetch failure. When the security role runs the workflow, `pr_diff` is injected for the security dispatch. Without the workflow, the security stage still receives no `pr_diff`. |
| `security_floor` | dict | no | dispatch_performer for prose security jobs (107) | `{version: 1, files: list[str], diff_status: ok or empty}` requests the mandatory performer scan. A failed diff fetch or path overflow is explicit and holds closed. Declared on Score; survives HTTP metadata and subprocess dispatch. |
| `scanner_findings` | list[dict] | no | performer security floor (107) | Runtime findings injected into the prose backend prompt after the performer scans its checkout. Daemon dispatch sends an empty list. The response report is authoritative. |
| `architecture_plan_path` | str | no | dispatch_performer (from card) | backend prompt — reference architect's plan |
| `clarifications` | list[dict] | no | assess_card (embedded in card); dispatch_performer for assessing stage (spec 166, from `PersistedSession.card_clarifications`) | backend prompt — Q&A history; injected into assessing dispatch only from prior clarification rounds |
| `prior_clarifications` | list[dict] | no | dispatch_performer (from `PersistedSession.assessor_open_questions`, feature 123) | assessor intake (spec 166 `build_intake`, merged with `clarifications`): Q&A answers from prior assessor runs; injected on re-dispatch only, absent on first dispatch; each entry is `{"question": str, "answer": str}`. MUST be declared on `Score`, because `extra="ignore"` would otherwise drop it and the assessor would re-ask every answered question while the dispatch looked correct |

### Environment Cache (set by dispatch_performer, feature 060)

> **Transport note**: These fields are delivered via `JobInitPayload` over HTTP to containerized (Docker) performers. Subprocess performers receive them through the `Score` model pathway above. The `metadata` dict is a free-form extension point; performer images MUST declare any keys they read as explicit fields on their job-init model to avoid silent drops.

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `metadata` | dict[str, str] | no | dispatch_performer | extension point for per-job context |
| `metadata.env_cache_path` | str (within metadata) | no | dispatch_performer (when env cache ready) | performer activation — path to symphony's env cache subdirectory inside the container (e.g. `/devenv/my-project-a1b2c3`); absent when no cache configured or cache dir not yet ready |
| `coordinare_manages_services` | bool | no | env_cache (BootstrapJobPayload, feature 116) | env_bootstrap performer — when False (default, sourced from `EnvCacheConfig.coordinare_manages_services`), the performer owns env setup end-to-end and SKIPS the 101 service-readiness gate (success = toolchain verify.sh). Declared on the `Score` model (extra="ignore" would otherwise drop it). Defaults True so an older/synthetic payload preserves the coordinare-managed path |

### Backend Selection (set by dispatch_performer, feature 037)

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `backend` | str | no | dispatch_performer | select AI backend (opencode, junie, claude_code, codex) |
| `model` | str | no | dispatch_performer | select model within backend |

### GitHub Enterprise (set by dispatch_performer, feature 036)

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `github_api_url` | str | no | dispatch_performer | override GitHub REST API base URL |

## Enforcement Points

### 1. AgentService.dispatch_card() — `src/coordinare/services/agent_service.py`

MUST pass through `dict(card_context)` without field filtering.
Workspace fields from `WorkspaceInfo` are overlaid on top.

### 2. Score model — `agent/performer/src/performer/models.py`

MUST have explicit fields for every payload key the performer needs to read.
Uses `model_config = {"extra": "ignore"}` — unknown fields are silently dropped.
When adding a new field to the dispatch payload, it MUST also be added to Score.

### 3. Backend prompt builders

Each backend (`opencode.py`, `claude_code.py`, `codex.py`) has a `_build_task_prompt(score)`
function that constructs the prompt sent to the AI. It MUST include:
- `score.persona_instructions` (role-specific behavior)
- `score.relay_feedback` (human review comments)
- `score.acceptance_criteria`
- `score.clarifications` (Q&A history)
- `score.architecture_plan_path` (when present)

### 4. Contract tests — `tests/contract/test_dispatch_payload.py`

Integration tests that verify the full pipeline:
`card_context` → `AgentService.dispatch_card()` → wire → `Score(**payload)`

These tests MUST assert that every field in this registry survives the journey.

## How to use

### Field Registry format

The `## Field Registry` section contains one or more markdown tables. Each table row registers a payload field that crosses the coordinare → performer boundary. The first column of each table is the **field name** (wrapped in backticks in the raw table source, e.g. `` `field_name` ``).

`speckit.analyze` reads this registry automatically when it runs. If a spec or plan adds a new field to the dispatch payload but does not register it here, `speckit.analyze` will emit a `[CONTRACT MISMATCH]` warning.

### Adding a new field

1. Add a row to the appropriate section in `## Field Registry`:
   ```
   | `new_field` | str | no | your_node | what it's used for |
   ```
2. Follow the **Change Protocol** below to propagate the field through the codebase.
3. Run `speckit.analyze` after updating the spec and plan to confirm no mismatch warnings remain.

### How speckit.analyze uses this file

During the **Contract Check** detection pass, `speckit.analyze`:
1. Reads all `specs/contracts/*.md` files.
2. Parses every `## Field Registry` section's markdown tables to extract field names (first column values).
3. Scans the feature's `spec.md` and `plan.md` for field names mentioned in payload-change context.
4. Emits `[CONTRACT MISMATCH] Field '{field}' referenced in spec/plan but not registered in {contract_file}` for each unregistered field.

The check is **skipped silently** when no contract files exist or when the spec/plan contains no payload-change language.

## Change Protocol

When adding a new field to the dispatch payload:

1. Add the field to this contract document
2. Add the field to `card_context` in `dispatch_performer.py`
3. Add the field to `Score` in `agent/performer/src/performer/models.py`
4. Add the field to the relevant backend `_build_task_prompt()` if the AI needs it
5. Add a contract test assertion in `tests/contract/test_dispatch_payload.py`
6. Run contract tests to verify end-to-end delivery

## Reviewed environment identity (351)

| Field | Type | Producer and purpose |
| --- | --- | --- |
| `environment_manifest` | object or null | Daemon-owned accepted requirements and executable actions. |
| `environment_assessment` | object or null | Independent coverage acceptance bound to the manifest. |
| `environment_manifest_digest` | string | Canonical identity shared by installer and consumer. |
| `environment_verification_image` | string or null | Expected immutable installer target for bootstrap; clean-verified identity for consumers. |
| `environment_verification_platform` | string or null | Expected installer OS/architecture for bootstrap; verified consumer platform, matched to runtime status. |
| `environment_secret_names` | string array | Names for output redaction; values use the secret channel. |

### Reviewed environment identity extensions (353)

These are nested members of the registered `environment_manifest` and
`environment_assessment` objects, not additional top-level Score fields.

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `capabilities_digest` | string or null | yes for new acceptance | daemon discovery/review | daemon reuse/dispatch, performer contract validation |
| `inventory_digest` | string or null | yes for new acceptance | daemon inventory/review | daemon inventory invalidation, performer contract validation |

Legacy null identity members parse for migration but cannot authorize readiness.
Actual capability descriptions stay daemon-side; dispatch carries their digest through
the accepted manifest. Existing manifest digest covers both extensions.

### Complete execution source (353)

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `environment_execution_source` | compact version1 identity object | for reviewed environment dispatch | daemon validated pinned provider source | performer installer checkout preflight; source-bound execution reports |

Includes source_commit, tree_digest, file_count and expanded_bytes. Contains no source bytes, paths to temporary artifacts, credentials or full entry inventory. Missing legacy identity requires normal rebuild/reverification, never relabeling old evidence.


### Reviewed runtime receipt and original expiry (353)

These top-level fields are declared on `Score` and pass through dispatch metadata;
they are controller/runtime inputs, not model prompt instructions.

| Field | Type | Required | Set by | Used by |
|-------|------|----------|--------|---------|
| `environment_runtime_artifacts` | object or null | for a reviewed private-runtime consumer; null on initial bootstrap dispatch | daemon `dispatch_performer` from the cache's admitted installer receipt | performer `open_score_runtime` and contract execution validate the sealed artifacts against the exact manifest, complete source and runtime digests before clean startup |
| `environment_attempt_expires_at` | positive finite float or null (UTC epoch seconds) | for reviewed private-runtime bootstrap; null on consumer dispatch | daemon `dispatch_performer` from the original attempt journal expiry | performer `open_score_runtime` converts remaining wall time to a monotonic bound and takes the minimum with the runtime policy deadline; missing/expired bootstrap expiry cannot create a new allowance |

The receipt contains schema version, manifest/source/runtime digests, `sealed: true`
and bounded cache artifact names, hashes and sizes. It carries no source bytes or
credentials. The installer seals and reports its receipt after successful checks
and quiescence; the daemon must admit that evidence before consumer dispatch.
Neither a receipt nor an expiry authorizes failed or unrun required checks.
The contract roundtrip tests retain both fields through `AgentService` and `Score`.
