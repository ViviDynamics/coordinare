# Testing environment bootstrap in isolation

Use the checkout's development virtual environment. Run these targets from the repository root.

```sh
make test-bootstrap STAGE=list
make test-bootstrap STAGE=repair
make test-bootstrap STAGE=review
make test-bootstrap
```

The last command runs the entire curated set. Each stage starts with its own local
fixtures. You can run any stage first. The offline target makes zero inference
requests, even if gateway credentials are present. Runner tests use temporary
directories and can start local fixture processes. No production checkout,
remote model, deployment, or private VM image is required.

| Stage | What the fixtures exercise |
| --- | --- |
| `source` | Inventory, pinned content, source transfer and paging |
| `scope` | Required criteria, splitting and combining work, reuse |
| `scope-review` | Independent decisions, revisions and prior findings |
| `probe` | Probe plans, evidence binding and interrupted effects |
| `author` | Installation authoring and delivery of complete usability and runtime needs |
| `checks` | Check authoring, version requirements, required mappings and duplicates |
| `merge` | Combining parts, correcting conflicts and preserving frozen records |
| `review` | Cited source reads, command excerpts, required outcomes and image builds |
| `runtime` | Guest supervision, resource admission and readiness ordering using simulated guest boundaries |
| `install` | Install order, fresh source and cache reuse |
| `activation` | Missing directory templates and blocked prerequisites |
| `services` | Startup, stable health, blocked checks and teardown |
| `combined` | The install, activation and service suites together, including dependency and recovery checks |
| `dependency-repair` | Faulty install guides, GLM repair boundaries, evidence integrity and multi-attempt history |
| `verify` | Independent consumer, required checks and acceptance gates |
| `repair` | Root causes, indirect fixes, incomplete retries and escalation |
| `trial` | Eligibility, isolation, budget and rejection of trial evidence for acceptance |
| `budget` | Model effort, deadlines, full installation and verification reserves |
| `resume` | Checkpoint integrity, progress and interrupted calls |
| `cleanup` | Cancellation, cleanup deadlines and teardown evidence |
| `transport` | Request limits, route refusal and all seven model fixtures against an in-memory gateway |

The [stage selector](../../scripts/bootstrap_stages.py) lists the exact pytest
cases. To check the handoffs after isolating a defect, run the daemon integration
fixtures with scripted model responses.

```sh
env -u COORDINARE_INFERENCE_MAX_TOKENS -u HERMES_CONTEXT_WINDOW \
  .venv/bin/pytest -q tests/integration/test_376_bootstrap_*.py
```

## Optional one-request GLM check

Run the offline suite for the stage first. The separate GLM target sends one
fictional task to the selected gateway. It has no repository reader, checkout,
probe executor, service launcher or installation authority. It exposes only
the fixture guide and task packet to Nare. Generated commands remain data.

Use a private route file for your own GLM deployment. The example values are
fictional. Set `validated` only for a route you have verified. The client checks
the route shape. Only the gateway operator can confirm billing, aliases and
server-side fallback settings. Use a credential restricted to the intended
free model.

```json
{
  "model": "local/glm-5.3-flash",
  "base_url": "https://models.example.invalid/v1",
  "api_key_env": "BOOTSTRAP_GATEWAY_KEY",
  "validated": true
}
```

Supply the credential through the named environment variable. Keep the
credential out of the route file, shell history and version control.
The gateway must serve model metadata at `/v1/model/info` and support
Chat Completions with JSON object responses.

```sh
export BOOTSTRAP_GLM_ROUTE=/absolute/path/to/private-route.json
make test-bootstrap-glm STAGE=review
```

For one isolated request, choose `scope`, `scope-review`, `probe`, `author`,
`checks`, `review` or `repair`. There is no live `all` option. By default each phase allows
one generation request, up to 4,096 output tokens, a 120-second request timeout
and a 150-second phase deadline. Metadata lookup uses a separate GET. The
client disables retries and has no model fallback. A repair author uses medium
effort and the other fixtures use low effort.

The runtime delivers the guide and task packet before the model request.
The request asks for JSON object output and offers no tools. Nare checks the
complete response locally. Each citation must name the guide. The internal
`@phase-packet` entry contains the task and cannot be cited as a file.

### Choose a fictional repository

Both modes take `GLM_FIXTURE` from a fixed list of [built-in guides](../../scripts/bootstrap_fixtures.py).
Omitting it selects `orchard`. A path, URL or unknown name is rejected before
the gateway is opened. Each guide documents one offline workflow and a
separate version command.

| Fixture | Required result | Defect introduced for connected review |
| --- | --- | --- |
| `orchard` | Submit a job and verify the worker result | Display help |
| `reed` | Import sample rows into SQLite and compare the reloaded fields | Inspect the CSV header |
| `kiln` | Render a sample site and verify internal links | Lint template syntax |
| `lantern` | Build an index and verify a phrase query returns the expected document | Count documents |

```sh
make test-bootstrap-glm STAGE=checks GLM_FIXTURE=lantern
```

The check author gets the criterion and guide. The scorer requires the
documented argument list, a required unscoped check and the correct mapping.
For example, the search phrase must reach the tool as one argument. The
scoring keys stay local. In the **isolated** review and repair stages the
candidate only prints a version. A passing reviewer must request a revision and
name the affected check in `affected_ids`. Every ID in every finding must come
from `permitted_manifest_ids`. The repair fixture must supply the documented
verification command and preserve the rest of the candidate. On a
rejected answer the harness prints the hold code and available schema fields
or domain error codes. It saves no transcript.

## Connected GLM workflow

With the same private route and credential, run the offline handoff tests first.

```sh
make test-bootstrap STAGE=transport
make test-bootstrap-glm STAGE=workflow
```

By default the live workflow allows eight generation requests. Each of the seven stages
gets one request, then a fresh reviewer checks the repaired candidate. The
workflow stops at the first failure. It prints timing and token counts for
each successful step. All inputs are fictional and no command is executed.

To test the native correction path, opt in to one extra answer per phase.

```sh
make test-bootstrap-glm STAGE=workflow GLM_CORRECTIONS=1
```

This caps the workflow at 16 requests, with the same 150-second deadline per
phase. The model receives validation feedback in the same conversation. A
corrected answer must pass all the original checks. Earlier phases stay
intact, tools remain unavailable and transport retries stay disabled. The
individual stages always allow just one request.

### Compare review and repair deadlines

Use the same guide for both requests. The isolated review always receives the
same flawed candidate. A workflow builds its own candidate, so a second
workflow can change the review input.

```sh
make test-bootstrap-glm STAGE=review GLM_FIXTURE=orchard GLM_LONG_REVIEWS=0
make test-bootstrap-glm STAGE=review GLM_FIXTURE=orchard GLM_LONG_REVIEWS=1
make test-bootstrap-glm STAGE=repair GLM_FIXTURE=orchard GLM_LONG_REPAIRS=1
```

| Selected stage | HTTP timeout | Phase with one answer | Phase with a correction allowed |
| --- | ---: | ---: | ---: |
| Default (`0`) | 120 s | 150 s | 150 s |
| Extended (`1`) | 300 s | 330 s | 630 s |

The switches are independent and default to `0`. Set `GLM_LONG_REVIEWS=1`
for isolated review or both executable reviews in a workflow. Set
`GLM_LONG_REPAIRS=1` for the isolated or connected repair author.
Only `GLM_CORRECTIONS=1` in workflow mode permits a correction.
Its answer shares the phase deadline with the first answer. The extended
deadline leaves room for both requests plus 30 seconds of overhead.
Scope review, other stages, call counts, output limits, validation and daemon
settings stay unchanged.

When testing under variable load, alternate which limit goes first. The
harness prints each request's elapsed time and reported token counts, even
when validation rejects the reply. A read timeout means the client stopped
waiting. It tells you neither when generation began nor when it would have
finished. Compare successful requests that took over 120 seconds separately
from those that would have fit the original limit.

### Repeat a connected workflow

For a repeatability test, rotate through the guides three times. This invokes
12 independent workflows with up to 192 generation requests. The example
extends the deadlines for executable reviews and repairs. Omit either
switch to use its default. Record each
exit code, including early stops, and count corrections separately from
first-answer passes. This loop does not retry a failed workflow.

```sh
for round in 1 2 3; do
  for fixture in orchard reed kiln lantern; do
    printf 'Round %s, fixture %s\n' "$round" "$fixture"
    result=0
    make test-bootstrap-glm STAGE=workflow GLM_FIXTURE="$fixture" GLM_CORRECTIONS=1 \
      GLM_LONG_REVIEWS=1 GLM_LONG_REPAIRS=1 || result=$?
    printf 'Round %s, fixture %s, exit %s\n' "$round" "$fixture" "$result"
  done
done
```

Both reviewers must put positive evidence in `rationale` and reserve
`findings` for problems that block approval. Acceptance requires empty
findings and no open decisions. A scope decision of `source_gap` remains open.
The first executable review must request revision of the injected defect.
A request for revision at scope review or final review stops the workflow
even when corrections are enabled.

The executable reviewer compares the actual candidate command with the
operation required by the guide before choosing a verdict. A command that
appears only in the guide cannot prove what the candidate does. The reviewer
sees fictional examples of the same check before and after repair.
With one to four assigned finding IDs, the final reviewer sees a complete
example with a decision for each ID. Larger sets get the same guidance
without a partial example. The model must still judge every finding.

- Every entry in a finding's `affected_ids` must appear in
  `permitted_manifest_ids`. For a broken check, cite its manifest ID.
  Scope criteria and assigned findings have their own reference fields.
- Use criterion IDs for `outcome_evidence`. For each criterion,
  `approval_requirements.eligible_commands` groups positions with the same
  allowed command IDs. Position 1 covers usability. Positions 2 onward
  cover runtime needs in order. An image build needs an eligible builder.
  Each position needs its own exact excerpt and explanation even when a
  single command proves multiple outcomes. If no command proves an outcome,
  report the gap.
- Use assigned finding IDs for `decisions`. With no assigned findings, return
  an empty array. With no failed roots, omit `root_fixes` or use an empty object.

1. A scope author receives a complete fictional example. The response has two
   top-level fields, `finding_responses` and `scope`. Each item in
   `scope.criteria` carries its own `usability` and `runtime_needs`. Only a
   finding response can carry `affected_ids`. Independent review produces a
   bound scope contract. Its generated criterion ID follows the workflow
   through final review.
2. The harness binds a simulated version result to the proposed probe. The
   connected fixture requires exactly one availability check in the global
   manifest. The requirement and its check need distinct IDs. The requirement
   refers to the check through its `checks` array. A separate check author
   supplies and maps the workflow check. The global summary identifies
   simple help and version queries in `diagnostic_check_ids`. These can
   satisfy a tool availability or version requirement. A workflow needs an
   operation that exercises its runtime needs and verifies its result. The
   daemon's merge and manifest validators check the combined proposal.
3. After confirming the original workflow command, the harness replaces
   its `argv` with the defect listed above. The reviewer must request a revision and
   identify the affected check. The repair author sees the broken candidate,
   the actual findings, `required_finding_ids` and a `repair_target` naming
   the check and its editable field. The author must recover the command
   from the guide and preserve the check ID, environment, working directory,
   timeout, dependencies, required status, scope and mappings. Each assigned
   finding needs its own response naming the repaired check.
4. A new review must resolve the findings and cite command evidence for
   usability and every runtime need. The current coverage validator checks
   that the approval belongs to this repaired manifest.

This example uses both author roles so it exercises their handoff. A normal
bootstrap may use a single author for a small scope. Installation, service
health and consumer execution still need separate verification.

## Execute an isolated GLM installation or service plan

Use the same private GLM route and credential as above. Only
`test-bootstrap-glm-exec` starts containers. Each invocation gives GLM one
fictional guide and a fixed, reviewed criterion. The author uses low effort,
a limit of 4,096 output tokens, a 120-second request timeout and a 150-second
phase deadline. Set `GLM_CORRECTIONS=1` to allow one correction within that
deadline. Omit it to measure first answers alone.

Use a trusted local Linux image with Python 3.12+, pip and the runner's
dependencies. The default image is `coordinare-376-performer-base:local`.
Set `GLM_EXEC_IMAGE` to select a different local tag. The harness resolves
the tag to an immutable image ID, refuses images with declared volumes and
never pulls an image. Docker must support unprivileged user and mount
namespaces with the project's carrier seccomp profile.

```sh
make test-bootstrap STAGE=install
make test-bootstrap-glm-exec STAGE=install GLM_CORRECTIONS=1
make test-bootstrap STAGE=services
make test-bootstrap-glm-exec STAGE=services GLM_CORRECTIONS=1
```

The [execution harness](../../scripts/bootstrap_execution.py) checks the
manifest schema, criterion mapping, exact arguments, activation and command
context before running anything. It accepts only the documented fixture
operations. The [worker](../../scripts/fixtures/bootstrap/worker.py) runs
the checkout's environment runner in a fresh unprivileged container per
scenario. There are no host mounts, gateway credentials, external network
access or published ports. Each container has a 45-second limit.

* **Installation** uses Canopy. Pip installs a local wheel in an empty cache.
  A fresh checkout must load that module from the read-only cache and return
  the expected total. A wheel with a missing runtime module must install and
  then fail verification. A missing wheel must fail installation and block
  verification. No service is declared.
* **Services** uses Beacon. A foreground HTTP server binds a loopback port.
  The runner must initialize it, confirm stable health, write and retrieve
  a record, and stop it. A second server returns HTTP 503 and must block
  the functional check. Both processes must exit and both ports must close.
  There is no installation step.

The final JSON line includes the request count, manifest digest, image ID
and evidence for each scenario. A negative control has `runner_passed=false`
and `ok=true` only when the expected failure and follow-up behavior were
observed. The overall test fails on any mismatch or forced container cleanup.
These checks cover native execution on two small fixtures. They do not
exercise network downloads, a private runtime, an independent consumer
container or the full bootstrap workflow.

## Run installation, activation and service startup together

Use the same route and local image as the isolated stages. The offline
target combines their unit tests, including the activation tests, without
running duplicate tests.

```sh
make test-bootstrap STAGE=combined
make test-bootstrap-glm-exec STAGE=combined GLM_CORRECTIONS=1
```

The live target uses one fictional project, Harbor. GLM authors an entire
plan. Pip installs a local wheel into the cache. The second install declares
the first as its prerequisite and must import the package before creating
the [Harbor command](../../scripts/fixtures/bootstrap/harbor.py). The
service and its check run that command by name. Each invocation must find
the activated command via `PATH`, load the module via `PYTHONPATH` and see
a fresh checkout and a read-only cache. Only the disposable cache gets an
executable temporary mount for the fixed launcher. No external network
access is needed inside the containers.

The test runs a clean baseline and then changes one input at a time.

| Injected failure | Required behavior | Recovery |
| --- | --- | --- |
| Missing wheel | Pip fails. Provisioning, activation, service steps and verification are skipped. | Restore the wheel. |
| Missing runtime module | Pip succeeds. Provisioning fails on import. No service starts. | Replace the broken wheel. Pip must upgrade the cached files. |
| HTTP 503 | The service starts, fails health checks, skips verification and shuts down. | Restore availability and restart the service. |
| Wrong activation path | The launcher exists but cannot be found. Initialization and stop report errors. No server starts and verification is skipped. | Ask GLM to repair activation and execute the repair from an empty cache. |

The first three recoveries repeat the original plan in the same container
with its cache and scratch directory intact. The harness restores the faulty
input. The fourth uses a separate GLM repair conversation with the broken
plan, actual runner statuses and missing-path diagnostic. Only a complete
activation change is accepted. Applying the change must reproduce the
original manifest exactly. A fresh container then proves the repair.

A successful invocation runs nine installer attempts across six disposable
containers. Every healthy server must pass three readiness checks, store and
return the computed value, and exit with its port closed. The first three
failure records include a nested `recovery` result. The activation failure
and its clean `repaired` result are separate entries.

The model budget is one author request and one repair request. Enabling
`GLM_CORRECTIONS=1` allows at most one extra answer per phase. Each phase
retains its own 150-second deadline. The combined test supplies a fixed
scope and documented commands. It exercises the native runner on a local
fixture and leaves full repository discovery and deployment out of scope.

## Test autonomous dependency repair

Use the same local image and GLM route as the execution tests. Run the
offline checks first. Then select a single fictional fault for each live run.

```sh
make test-bootstrap STAGE=dependency-repair
make test-bootstrap-glm-dependency FAULT=path GLM_CORRECTIONS=1
make test-bootstrap-glm-dependency FAULT=target GLM_CORRECTIONS=1
make test-bootstrap-glm-dependency FAULT=runtime GLM_CORRECTIONS=1
make test-bootstrap-glm-dependency FAULT=chain GLM_CORRECTIONS=1
```

Each [dependency test](../../scripts/bootstrap_dependency_repair.py) starts
with a fixed manifest containing the incorrect pip command from its README.
The first execution must actually fail. The native runner captures the exit
code and command output, including errors from a later import when pip
itself succeeded.

| Fault | Incorrect installation instructions | First execution |
| --- | --- | --- |
| `path` | Install a wheel version absent from the local inventory | Pip cannot open the file |
| `target` | Install outside the activated Python directory | Provisioning cannot import the core package |
| `runtime` | Omit a required dependency with automatic resolution disabled | Provisioning cannot import the math package |
| `chain` | Combine all three mistakes | The missing file masks the import failures |

GLM receives the faulty guide, the current candidate, the actual local
wheel inventory, bounded execution feedback and prior attempt history.

The full candidate is evidence. For dependency repairs, the response
schema allows exactly one command in `manifest_delta.install` and requires
an empty `finding_responses` array alongside `manifest_delta`. Omit every
other manifest section, even when empty or unchanged. This restriction
applies to both the first answer and any correction.

When pip succeeds and a later command reports a Python import error, the
repair feedback can include `python_import_paths` beside the traceback.
It names the successful pip command, its `pip_target`, the failing
command's `PYTHONPATH` and whether the target is one of those directories.
A command's own `PYTHONPATH` takes precedence over activation. The
`target` case should show a mismatch. In the `runtime` case the paths
match and the traceback names the missing dependency. A missing wheel
alone provides no successful installation to compare.

The comparison uses explicit paths in the executed manifest. It does
not inspect the host environment or assume that `PYTHONPATH` describes
all of Python's import locations. Ambiguous targets, unresolved paths and
comparisons that would displace failure evidence are omitted.

The accepted change must preserve the command ID, flags through
`--target`, activation, dependent install, service, verification and all
other records. Only a fixture cache directory and local wheel arguments
can change. A safe partial repair runs and can expose another error. A
previously failed command cannot be repeated.

Every execution uses a fresh, network-isolated container and an empty cache.
The wheel hashes must stay identical throughout. Success requires a working
installation and command, stable health, an HTTP write and read with the
calculated value, and confirmed shutdown. The harness never replaces a
broken dependency between attempts.

There are at most three execution repairs after the initial failure.
`GLM_CORRECTIONS=1` permits one correction per repair before execution.
If GLM copies other manifest sections, the correction names the sections
to remove. The harness rejects the whole answer. If GLM repeats the
mistake, the workflow stops without running the proposed command.
The maximum is six generation requests per fault. The final JSON for a
completed run includes arguments, failure evidence, status and package
hashes. Review corrections separately from execution retries.

By default each repair has a 150-second phase deadline and a 120-second
request timeout. A timeout leaves the current plan unrepaired. To test
whether a longer wait helps, start a separate run with the same fault.

```sh
make test-bootstrap-glm-dependency FAULT=chain GLM_CORRECTIONS=1 GLM_LONG_REPAIRS=1
```

This raises the request timeout to 300 seconds and sets the phase limit
to 330 seconds for a single answer or 630 seconds with a correction.
The extended run starts from the original faulty command and has its
own result. Keep it separate from the default-deadline trials.

### Compare the two repair feedback formats

The dependency test includes path evidence by default. Set
`GLM_PATH_EVIDENCE=0` to use the earlier feedback format throughout one
workflow. GLM still sees the manifest, traceback, wheel inventory and prior
attempts. Only the extra `python_import_paths` comparison is omitted. The
final JSON records the selected mode as `path_evidence`. A value of `true`
means the comparison was enabled. A pip file error still has no comparison.
The switch applies only to this test harness.

Run the two formats back to back for each Harbor fault. This schedule runs
24 independent workflows. It reverses the order in the middle round so
each format goes first six times. Keep the same gateway, Nare version,
local image and request limits throughout.

```sh
for round in 1 2 3; do
  for fault in path target runtime chain; do
    case "$fault" in
      path|chain) first=0 ;;
      target|runtime) first=1 ;;
    esac
    if [ "$round" = 2 ]; then first=$((1 - first)); fi
    for mode in "$first" "$((1 - first))"; do
      printf 'Round %s, fault %s, path evidence %s\n' "$round" "$fault" "$mode"
      result=0
      make test-bootstrap-glm-dependency FAULT="$fault" GLM_PATH_EVIDENCE="$mode" \
        GLM_CORRECTIONS=1 GLM_LONG_REPAIRS=0 || result=$?
      printf 'Exit %s\n' "$result"
    done
  done
done
```

Count every scheduled workflow, including timeouts. Compare recoveries
within each pair. For response time and token comparisons, match requests
by the failed command, arguments, output and history. In a combined case
the first answer can change which failure appears next or fix everything
at once. Keep unmatched requests and corrections separate. Use the
obsolete wheel as a control for changes in load. Neither format adds path
evidence to that failure.

### Test dependency repair across repositories

For broader coverage, select one of the [dependency fixtures](../../scripts/bootstrap_dependency_fixtures.py)
with `GLM_FIXTURE`. Leave `FAULT` unset. These editions of Orchard, Reed,
Kiln and Lantern have their own faulty installation guides, local wheel
inventories, inputs and application checks. The original authoring-only
fixtures are unchanged.

| Repository | Failure to diagnose | Required functional result |
| --- | --- | --- |
| Orchard | The worker overrides the default Python import path | A worker processes three queued jobs and returns 9, 25 and 121 |
| Reed | Automatic dependency installation is off and a currency module is absent | Both CSV rows survive a SQLite round trip with exact signed cent values |
| Kiln | The installed renderer requires a different theme version | The rendered page uses the expected title and its help link resolves |
| Lantern | An obsolete wheel hides a missing tokenizer and an incorrect install directory | A phrase index returns only document 17 for “red fox” |

Use the same verified route and local Docker image as the other execution
tests. Each live command starts a new conversation. Run the following group
three times for 12 independent trials.

```sh
make test-bootstrap-glm-dependency GLM_FIXTURE=orchard GLM_CORRECTIONS=1
make test-bootstrap-glm-dependency GLM_FIXTURE=reed GLM_CORRECTIONS=1
make test-bootstrap-glm-dependency GLM_FIXTURE=kiln GLM_CORRECTIONS=1
make test-bootstrap-glm-dependency GLM_FIXTURE=lantern GLM_CORRECTIONS=1
```

The first command in each manifest copies the erroneous pip instructions
from that repository's guide. Only local wheel arguments and declared
cache destinations may change. Kiln uses pip's dependency resolver with
the package index disabled. The others use `--no-deps`. A failed install
blocks the application check. A successful install runs the application
from a fresh copy of the source, with the cache read-only. A Python import
failure here also goes back to the repair author. No service is required.

Each attempt records hashes of the guide, sample, check and all wheels.
Inputs must match across attempts, including intermediate failures.
The container checks the application's output against a fixed expected
result. GLM receives the faulty guide, available filenames, candidate,
failure evidence and execution history. The expected result stays with
the test driver.

## Interpreting results

The workflow reports the phase and answer number for each rejected answer,
including one that a later answer corrected. Schema errors and independent
evidence checks can appear together. Look for the code and field path.
For example, `review_unknown_manifest_id at assessment.findings.0.affected_ids`
means the first finding named an ID outside `permitted_manifest_ids`. The
reviewer receives up to 16 zero-based indices per finding and a count of
remaining invalid references. It can keep valid references while correcting
the others. The report omits the answer text and rejected values.

For the connected probe, `probe_command_count` means the plan needs exactly
one command. `probe_version_argv` points to arguments that differ from the
documented version query. `probe_citations` means the citation map must use
the command ID and cite only the guide's path. The author sees independent
mistakes together with any schema errors. With `GLM_CORRECTIONS=1`, it has
one chance to correct the whole probe. The harness binds a simulated result
only after the corrected plan passes the same exact checks. The isolated
probe still gets one request.

During connected manifest authoring, `expected_one_availability_check`
reports the wrong check count. `record_id_collision` identifies repeated
declarations by field path. The author sees both issues alongside schema
errors, such as an array where `env` needs an object. With
`GLM_CORRECTIONS=1`, the author can fix them all in one reply. If any remain,
the workflow stops before check authoring. The single-check limit applies
only to this connected fixture. The combined manifest still goes through
the usual admission checks.

During repair, `workflow_id_missing` locates a response
that omits the target check. An `unrelated_change` on a check field identifies
an altered setting. With corrections enabled, the author can fix either
mistake within the existing one-correction allowance. The full repaired
manifest must still equal the original, and a reviewer can still reject it.

* A failure at `shard_checks.checks.0.argv` distinguishes a repeated version
  query (`availability_only`), the fixture's defective alternative
  (`injected_defect`) and another command or argument error
  (`unexpected_command`). A wrong workflow command ends the run without
  revealing the answer or requesting a semantic retry.
* `review_verdict_conflict` flags an approval with a new or unresolved
  finding. If the concern is valid, keep it and revise the verdict.
* `review_ineligible_command` identifies an observation whose command cannot
  serve as evidence for that position. Correction feedback lists eligible
  IDs alongside other validation errors. When selecting a replacement,
  update the command ID, excerpt and explanation together. A JSON path uses a zero-based
  array index, so index 0 corresponds to position 1 in the review packet.
* For a private service, `client_settings` lists the connection variables
  explicitly named by a configured host reachability requirement. Use
  `activation.env` for settings that preparation, tests and workers share.
  A command can override them in its own `env`. Checks never inherit settings
  from prerequisites. Connect the application to the forwarded loopback
  address and `outer_port`. A successful probe inside the service leaves
  the application connection untested. If a preflight returns a status
  flag, make a refusal exit nonzero. An empty set of eligible client
  checks calls for a revision.
* `ruby_shell_quote` flags shell escaping that reached a Ruby program
  outside a string. Pass the program as an argument and bind SQL parameters.
  `unreachable_timeout_status` flags a straight-line script where `set -e`
  exits before the timeout handler. Capture the status in a conditional
  and verify the process became ready.
* `check_review` points reviewers to Ruby imports and container cleanup.
  Verify the actual entry point and account for anonymous volumes on exit.
  `shared_service_order` shows checks that call the same loopback port when
  one appears to reset it. The list follows prerequisite order across review
  groups. Each check gets a separate working copy, but services stay running.
  When two authors use the same literal loopback origin and share a service
  health check as their only external prerequisite, the merge can place a startup read before
  a separate control script ending in a reset POST. It preserves the commands,
  dependencies and each author's sequence. Conflicting orders stay as written.
  Inspect the reset handler and final order before relying on startup records.
  The hints alone cannot prove a failure.
* `review_unassigned_criterion` means `outcome_evidence` has a key outside
  `observation_counts`. Only criterion IDs belong there. Keep `root_fixes`,
  `rationale`, `verdict`, `sources` and `capability_unavailable` directly
  inside `assessment`. If one key is missing a run of characters from the
  only absent criterion ID, the correction gives its one-based position,
  the omitted characters and the exact ID. Check that the observations
  prove that criterion before resubmitting. Coordinare never moves evidence
  between keys.
* `review_excerpt_mismatch` means an eligible command was cited with a
  blank or inaccurate excerpt. Reconsider the verdict first. If no eligible
  command proves the required outcome, request revision. If the command
  does prove the outcome, join the stored `argv` with single spaces,
  then take an exact substring. For `["tool","query","red fox"]`, use
  `query red fox`. Shell quotes added around the phrase would fail. The
  comparison runs locally, even if another field fails schema validation.
  Diagnostics report the positions without including the command or rejected text.
* For approval, explain each observation and account for every failed root
  using a change listed under `root_changes`. A repair review compares the
  candidate with the manifest that failed, even when the author resumes
  from a newer draft. `repair_triage_stale` means the baseline digest differs
  from the failure record. If a root has no eligible changes, request revision
  and identify the unresolved failure. The correction can report up to
  eight command issues and eight root issues alongside schema errors.
  The final validator still checks the complete submission. If the evidence
  cannot support approval, request revision and identify the gap.
* If final review requests another revision, the fixture can report the
  category and affected record type of each new finding, up to four.
  It omits the reviewer's prose, record IDs and paths.
* `attempt_schema_limit` means the correction allowance ran out. The default
  allowance is zero. Check the detail after that code. An unclosed JSON
  object is a syntax error. Multiple documents or duplicate keys make the
  answer ambiguous. A missing field names a schema obligation.
  `review_citations_invalid` means the review cites an unavailable source.
  All of these responses fail the fixture.
* In a full bootstrap, native executable review targets 12 observations per
  batch. Each required criterion costs one usability observation plus one
  for each runtime need. A larger criterion stays together in its own batch.
  Batches follow source order and preserve the authors' check IDs. Even a
  single author's manifest can need several reviewers. A shared check is
  visible wherever it supplies evidence. Each affected author gets one
  decision on a retained finding, with the relevant checks and cited sources
  available to that reviewer. Every batch and the global review must accept.
  The response schema asks reviewers to write the verdict first, include
  each decision's status and finish with the evidence. The same instructions
  accompany syntax corrections. A duplicate key or unclosed string still
  requires a complete new answer within the existing correction allowance.
* In a full bootstrap, a reviewer may still need to inspect additional files.
  Such turns retain their tools. A structural correction uses the selected
  answer encoding. The repository validation script forwards
  `--structured-transport` to the OpenAI-compatible native runtime.
* The isolated `scope`, `author` and `repair` fixtures assign no review findings. Each
  answer must include `"finding_responses":[]` alongside `scope`, `manifest`
  or `manifest_delta` at the top level. A failed command alone creates no
  finding ID. In a full bootstrap, authors answer each assigned open finding
  once and cite the source files that support their response.
* For execution repairs, a valid record from a malformed draft must be resubmitted
  with the corrected answer. Rejected commands are never executed. A reviewer
  must connect each active failed root to a changed record and explain the link.
* Each required criterion needs an observation for usability followed by one
  for every runtime need. Evidence must quote an eligible command. Explicit
  image builds named with a Dockerfile or Containerfile require a recognizable
  build invocation. Indirect builds hidden in an opaque script can require an
  explicit build step. Review still has to judge what the command actually proves.
* A diagnostic trial can exercise a failed service after successful installs
  even when a missing activation directory blocks checks. A reused installation
  and a trial are diagnostic only. Readiness still requires a full clean install,
  verified provenance and an independent consumer pass.
