# coordinare Development Guidelines

To install Coordinare as a user, follow [setup for coding agents](docs/setup-for-agents.md).
This file covers developing the repository and running it from a checkout.

## Stack

Python 3.12+, FastAPI, LangGraph, pydantic v2, pydantic-settings, structlog, httpx, gql[aiohttp], prometheus-client, asyncio (stdlib throughout).

## Commands

The top-level `Makefile` is the canonical entry point — run `make` (or `make help`) to see
every task. It is a thin façade over `bin/` and `.venv` (nothing is reimplemented).

```sh
make help          # list all targets, grouped (dev / test / build / run / release / clean)
make test          # unit tests (env-unset applied automatically)
make test-all      # the WHOLE tests/ tree (default markers apply) — run before pushing
make lint          # ruff check src/ tests/   (make fmt = auto-fix)
make typecheck     # mypy -p coordinare (strict; per-module allowlist in pyproject, 433 ratchet)
make ci            # full CI parity — exactly what `bin/build --all` runs
make run           # start the daemon (sources .env first, or fails loudly)
```

Raw fallbacks (equivalent to the make targets above):

```sh
env -u COORDINARE_INFERENCE_MAX_TOKENS -u HERMES_CONTEXT_WINDOW .venv/bin/pytest tests/unit/
.venv/bin/ruff check src/ tests/          # lint
.venv/bin/ruff check --fix src/ tests/    # auto-fix lint
```

Always `set -a && source .env && set +a` before launching the coordinare daemon directly —
`config.yaml` expands `${VAR}` placeholders at load time and silently uses empty strings
without the env. (`make run` / `make start` do this for you.)

## Architecture

**`CoordinareState`** is a plain `dict[str, Any]` threaded through everything. Keys of note:
- `env_cache`: `dict[str, EnvCacheState]` — per-symphony bootstrap tracking
- `performer_services`: `dict[str, <service>]` — keyed by performer ID
- `symphony_github_services`: `dict[str, GitHubService]` — keyed by symphony name
- `performer_endpoints`: `dict[str, PerformerEndpointState]` — HTTP performer pool

**`Daemon`** drives the main poll loop in `daemon.py`. Each cycle iterates symphony configs and dispatches work via LangGraph nodes.

**Dispatch nodes** live in `src/coordinare/graph/nodes/`. They receive state, call performer services, and return state updates.

**Config** loads from `config.yaml` (with `${ENV_VAR}` expansion) via `CoordinareConfiguration` in `src/coordinare/config.py`. `SymphonyConfig.effective_config(global_config)` merges symphony-level overrides onto global defaults.

## Code Conventions

- `from __future__ import annotations` at the top of every module.
- Pydantic models that use `Path` or `datetime` as field types must import them at **runtime** (not under `TYPE_CHECKING`) — pydantic v2 calls `get_type_hints()` at class creation. Suppress the TC003 lint warning with `# noqa: TC003`.
- `TYPE_CHECKING` blocks are fine for everything else (protocols, heavy imports, circular refs).
- Background `asyncio.Task` references must be stored (e.g. in a `set` on the owning object with `add_done_callback(set.discard)`) to prevent GC — ruff RUF006 enforces this.
- Use `inspect.signature()` to check for optional parameters before passing them when calling across protocol boundaries (avoids breaking non-HTTP service implementations).
- Structured logging via `structlog.get_logger(__name__)`. Log keys use `snake_case.dot.separated` event names.

## Testing

- Test scenarios and fixtures must use fictional repository, organization, client and deployment identities. Anonymize captured regressions without changing the failure or dependency relationships. Keep private repository names out of test names, comments, data and fixture filenames. Actual public product interfaces and artifact identifiers may remain when they are the contract under test.

- Unit tests in `tests/unit/test_<NNN>_<feature>.py`.
- Async tests use `@pytest.mark.asyncio`.
- Tests that call config discovery must mock `Path.cwd()` — a real `config.yaml` exists in the project root and will be picked up otherwise.
- `VolumeMount.container_path` is a `PurePosixPath`; use `str()` when comparing to string literals in tests.
- `filterwarnings` in `pyproject.toml` must not carry a blanket `ignore::DeprecationWarning` — deprecation debt has to surface in test output. Add one narrow, justified ignore per offending dependency and delete it when the dependency moves.

## Workflow

- Feature branches named `<NNN>-<feature-name>` matching the spec directory.
- Specs live in `specs/<NNN>-<name>/` (spec.md, plan.md, tasks.md, data-model.md, contracts/).
- Run `/speckit.analyze` before `/speckit.implement`.
- PR target is `main`; squash merge.

## Workflow Skills

Workflow skills come from ViviDynamics/skills at tag 2026.11.3. They are installed in both `.agents/skills/` and `.claude/skills/` (which OpenCode reads via `.opencode/skill`). Never edit the installed copies. To update: fix upstream, bump the tag in repo-specific configuration, and re-install. Repo-specific settings (merge flags, test commands, known flakes) live in `repo.env.example`.

Each contributor sets `COORDINARE_ASSIGNEE` to their own GitHub login in their local `repo.env`, or for Claude Code in the uncommitted `.claude/settings.local.json` under `env`. ship-issue claims an issue by assigning it to that login before any work starts, and stops when someone else already holds it. Never commit a login in `repo.env.example` or `.claude/settings.json`.

## Ship-Issue Standing Rules

- **Implement stage lanes**: Bug-shaped issues use direct TDD fix branches (established pattern). Feature-shaped issues use `Skill("work-issue-speckit")` and require `speckit.analyze` before implementation.
- **Review gate**: Adversarial review over the full diff is a standing rule. Run it before merge and re-verify every claim by executing it. Also available: code-review skill (if available) and copilot-review (Copilot does deliver reviews here, unlike the in-house scheme).
- **Required checks**: Lint, Test, Build Success gate the merge. All other jobs (Chart, Daemon Image, Coverage, E2E, Performer, Docker, Benchmark) are advisory and do not block.
- **Main branch merge**: Coordinare's main requires no approving review and no --admin. BLOCKED here signals something else is wrong; check run conclusions before reaching for bypasses.

<!-- MANUAL ADDITIONS START -->

## Running a deployment

To install Coordinare as a user, without a checkout, follow
[setup for coding agents](docs/setup-for-agents.md). The rest of this section is for running
from a repository checkout.

Read before starting the daemon, editing `config.yaml`, or diagnosing a failure. Most
problems found while skipping this step are setup, not code.

- `README.md` — the Quick Start and its numbered steps
- `docs/onboarding/` — overview, architecture, performer lifecycle, harnesses and shims,
  configuration, env cache
- `docs/quickstart-selfhosted.md` and `docs/operators/litellm-proxy.md` — the
  self-hosted / OpenAI-compatible path and the validated model matrix
- `config.example.yaml`, or the `config.example.<backend>.yaml` that matches the deployment

Follow the README's steps in order. Copy an example config rather than writing one from
memory (the examples are the authoritative format), create `.env` from `.env.example`, and
run `python -m coordinare config validate` before starting the daemon.

On Windows, prefer `docker-compose up` to running the daemon natively. The git and
container plumbing assumes POSIX; the compose container sidesteps CRLF line endings in
container scripts and the rest of it. Coordinare's own subprocess env allowlist does now
carry the Windows variables git needs (`coordinare/lib/subprocess_env.py`), so a native
run resolves hostnames — that fixed one specific failure, not the class.

## Model selection (080 — dual-model orchestration)

Model selection is unified behind three root-level config catalogs, referenced by name:

- **`endpoints`** — where models are served. `kind` splits **native** vendor clouds (`openai`/`anthropic`: harness uses its own client, no `base_url`, no proxy) from **self-hosted** (`litellm`/`ollama`/`vllm`: requires `base_url`, proxy-eligible).
- **`model_endpoints`** — named `{model @ endpoint}` pairs (the unit of model selection).
- **`modes`** — named orchestration behaviors: `strategy` ∈ `single | always | conditional | think_once`, plus `tool`/`thinking`/`classifier` model_endpoint refs and params.

Each performer is `{ backend: <harness>, mode: <mode-name> }`. **Inline `performers.<role>.model` is removed (hard cut)** — its presence is a load-time error. Resolution chain: `performer.mode → modes → model_endpoints → endpoints`, validated at load (`ProjectConfiguration._validate_orchestration_catalogs`). Coordinare resolves the dispatch model via `resolve_performer_dispatch_model(role)` and, for non-`single` modes, the full block via `resolve_performer_orchestration(role)` (rides `card_context['orchestration']` → `metadata`).

**Dual-model proxy** (`agent/performer/src/performer/proxy/`): for non-`single` modes the performer launches an in-container aiohttp reverse proxy (`DualModelProxy`, generalizing the 073 `ClaudeCodeShim` seam) and points the backend's provider base-URL env at it (`proxy/launch.py`). The proxy normalizes the CLI request to a canonical `LLMRequest`, runs the strategy (planner `think` with tools hidden → executor `act` with the plan injected as a system message), and assembles one wire-correct response. **Constraint: `hermes` has no provider-base-URL override → `strategy: single` only.** SSE streaming + the live self-hosted validation round are the remaining 080 follow-ups.

## Recent Changes

- **134-token-cost-accounting**: tokens and cost come from the transcript `usage` records (129), not a flat rate. `services/token_usage.py` holds a `TokenLedger` (per run, stage, card, symphony and UTC day; per-turn entries up to a bound) fed by `HTTPPerformerService._count_usage` after every accepted transcript batch, so totals rise during a run. It is rebuilt from the transcript files at boot (`load_from_transcripts`); the daemon writes `stage` on each usage record to make that rebuild exact. Cost comes from the per-model `cost_tracking.prices` table (exact ids, aliases, `prefix*` patterns, optional `default_price`, required `pricing_as_of`); an unmatched model shows its tokens and an unknown cost. The old `cost_per_million_tokens` is a deprecated fallback with a startup warning. Dashboard: `dashboard_static/usage.js` (formatting and tooltips), the header spend strip (`#spend-strip`), Metrics, the board card, card detail and run header. No persisted state. Spec: `specs/134-token-cost-accounting/`.
- **129-run-transcripts**: every containerized performer run writes a full, untruncated JSONL transcript to `<state directory>/transcripts/<symphony>/<card>/<run_id>.jsonl` (`transcripts.dir` overrides; the root is refused, and transcription disabled, if it lies inside a performer mount such as `performer_log_dir`). The performer buffers records per job (`performer/transcript.py`, `TranscriptBuffer`) and the daemon pulls them incrementally with `GET /jobs/{id}?transcript_after=N`, deduped by seq, drained before teardown. The schema, writer, byte cap and retention live in `coordinare/services/run_transcript.py`; the config is `transcripts:` (`enabled`, `retention_days`, `max_bytes_per_run`). Spec: `specs/129-run-transcripts/`.
- **107-no-daemon-clone**: only the development subprocess transport uses a daemon checkout. `WorkspaceManager.prepare` runs no git for every other transport, even if a caller requests a local clone. Prose security jobs run the 083 semgrep and bandit floor in the performer before starting the backend, then return a versioned `report.security_floor`. The daemon gates that response and holds missing, incomplete, malformed or unsupported scan evidence closed. Configured security workflows retain their performer scan. With no clone, `persona_classifier._fetch_project_context` reads `CLAUDE.md` and `AGENTS.md` through `get_file_content` at the PR head. Spec: `specs/107-no-daemon-clone/`.

- **404-qare-qa**: the QA stage can run on QAre (`stage_providers.<name>.kind: qare`, `performers.qa.provider`). Each run is a stage job (423): QAre runs in an ephemeral performer container, never on the daemon's host. Evidence goes to the `qa-assets` branch through GitHub's REST Git Data API (`services/qare_publish.py`), read from the run's directory under `work_dir`, never a push of a pull request branch. Plan: `docs/plans/2026-11-27-qare-qa.md`.
- **403-progettare-architect**: with `performers.architect.provider` naming a `progettare` provider, each request is a stage job (423): the pinned Progettare CLI runs in an ephemeral performer container against a shallow, read-only clone of the default branch made there, with its run directory under `runs_dir`. It never touches the card's branch or workspace and never pushes. Docs: `docs/stage-providers.md`.
- **423-providers-in-performer**: 107 and 555 hold without exceptions. Stage providers that need a checkout (QAre, Progettare) run as stage jobs: `services/stage_jobs.py` starts one `docker run -d --rm` container of the role's performer image per request id (`stage_providers.<name>.image` overrides it), with the request's directory mounted at the same path, running `python -m performer.stage_jobs <kind> <dir>`. The checkout is made inside it by the performer's workspace layer (`performer/stage_checkout.py`), never in the mounted directory. The container is named from its directory and labelled `coordinare.stage_job=<request id>`, not `coordinare.performer.id`, so the startup orphan sweep leaves it running and a restarted daemon finds it by name; a finished run is read from its files. The token reaches the container through a private `--env-file` only. `services/qare_runner.py` and `services/progettare_runner.py` now only name the job directory's files; `tests/unit/test_423_providers_in_performer.py` fails if either provider spawns git on the daemon host. Docker runtime only; Kubernetes reports the provider unavailable. Plan: `docs/plans/2026-11-27-providers-in-performer.md`.
- **435-qare-sandbox**: `stage_providers.<name>.sandbox: sysbox` (QAre only, off by default) gives each QAre run its own Docker engine. Every container of that provider, the job and its probes, gets `--runtime=sysbox-runc` and nothing else (`DockerStageJobs(runtime=...)`); never `--privileged`, a Docker socket or a security-opt, which `tests/unit/test_435_qare_sandbox.py` asserts over every argument list a QAre provider produces. Before the first container, `docker info` must list `sysbox-runc`, else the provider is unavailable with the reason; under Kubernetes it stays unavailable (#443). With the endpoint's `egress_allowlist` it runs behind a proxy (447, below). The engine is in `agent/performer/Dockerfile.sandbox` (FROM full, Docker's packages pinned), whose `sandbox-entrypoint.sh` starts dockerd before the performer's entry point; `Dockerfile.full` and `Dockerfile.base` carry no engine. Cleanup is #432's: removing the job's one container by name removes the engine. Doctor reports the `sysbox-runc` check per sandboxed provider. Plan: `docs/plans/2026-11-27-qare-docker-sandbox.md`.
- **447-sandbox-egress**: a sandboxed QAre provider whose runs take an endpoint with `egress_allowlist` enforces it outside the job container, since root in the sandbox (and anything with the inner Docker) could rewrite the container's own iptables. `DockerStageJobs.proxied`: per job, `docker network create --internal -o com.docker.network.bridge.inhibit_ipv4=true <job>-egress`, a proxy container `<job>-egress` (`python -m performer.egress_proxy --allow ... --idle-exit 180`, `--user 65534:65534 --read-only`, default bridge plus that network), then the job with `--network <job>-egress -e PERFORMER_EGRESS_PROXY=http://<proxy ip>:3128` and no `NET_ADMIN`. Inner containers are NATed through the job's one interface, so the proxy is their only exit too. Probes run with `--network none`. Any setup failure removes what was made and starts no job; `sandbox-entrypoint.sh` waits for the proxy before dockerd, exits if it does not answer, and connects every 30 s while the job runs so the proxy idles out after it. Health's engine check imports the proxy module. `stop()`, a `state()` that finds the job gone, and a sweep at each start (labelled networks whose job is gone, older than ten minutes) remove the proxy and network. Without the sandbox, 449 (next) applies. Tests: `tests/unit/test_447_sandbox_egress.py`, `agent/performer/tests/unit/test_egress_proxy.py`. Plan: `docs/plans/2026-11-27-sandbox-egress-allowlist.md`.
- **449-egress-all-performers**: every Docker performer whose endpoint has `egress_allowlist` runs behind #447's proxy, not in-container iptables. Ephemeral performers (`performer_lifecycle.start_ephemeral` with `performer_egress`): `docker network create --internal -o com.docker.network.bridge.inhibit_ipv4=true coordinare-egress-<id>`, a proxy container of that name (`--user 65534:65534 --read-only`, the endpoint's `extra_hosts`, default bridge plus that network) that also publishes the performer's port (`-p <bind_host>:<port>:8088`, `--forward 8088=<alias>.:8088`) and exits once the performer is gone (`--follow <alias>.`, an absolute name so no search domain resolves it outside), then the performer with `--network <name> --network-alias <name>-performer -e PERFORMER_EGRESS_PROXY=...`, no `-p`, no `NET_ADMIN`. The proxy is set up just before the performer's `docker run`; any failure tears both down and raises `ContainerStartError`. `DockerExecutor.port_of` follows the performer's `coordinare.performer.egress` label to the proxy, so reconciliation adopts proxied performers. The proxy also gets `--within <subnet>` (read with `docker network inspect`): forwards dial, and `--follow` counts, only addresses on the performer's network. `DockerRuntime.stop` reads that label before stopping and removes the proxy and network once `performer_lifecycle.gone` confirms the performer is not running (network removal retried); `performer_lifecycle.stop`, `cleanup_orphaned` and 218's `confirm_stopped` are unchanged and rely on `--follow` (only a definite NXDOMAIN counts as a miss, three in a row). Each proxied start sweeps egress networks older than ten minutes (Docker refuses in-use ones). `ClaudeCodeShim`'s aiohttp session sets `trust_env=True` so it reaches the gateway through the proxy. The proxy never carries `coordinare.performer.id`. `entrypoint.sh` with `PERFORMER_EGRESS_PROXY` waits for the proxy before the backend install (exit 1 if it does not answer), exports the proxy variables and `NODE_USE_ENV_PROXY=1`, and refuses `PERFORMER_EGRESS_ALLOWLIST` beside it. `DockerStageJobs` is proxied for any allowlist (sandbox or not); without the sandbox the proxy follows the job's name instead of `--idle-exit`. `egress_mode: iptables` on the endpoint restores the old NET_ADMIN rules (advisory); the sandbox ignores it. Kubernetes: not applied, #454. Tests: `tests/unit/test_449_performer_egress.py`, `agent/performer/tests/unit/test_egress_proxy.py`, `tests/unit/test_performer_entrypoint.py`. Docs: `docs/egress-allowlist.md`. Plan: `docs/plans/2026-11-27-egress-allowlist-all-performers.md`.
- **461-node-env-proxy**: QAre runs on Node, whose own `fetch`/`http`/`https` ignore the proxy variables unless `NODE_USE_ENV_PROXY=1`. Behind a stage job's egress proxy both entry points set it next to the proxy variables (`entrypoint.sh` since 449, `sandbox-entrypoint.sh` now too), and `BASE_ENV` in `performer/stage_jobs/qare.py` and `progettare.py` passes it on (it was dropped there, so QAre's target health check went direct and failed). The #450 restart copies the job's environment, so it survives the hand-over. No allowlist: not set, nothing changes. `stage_checkout.py` runs only git, so its list is unchanged. Tests: `tests/unit/test_461_node_env_proxy.py`.
- **462-egress-prompt-teardown**: a proxy that follows its performer or stage job (`--follow` with `--within`) also counts each connection from the followed container's own network as a sighting (`serve` wraps the proxy port's handler; forward ports and other networks do not count), so a job that ends before the first 10 s lookup is followed out after three misses instead of the ten minute grace; misses before the first sighting do not count, and a container never seen still gets the grace, so a slow start is never raced. `StageJobs.ended(job_dir)` (new): QAre's `_read` and Progettare's `_inspect` call it whenever they read the job's status or result (including one written while Docker was asked). `DockerStageJobs.ended` (proxied only) starts a stored background `_release` task and waits at most `ended_wait_seconds` (5 s), so a hung Docker never holds up the verdict; the task waits up to `ended_settle_seconds` (30 s) for the container to go, then removes proxy and network, retrying `ended_remove_attempts` times. `_egress_down` returns whether both are confirmed gone (`_already_gone` accepts only Docker's nothing-to-remove answers); only then is the job put in `_released` (also by `state()`), and a released job costs no Docker call on later reads. A new start of the same job cancels an earlier attempt's release and clears the mark. A container still up after the settle keeps its egress (`--follow`, then the start sweep). Tests: `tests/unit/test_462_egress_teardown.py`, `agent/performer/tests/unit/test_egress_proxy.py`.

- **555-implementer-side-rebase**: coordinare never clones, rebases or pushes a branch. The daemon-side rebase of 047/096/097 (`run_rebase_round`, `rebase_branch`, `force_push_with_lease`, `prepare_conflict_resolution`) is removed from `services/rebase.py` and from its four call sites (pre-dispatch guard, `check_board`, `merge_pr`, multi-session preflight). That module now runs no subprocess at all: the main SHA comes from `GitHubService.get_branch_head_sha` (REST), not `git ls-remote`.
  - **Daemon (decides)**: `check_mergeability` plus `classify_pre_dispatch`, and the 096 anti-thrash marker. A CONFLICTING or BEHIND in-flight branch is routed to the implementer by `request_implementer_rebase`, which queues one relay-feedback entry (`kind: branch_divergence`, with `main_sha` and `expected_head_sha`). No request is issued while a documenter side run is active.
  - **Performer (does)**: `workspace._rebase_onto_base` runs `git rebase origin/<base>` at workspace setup (a clean rebase needs no model; a conflict is aborted and left to the agent). `_push_requested_rebase` publishes the rewritten branch with `--force-with-lease` pinned to `expected_head_sha`. It is the only place a performer overwrites an existing remote branch, and it refuses when anyone else pushed (165 FR-013 holds).
  - **Fail open**: the pre-dispatch guard dispatches normally on every "cannot tell" path. Its one refusal is "already asked for this exact (main, head)", and that blocks the card with a reason instead of waiting silently.
  - **Config**: `implementer_rebase.enabled`, default `true`.
  - Log vocabulary and the removed `rebase.*` events are mapped in `specs/555-implementer-side-rebase/contracts/events.md`.

- **551-mcp-management-layer**: new `src/coordinare/mcp/` package (entry point `python -m coordinare.mcp`) exposing the full operator surface to external AI agents over MCP. Proxies the dashboard REST API (stateless sidecar, Helm port 8091); bearer auth with a dedicated agent token distinct from the dashboard token; 16 consolidated tools with MCP annotations and shared `ToolResult` error mapping. Phase 1 of an epic: 552 adds stdio local mode, 553 adds the OAuth 2.1 resource server. Spec: `specs/551-mcp-management-layer/`.

- **075-implementer-ci-gate**: `_evaluate_ci_gate` in `src/coordinare/graph/nodes/monitor_performer.py` runs at the implementer→reviewer hand-off, emitting `pass | hold | bounce | escalate` per the spec. Required-checks resolver in `src/coordinare/services/required_checks_resolver.py` falls back through `persona_check_map` → `branch_protection` → `all_head_checks`. PR rollup comments in `notify.py` are deduped per `(head_sha, verdict, required, failed-names)` signature.

- **076-qa-cycle (dispatcher dedup + lifecycle correctness)**: 5 user stories closing the 2026-05-28 duplicate-dispatch incident.
  - **In-flight guard + per-card mutex** (`src/coordinare/services/dispatch_guard.py`): `dispatch_performer` now wraps its body in `async with dispatch_mutex(card_id, performer_stage)` + `await check_inflight(state, card_id, performer_stage)`. Refuses dispatch when an in-flight session is still alive; emits `dispatch_performer.in_flight_guard_tripped`.
  - **Startup reconciliation pass** (`src/coordinare/services/reconciliation.py`): `run_startup_reconciliation()` is called from `daemon.py` boot. Enumerates `coordinare.spec_version=076`-labelled Docker containers via `DockerExecutor` and emits one of `adopted | reaped_and_replaced | fresh_dispatched | skipped_persistent | orphan_swept` per in-flight card.
  - **Docker labels** (`src/coordinare/services/performer_lifecycle.py` + `http_performer_service.py`): every ephemeral container now carries `coordinare.session_id`, `coordinare.card_id`, `coordinare.performer_stage`, `coordinare.daemon_started_at`, `coordinare.spec_version="076"` plus the existing `coordinare.performer.id`. `_active_jobs` is keyed on the coordinare-allocated `session_id` (not the job-runner's `job_id`).
  - **Wedge invariant** (`detect_wedged_state`): runs at end-of-cycle in `daemon.py`. When `active_card` is pinned but no session exists and `phase=idle`, releases the pin by default (clarification Q1). After ≥3 wedges in 24h, promotes to BLOCKED.
  - **Board ↔ state reconciliation** (`reconcile_board_state`): per-cycle check. Releases the pin when the board moved the card back to TODO/BACKLOG while local pins IN_PROGRESS/IN_REVIEW/BLOCKED. Forward divergences (board=IN_REVIEW, local=IN_PROGRESS) are deferred to the existing startup `_reconcile_with_board` path.
  - **PR-artefact write-through** (`monitor_performer._record_pr_artefacts`): every successful turn's `pr_url`/`pr_node_id`/`pr_number`/`head_sha`/`pushed_branch` is mirrored to BOTH `state.active_card` and `state.active_sessions[card_id]` with a `pr_artefacts_recorded_at` audit timestamp. Prevents the "successful turn forgotten" failure mode.
  - **Idle-timeout retry counter** (`src/coordinare/services/retry_counter.py`): per-`(card_id, performer_stage)` rolling counter, default 2 retries per 24h window, then BLOCKED. Persists across daemon restarts via `idle_timeout_retries` on `PersistedSession`. Caps the qwen-stall failure mode.
  - **Drain-or-reap relay handoff** (`drain_or_reap`): on `partial_progress` + idle-timeout retry, the prior container is drained (5 s budget) or force-stopped (5 s budget) before fresh dispatch — closes FR-007 "no agent_dispatch={} while prior container still alive".
  - **Multi-PR divergence detection** (`detect_multi_pr_divergence` + `github.list_prs_by_branch_prefix`): immediately before each dispatch, queries GitHub for open PRs matching `coordinare/<card_node_id>/`. >1 match → refuse dispatch.
  - **Notification dedup** (`notify._should_emit_card_dispatched`): suppresses `card_dispatched` events when the most recent reconciliation pass produced `ADOPTED` or `SKIPPED_PERSISTENT`.
  - **Schema v6 → v7** (`state_store.py`): 5 new PersistedSession fields — `idle_timeout_retries`, `pr_artefacts_recorded_at`, `multi_pr_divergence`, `wedge_count_window`, `reconciliation_decisions_last_startup`. v1–v6 snapshots load with safe empty defaults.
  - **Structured-log vocabulary** (grep recipes for operators):
    - Reconciliation: `daemon.reconciliation_pass_(started|complete|aborted_docker_unreachable|budget_exceeded)`, `daemon.session_adopted`, `daemon.orphan_swept`, `daemon.reap_failed`, `check_board.stale_session_reconciled`
    - In-flight guard: `dispatch_performer.(in_flight_guard_tripped|in_flight_guard_probe_failed|mutex_waited|multi_pr_divergence_refused)`
    - Wedge invariant: `daemon.wedged_state_detected`, `daemon.wedge_resolution`
    - Board sync: `daemon.board_state_reconciled`, `daemon.board_state_diverged_deferred`
    - PR write-through: `monitor_performer.pr_artefacts_recorded`
    - Retry counter: `monitor_performer.idle_timeout`, `monitor_performer.idle_timeout_exhausted`
    - Notification dedup: `notify.card_dispatched_suppressed`
  - **Config**: new top-level `dispatcher_dedup:` block with 8 tunables (defaults reflect clarifications Q1–Q5).

- **090-baseline-repair-autonomy**: three independently opt-in layers, all **default-off** so routing, QA verdicts, and merge decisions stay byte-identical to a pre-spec-090 build (**SC-006**). All three live under the symphony-level `persona_scope:` block in `config.py` (`PersonaScopeConfig`):
  - **L1 `baseline_prevention_gate`** (`{ enabled: false }`) — when enabled, the closer refuses to merge while the **base** branch's *required* checks are red (`evaluate_base_gate` in `src/coordinare/services/base_gate.py`, consumed by `monitor_pr.py`). Re-read every cycle, never latched; fail-safe — a `None`/unreadable base rollup yields INDETERMINATE/PROCEED and never hard-blocks (FR-005).
  - **L2 `baseline_classification_gate`** (`{ enabled: false }`) — when enabled, **observe-only**: classifies each head failure INHERITED / INTRODUCED / FLAKE / UNKNOWN by comparing a reason-sensitive failure signature (`failure_signature.make_failure_signature`) against a merge-base baseline index (`monitor_performer._build_baseline_index` → `failure_classification.classify_failure_origin`). Emits the classification only; takes no autonomous action and never affects the verdict.
  - **L3 `inherited_repair_gate`** (`{ enabled: false, max_repair_attempts_per_head: 1 }`) — when enabled, the implementer may repair INHERITED *stable* failures on the card's existing branch into its open PR, gated by a **dual test-integrity guard** (static `test_integrity_guard.analyze_diff` on the hot path **plus** an automated adversarial `diagnostic`-role reviewer in fresh context, `monitor_performer._dispatch_repair_reviewer`). Either veto — or any uncertainty — rejects and escalates (`phase="blocked"`); the loop never auto-merges and fails safe. `max_repair_attempts_per_head` is a per-head budget (`0` = repair disabled even when `enabled`; range 0–20), tracked via schema-v9 `inheritance_repair_counter` + append-only `repair_audit`.
  - **L3 branch-protection prerequisite**: enabling L3 requires GitHub branch protection's **"Dismiss stale pull request approvals when new commits are pushed"** to be ON for the protected branch, so a repair push re-opens review rather than riding a prior human approval into an auto-merge.
  - **FR-011**: the raw PR diff text is never logged — only a length summary on success / an error type on failure.

- **138-dashboard-activity-feed**: a live, newest-first, per-card-filterable activity feed on the dashboard, so an operator can tell "working" from "wedged" without Slack.
  - **`ActivityLog`** (`src/coordinare/services/activity_log.py`): bounded in-memory history — `deque(maxlen=2000)`, 200-char text / 80-char title truncation at ingest, per-card duplicate suppression keyed on `f"{activity_type}|{card_id}|{stage}|{text}"`. **`timestamp` and `seq` are deliberately not in the key** — including either disables suppression and makes a wedged agent (backends re-report their whole accumulated event list) scroll as if healthy. Nothing is persisted; the feed covers one daemon run.
  - **`activity_log` on `CoordinareState`** (`graph/state.py`, beside `notification_service`): owned by `DashboardStore`, passed into `_bootstrap_services` as a keyword from `__main__.py` — one shared instance, never constructed twice. Every reader uses `state.get("activity_log")` and no-ops when absent.
  - **`activity_event` SSE kind** (`dashboard.py`): a new event name alongside `state_update`, discriminated by a reserved `_event` key. `state_update` is unchanged but for one additive key, `activity_quiet_threshold_seconds`. On connect: `state_update` first, then a backfill `activity_event` (oldest-first, snapshotted at subscribe time so nothing is sent twice or lost). On idle timeout the `": keepalive\n\n"` comment stays first and byte-identical; a new `heartbeat` event follows it, because SSE comments never reach `EventSource` listeners and the client's silence timer needs a JS-visible ping.
  - **`ActivityLog.sink`** — set once to `broadcaster.broadcast_activity`. Writers are graph nodes holding a log but no broadcaster; without the sink every pushed entry would reach an open browser only on its next reconnect backfill, and that failure is silent in unit tests.
  - **Stall / stuck / auto-recovery now reach the UI whether or not a notification channel is configured.** The bug was a *delivery* failure, not a detection failure: the stuck decision was made, then handed to a notification service with nothing to route it to and dropped (`notification.py` `notification_unrouted`). Push sites: `monitor_performer.py` (agent-event batch where `new_events` is already in hand, stall watchdog trip, and a wrapper recording terminal `blocked`/`system_error`), `daemon.py` (stuck), `check_board.py` (auto-recovered, recorded *before* the existing `if notif is not None` branch). In `daemon.py` the dead `notification_service is not None` gate was dropped, the dispatch gained its own inner guard, and the cooldown stamp moved out of the `try` so it lands whether or not a channel exists.
  - **Config**: `stuck_alerts.quiet_threshold_seconds` (default `300`, `0` disables) — silence before the dashboard marks a card quiet. Quiet detection is client-side and anchors on `max(newest entry, agent_dispatch_at)`; the dispatch-timestamp fallback is what surfaces a session restored after a daemon restart, which has no retained entry and produces no stage transition.
  - **Front end** is vanilla JS in `src/coordinare/dashboard/dashboard_static/` (served as `/static/<name>.js`; the application script is `app.js`, loaded last, since 176). Its *logic* is gated by `tests/unit/test_138_client_js.py`, which slices the feed JS verbatim out of `app_js()` (`tests/unit/dashboard_js_slices.py`) and executes it under node against a DOM stub (`tests/js/activity_feed_checks.js`). No browser, no npm install, no timers, and node is already required by spec 124. Covers quickstart checks C1, C2, C4, C6–C11 and C3's timing logic; `make test-js` runs it alone. Contrast over the `.ev-*` tokens is automated separately (`tests/unit/test_138_contrast.py`, WCAG 2.1 AA). **Still manual**: visual rendering and responsive layout, screen-reader announcement behaviour, and keyboard focus order (T049a).

<!-- MANUAL ADDITIONS END -->
