# Repository validation results

## Latest Monorepo source-review run: held on read budget, 2026-10-20

Coordinare `ea4f4c33825cae8f2f6b26dad8456fb881875c3c` tested the pinned Monorepo
commit `bc224a78db6f669d56863599d653f14e7605de0b` in a fresh isolated
pre-merge experiment. Required CI was still failed on an unrelated dashboard
request-latency assertion; this run did not qualify the PR for shipping.

The attempt held after **774.06 seconds** at `scope_review_preparation`, with
`attempt_read_limit`; it did not time out. All 23 model responses reported `stop`.
Four independent source reviews and four coverage revisions occurred. Six schema
repairs were consumed. The final proposed definition had 78 criteria, with 32
retained findings and 23 still open. No source-scope contract was accepted.
**No executable-manifest review, installer or clean consumer ran. Readiness remains
unproven.** The harness's legacy top-level independent-review count tracks executable
review only; the four source reviews are recorded in `diagnostics.scope_review_count`.

The initial author inspected 56 distinct files. Subsequent revisions retained the
same 56 inputs despite review objections identifying additional files to inspect.
The only later source-tool operation reread an existing file. Mandatory evidence
redelivery consumed 505 of 512 reads; the next eight-file batch could not fit the
remaining seven reads. The attempt still had 2,826 seconds left. Increasing time
alone cannot resolve this observed loop. The proposed
[source-investigation correction](source-investigation-amendment.md) has written-spec
and implementation-plan approval. Its generic request queue, author-only cache
and interruption recovery are implemented and independently reviewed. Deterministic
regressions cover unknown nested paths, incomplete evidence, exact listing pages,
missing cache, immutable origin identities and original finite budgets. The 56-file
cache regression performs 168 fetches instead of 224 while retaining two complete
fresh independent reviewer fetches. This correction has not yet been run against Monorepo.

The offline replay processes all 23 saved responses without executing commands or
inventing new inspection requests. It counts six source-assessment response proposals
and seven revision proposals, including schema-rejected proposals; the durable
journal records four admitted source reviews and zero executable reviews. The one
post-author source-read tool call selected an existing path, with no new file selected.
All six old assessment responses lack the newly required explicit request fields
and are rejected by the current source-review protocol. That protocol rejection
is not a simulated successful investigation or an Monorepo acceptance claim.

Profile: `claude-haiku-5-5`, high effort, authenticated local LiteLLM connection,
strict JSON schema, 65,536 output tokens, 2 MiB conversation ceiling, 3,600-second
attempt/request/phase/installer limits, 1,800-second private probe batch and 8/4/2
schema/coverage/execution allowances. The existing immutable optional VM base and
resource/isolation policy were retained. This separately labeled experiment does
not renew an earlier held attempt or replace historical baseline results.

Private evidence is under `.agents/state/353-org-validation/` in
`review-resolution-premerge-haiku55-monorepo60m-high64k/monorepo/`: `result.json`,
`environment-attempt.json`, all 23 response files and `investigation-audit.json`.
The separate image directory contains `cleanup-verified.json`. All four owned
Docker image/registry references and the owned source directory were confirmed
absent; the pinned checkout was unchanged. Broader repository runs remain stopped.

## Earlier Monorepo correction test: held before installation, 2026-10-18

Code `41fc772259e925a36c6a6613ee20ca56f5cf0ff2` was tested against the same
pinned Monorepo source with the approved low-effort model and 3,600-second profile.
The actual attempt terminated after 650.6 seconds with `attempt_schema_limit`,
not a timeout. Eight calls completed; the original two schema repairs and one
coverage revision were consumed. Complete-declaration recovery worked, and
independent review raised four blocking findings. The next declaration mapped
a required Rails requirement to an optional runtime check, which admission
correctly rejected. No installer or clean consumer ran; readiness is false.

The review still excused client-only coverage for documented service needs.
More protocol corrections have therefore not established reliable whole-project
coverage. The proposed [coverage-first amendment](coverage-first-amendment.md)
records the architectural correction and awaits written-spec approval; it is not
implemented or evidence of readiness. Raw evidence is retained under private
`complete-correction-monorepo60m-low/monorepo/`. The source snapshot is unchanged, and
owned image references, registry container and registry volume were independently
confirmed absent in `cleanup-verified.json`. The broader matrix remains stopped.

## Monorepo — execution passed; coverage acceptance invalidated, 2026-10-18

A subsequent independent source audit rejected the model's coverage judgment.
The successful execution below remains valid evidence for the declared commands,
but **does not establish readiness for the approved project environment**.
Docker-backed prerequisites were excluded because the consumer lacked a daemon;
required Node dependencies and promtool were omitted, and offline Go usability was
not demonstrated across every promised module. The approved fixed scope cannot be
reduced to match the available image. SC-004 remains unmet; do not merge this PR.

Validated code: `bc3ed3cdd7c639df630f48fcc18112b05bb8f513`.
Pinned repository: `ViviDynamics/monorepo` at
`bc224a78db6f669d56863599d653f14e7605de0b`.

The isolated bootstrap completed in 1,011.23 seconds. Independent coverage review
accepted the manifest after one coverage revision. Five required installation
actions passed. All six required checks passed both during installation and in a
fresh consumer: a Go build of control-plane, golangci-lint against finance-platform,
pinned ShellCheck execution, the monorepo-host Helm chart lint, Python tooling imports,
and Node/npm availability. These are the reviewed manifest's environment checks;
this result does not claim Monorepo's entire application or deployment test suite passed.

The consumer ran with networking disabled, no privileges, and the cache mounted
read-only. Installer and consumer evidence share this manifest digest:
`d9a0339fd946ecbc7aabdb736720236fd3ac89bb330ae5a8459ef0f035c01d98`.
Both bind the same pinned source, immutable image and `linux/aarch64` platform.
The execution source contains 6,616 tracked files, 77,426,246 bytes, with digest
`6ba372143332703eb4275ae39e01b166c30428960d94b636c1f74652bc4a042d`.
The original run froze provenance and recorded readiness. That readiness decision
is invalidated by the coverage audit above. Every declared required result has exit
code 0; omitted source obligations still prevent acceptance.

The optional Docker CLI installation and availability check failed. These failures
remain in the evidence. The manifest excluded daemon-backed lanes because the
consumer lacked a daemon. Independent review initially accepted that exclusion
incorrectly; the later audit rejects it. No Docker daemon or deployment readiness
is asserted.

The reviewer rejected an unpinned ShellCheck package installation. Discovery
replaced it with the exact upstream release and the reviewer resolved that finding.
A missing review decision status was then corrected using a 113-byte
`repair_proposal` response. Full assessment admission ran again; no required check
or failed execution was waived. The attempt used eight model calls, one schema
repair, one coverage revision and zero execution repairs, within the original caps.

Profile: `onprem/glm-5.3-flash`, low effort, 32,768 completion tokens, explicitly
selected `json_object` transport, and user-authorized 3,600-second test deadlines.
Production defaults are unchanged. Earlier failed baseline and experimental
results remain retained; this successful tuned profile does not replace them.
No language or framework recipes were added to Coordinare's core.

Private local evidence lives under
`.agents/state/353-org-validation/targeted-repair-monorepo60m-low/`: the accepted manifest
and assessment, installer output, clean evidence in `monorepo/result.json`, exact scope
inspection, and `cleanup-verified.json`. All owned containers, images, registry
volumes and source staging were independently confirmed absent after completion;
the pinned snapshot is unchanged. The live daemon and outer retry loop were not
exercised by this harness.

## Small sample — passed, 2026-10-18

The same product code and profile validated `ViviDynamics/conductor-e2e-sample` at
`64dbb0b613884a024691a8e3eb1724ea4a1fc787` in 263.24 seconds. Independent review
accepted the manifest. Its six required checks passed in both installer and clean
consumer: Python version assertion, pytest and Ruff availability, package import,
the actual Ruff lint command, and the actual pytest suite. No installation was
necessary because the base image supplied the tools. Provenance was frozen with
manifest digest `da3592892c525f723611907dfe897ee48aa2621c0b52a5f0df1fd01d5269ace6`.
The attempt used one schema repair and no coverage or execution revisions.

Owned resource absence and the unchanged snapshot were verified separately.
Private evidence is under
`.agents/state/353-org-validation/targeted-repair-sample60m-low/`. This establishes
the small-sample part of SC-004 for the explicitly labeled profile. Monorepo still lacks
complete coverage; neither the earlier baseline nor universal readiness is claimed.

## Remaining validation

The broader run was stopped when the Monorepo coverage audit invalidated its
prerequisite. Twenty-one repositories produced terminal results and six were not
started. Four terminal results recorded successful declared checks; they do not
substitute for the missing Monorepo acceptance or establish universal coverage. All 27
pinned source snapshots remain unchanged. Owned image, registry, volume and source
staging absence was independently verified after cancellation. Partial results
remain under the two `targeted-repair-matrix30m-low-*` profiles; cleanup proof is
`targeted-repair-matrix30m-shared-runtime/cleanup-verified.json`.

A Nare repair exposed a separate no-waiver defect: after `pytest -q` failed, the
model retained its required ID but added exclusions and a retry wrapper. Execution
approval was withheld. The correction preserves every required check and service
command definition after any project command executes, including unrun checks and
all earlier rejected generations. Only check timeout increases are allowed;
installation and activation remain repairable. Trusted preflight that stops every
command before execution can still correct a declaration. Pins are derived from
existing bounded rejected evidence and survive daemon snapshots and cached
acceptance. Fresh reviewers receive the prior manifests and per-command outcomes,
without output bodies, to assess whether installation or activation changes weaken
the source obligation. Exact command identity alone cannot prove semantic coverage.

The real Nare rewrite is rejected with `obligation_removed`; its original command
remains admissible against the same execution evidence. Relevant local tests pass:
716 passed, 14 existing platform skips. Strict type checking covers 339 modules;
lint and the existing debt ratchet pass without new suppressions or baseline edits.
The full regression suite will run in CI for the correction.

## Actual runtime limitation

Dependency caching, tool installation and ordinary subprocess services fit the
existing generic manifest. Full Monorepo coverage additionally requires a usable
container service. The existing Docker clean verifier has no daemon socket and
uses `--network none`; Kubernetes drops capabilities and prohibits privilege
escalation. A probe of the actual immutable base image under the Docker verifier's
network isolation confirmed `unshare -Ur true` fails with `Operation not permitted`.
A rootless nested-runtime recipe therefore has no demonstrated supported path on
this target. Installing another CLI or extending the timeout cannot supply that
kernel capability. No host socket, privileges, verification networking or narrowed
project scope have been introduced. An isolated runtime solution must be established
before another Monorepo readiness claim or a broader repository run.

A subsequent [private-runtime experiment](runtime-feasibility.md) proved that a
software-emulated guest can run a private Docker container and Compose workload
inside the existing isolation boundary. Its fresh offline consumer passed in
95.11 seconds with the guest base unchanged. This is feasibility evidence, not
Monorepo acceptance. A separately labeled `vm-tools-monorepo60m-high` run tested
normal agent-generated manifests with optional platform tools and high reasoning
effort. No prepared guest or edited manifest was supplied; all gates remained active.
That run held in review before installation after 1,261.65 seconds. A capability
flag contradiction was misreported as a citation error, so citation corrections
could not resolve it. The correction returns the actual trusted validation reason
and field, preserving objections and the original correction allowance. A regression
reproduces that failure and requires a subsequent independent resolution of the
retained coverage finding. Source navigation guidance also explicitly requires
following referenced development instructions and distinguishes missing tools from
unproven or impossible capabilities. A read-only replay tests the model's response
before another full Monorepo execution.

The subsequent `accurate-review-monorepo60m-high` profile held in review after 1,326.00
seconds, with no installation or clean execution. It read the referenced test
instructions and the reviewer retained four blocking findings: console coverage,
other omitted development lanes, a pinned linter version, and container-service
capability. One schema correction removed unsupported envelope fields. No coverage
revision was attempted: the capability flag incorrectly took precedence over the
reviewer's explicit `revise` verdict. The snapshot remained unchanged; owned image,
registry and volume absence were verified. Raw results are retained separately.

The control-flow correction gives `revise` the existing bounded coverage-repair
path, including capability objections. This implements the approved persistent
findings amendment's revision semantics. It does not accept the manifest or close
the capability finding. An indeterminate capability judgment still holds
immediately, trusted runtime-configuration failures remain terminal, and exhausted
coverage allowance still holds. A new independent reviewer must explicitly
adjudicate every retained finding before any installation is admitted.

Four failing-then-passing regressions cover independent capability resolution and
unchanged coverage limits of zero, one and two. Replaying the exact live assessment
with its 15 independently verified source hashes now reserves one coverage
revision and preserves all four open findings. This transition replay executes no
model or project commands and is not bootstrap acceptance evidence. Independent
review found no important issues and passed 78 focused regressions.

Preflight guidance now asks for bounded discovery of available command names as
well as expected prerequisites, so unfamiliar execution mechanisms can be found
without a built-in platform or technology catalog. An inventory remains a hint,
not service-usability evidence. The existing two-batch, command, output and time
bounds are unchanged. A read-only inventory of the retained diagnostic image
returned 817 names in 7,842 bytes, including its software-guest executable; this
is not a probe result or readiness proof for a new Monorepo attempt.

The subsequent full-diff adversarial review found a Kubernetes restart-cleanup
bound mismatch: source transport admits up to 257 Secrets, but the orphan sweep
skipped Pods above 64. A failing regression used a validated 32 MiB binary source
bundle that the real builder split into 66 Secrets. The sweep limit now derives
from the shared transport limits, including metadata and legacy evidence. The
ownership checks still run before Pod or source deletion. Tests also exercise 257
owned Secrets, a foreign UID at the final Secret, and an over-bound annotation that
must perform no Secret reads. All 44 focused source/lifecycle tests passed; the
reviewer independently verified the correction. These are unit/API-double results,
not a live Kubernetes bootstrap claim. The active Docker Monorepo run continues unchanged.


## Candidate disclaimers cannot redefine requested coverage

The `repairable-capability-monorepo60m-high` profile at `14c58d09` reached pipeline
acceptance after 1,581.11 seconds, nine completed calls, two schema corrections
and one coverage revision. Its exact manifest digest was
`40e7d1edf4a71f3b8a1db262b4aeda8bcace1b1cc51a78169f9f0711269d9d0a`.
A separate source-first independent agent audit rejected that final artifact.
Only three Go test checks had been added; installation and activation were
unchanged and services remained empty. The candidate explicitly disclaimed
service-backed readiness, and the pipeline reviewer treated that disclaimer as
permission to omit part of the requested environment. It was not permission.
The full environment still lacked required service operation and other documented
dependency, version and usability coverage. Raw acceptance is retained alongside
explicit coverage invalidation; no execution approval was issued.

The correction makes scope ownership explicit in trusted discovery/review context:
the whole documented development/test environment has no operator-authorized
exclusions. Candidate descriptions and disclaimers cannot change that scope.
Missing required capabilities remain blocking findings, and resolving known
findings does not replace a fresh omissions review. Optional and deployment-only
activities still require repository-based applicability judgments. This is the
approved persistent-findings amendment's existing scope rule, not a new ecosystem
catalog, execution permission or automatic scope selector.

A fresh read-only replay against the exact rejected candidate, same pinned sources
and same GLM model now rejects the CLI-only disclaimer and identifies additional
omitted project areas. After two existing schema corrections, that replay produced a valid `revise`
assessment with four blocking findings. It is not bootstrap success.
The replay and all historical artifacts remain separate from executable validation.
No project commands or approvals are produced by this diagnostic.

All 57 focused discovery/findings/preflight regressions passed. An independent
adversarial review of the correction passed 93 focused tests and found no critical
or important issues. Monorepo acceptance and the remaining repository runs are still
outstanding; broader repository execution remains paused.


## Actionable feedback for bounded proposal corrections

The live `trusted-scope-monorepo60m-high` comparison produced a broader candidate
with 19 requirements, 13 installation actions and 22 checks, but no services.
It explicitly retained a required service-runtime gap. The candidate first failed
structural admission because clean checks depended on install-only commands;
coverage review had not started. Its next response attempted 22 field corrections,
exceeding the existing limit of 16 correction records. The guard rejected that
response correctly, but returned unrelated duplicate-JSON/assessment guidance.
Both schema correction slots were consumed before the next response.

Invalid correction feedback now reports the trusted record and path-depth bounds,
and identifies an overfull `changes` array. Instructions explain how one complete
replacement of a common existing parent array can correct more fields while
preserving every unrelated record and obligation. The limit remains 16 records
and depth eight; replacements still undergo atomic full admission, required-ID
and execution-obligation preservation, and independent coverage review. There is
no partial-patch admission or additional repair allowance.

A failing-then-passing regression reproduces 22 required check definitions with
install-only dependencies, an overfull correction, and a valid common-array
replacement through fresh review. It verifies all required checks and command
definitions survive and exactly both original schema corrections are consumed.
All 59 focused patch/discovery/preflight tests passed; strict typechecking passed
for 339 source files. Independent adversarial review passed 95 focused cases and
found no critical or important issues. These are protocol tests, not an Monorepo
installation or clean-consumer result.

The high-effort run ended after 2,788.21 seconds with `attempt_schema_limit`,
811.87 seconds remaining, seven completed calls, two schema corrections and no
coverage or execution revisions. Its final response corrected only 16 of the 22
checks, leaving six invalid dependencies. Coverage review, installation and clean
verification never ran. An upstream HTTP 500 was retried by the existing bounded
client before that final response. The source snapshot remained unchanged; owned
image, registry and volume absence were verified. No restart or new feedback was
injected into that attempt.

The exact low-effort, read-only correction replay independently verified 24 source
hashes but held on malformed nested replacement JSON. Allowing a complete
corrected declaration was already supported by the local phase parser; however,
the instructions prohibited it and structured repair schemas exposed only patch
and source actions. Independent review reproduced that schema mismatch before
push. A second permissive-fallback replay still produced a malformed patch.
Neither diagnostic executed project commands, issued approvals or established
coverage; their failed raw replies remain separate from executable validation.

For an overfull patch, trusted feedback now asks explicitly for the complete
corrected declaration rather than another partial patch. General repair guidance
permits the same existing declaration format for large nested replacements, and
manifest instructions include the required `finding_responses` field. Both native
function and strict-wire repair schemas now retain the current phase's complete
declaration alongside bounded patches. No new response type, provider downgrade,
execution permission or repair allowance is introduced.

The transport regression failed for both manifest and assessment repair schemas
before the fix. It now verifies full-declaration schema admission, native function
publication and roundtrip, strict-wire roundtrip, mixed-response rejection and
continued rejection of 17-record patches. Both common-array and full-declaration
recovery preserve all 22 required synthetic checks and consume exactly the two
original schema corrections. All 123 focused protocol/obligation tests passed,
and independent adversarial review confirmed the transport finding resolved with
no further important findings.

The final bounded, read-only low-effort replay passed structural admission after
the explicit complete-declaration request. It independently verified 24 source
hashes, preserved all 22 checks (21 required and one already optional), retained
every command field except the invalid install-only dependencies, and consumed
exactly both original schema corrections. Only one new live correction response
was requested after replaying the two saved replies. No coverage review, project
command or approval ran. The candidate's service-runtime omission remains;
structural correction does not establish environment readiness.

A fresh full Monorepo run will test the corrected pipeline with the same model, the
approved low effort and 60-minute budget, optional platform tools and unchanged
repair caps. This varies both the corrected implementation and effort relative
to the retained high-effort result, so it cannot isolate an effort-only effect.
Broader repository runs remain paused and Monorepo readiness is unproven.


### Explicit source-investigation run — 2026-10-20

Fresh profile `source-investigation-haiku55-monorepo60m-high64k` on Coordinare
`3d528600ec1f0b292904146d83fc07d16d0593a2`, same pinned Monorepo, Haiku 5.5 high,
65,536 output tokens, 2 MiB conversation and original 3,600-second/512-read/8/4/2
budgets, held after 350.99 seconds at `scope_revision` with
`attempt_schema_limit`. It completed all ten independently requested source
investigations before revision, used 107 reads and one coverage revision, and
exhausted eight schema repairs. One independent source review ran; no executable
review, installer or clean consumer ran. All four owned image/registry references
and the owned source directory were confirmed absent; the snapshot was unchanged.

The revision repeatedly omitted requested-file citations or cited a directory.
Repair feedback identified only a generic code and location, withholding the
missing file/finding relationship and exact invalid citation field. The scoped
correction returns all missing requested-file citations and response reference
errors together, retains the proposed revision, and states the citation rule in
the revision instructions. Invalid source indices use bounded compact ranges so
feedback cannot grow one repeated instruction per invalid path. Counts explicitly
report omitted ranges; every invalid entry still rejects admission. Synthetic
regressions cover mixed errors and 3,500 consecutive or separated invalid entries.
This correction requires fresh verification and a fresh Monorepo attempt; the held
attempt is terminal and provides no runtime acceptance.


### Actionable-citation comparison and aggregate-read accounting — 2026-10-20

Fresh `actionable-citations-haiku55-monorepo60m-high64k` on Coordinare `36c95ff9`
held after 1,010.87 seconds at `scope_review_preparation` with
`attempt_read_limit`. It retained the same pinned Monorepo, provider, image/runtime,
2 MiB context, 3,600-second limits and original 512-read/8-schema/4-coverage/2-execution
allowances. It completed four independent source reviews and eleven requested
investigations. The final journal records 512 reads, eight schema repairs and
four coverage revisions, with two source findings still open. No source contract,
executable review, installer or clean consumer passed. Owned source and all four
image/registry references were confirmed absent; the pinned snapshot was unchanged.

At 476 reads the candidate retained 105 source inputs, leaving 36 reads. Even
acceptance at that point could not fit the construction phase's mandatory complete
105-file fetch, followed by a separate independent executable review. The next
source-review preparation actually exhausted the allowance. Extra elapsed time
would not repair that bound. The run also spent six corrections on criterion
citations: its first-error-only feedback lacked explicit inspection guidance.
The follow-up aggregates unread criterion citations with bounded indices and
requires file inspection before resubmission; source and citation admission remain
unchanged.

The validation CLI now exposes the existing product setting as
`--max-total-reads` (default 512, existing valid range 1–8,192), records it in
`profile.json`, and forwards it to the actual attempt. Invalid CLI values fail
before profile, image or model activity. This changes no product default or
existing attempt budget. The next separate labelled Monorepo experiment will use
2,048 reads, retaining the same model, time/context limits, repair caps and
mandatory independent reviews/checks. It is a changed-budget experiment, not
proof that the original 512-read profile passed, and it cannot resume or renew
the terminal attempt. Dettmore remains next after genuine Monorepo acceptance.


### 2,048-read comparison and measured context capacity — 2026-10-20

Fresh `criterion-citations-reads2048-haiku55-monorepo60m-high64k` on `bacb89cc`
held after 992.96 seconds at `scope_revision` with
`scope_revision_context_limit`. It used 328/2,048 reads, four schema repairs
and three coverage revisions. Three independent source reviews occurred;
twelve findings remained open in the 60-criterion scope. All twenty requested
investigations completed. No source contract, executable review, installer or
clean consumer passed. Owned source and all four image/registry references were
confirmed absent, and the snapshot was unchanged. The larger read allowance
removed the previous read-budget bottleneck but did not establish coverage.

The last completed conversation contained 2,010,747 serialized bytes. A pinned
source-only audit reconstructed every one of its 97 final inspected inputs and
verified the hashes. Even after deduplicating file payloads, complete evidence
needed 2,078,237 bytes; retaining the attempted revision and correction errors
needed 2,104,830 bytes, above the 2,097,152-byte cap. History removal alone cannot
fit that complete state within the selected limit.

A separately labelled `source-context4mib-one-call-diagnostic` sent the exact
blocked continuation under a 4 MiB software byte cap, with one new model call
and a 600-second limit. It used 868,735 input tokens and 45,544 output tokens,
returned `stop` without an API error, and left the snapshot unchanged. The
LiteLLM route advertises a one-million-token input limit; raising the byte cap
does not increase that provider capacity. This diagnostic used frozen prior
judgments only as input: it ran no independent review, project command, installer
or consumer, did not resume the terminal attempt, and grants no acceptance.

The returned proposal was rejected because reassessment zero targeted an already
required criterion; its other two reassessment targets were valid. The follow-up
keeps core rejection authoritative and reports every invalid target's exact
operation index and reason (required, unknown or duplicate), with valid retained
reassessment IDs supplied once. It preserves valid operations and never admits
required-criterion edits. Offline validation of the exact diagnostic proposal
confirms that precise rejection without another model call.

The next fresh experiment will retain 2,048 reads, Haiku 5.5 high, 65,536 output
tokens, 3,600 seconds and original repair/runtime controls, changing the software
conversation byte ceiling from 2 MiB to 4 MiB. It remains a separately labelled
capacity experiment; provider capacity, independent coverage and every required
clean-environment check still apply. A larger context cannot waive open findings.

### 4 MiB comparison and citation schema mismatch: 2026-10-20

Fresh `context4mib-reads2048-haiku55-monorepo60m-high64k` on `8122b741`
held after 634.4 seconds at `scope_revision / attempt_schema_limit`.
It completed thirty model calls, four independent source reviews and 341 of
2,048 permitted reads. Its 58-criterion scope retained nine open findings.
Eight schema repairs and four coverage revisions were spent. No source
contract, executable coverage review, installer or clean consumer was accepted.
All four owned image/registry references and the execution source directory are
confirmed absent; the pinned snapshot remained unchanged.

The final four rejected proposals all returned an empty citation list for
finding F0003. Direct validation reproduced the nonempty/unique citation
rejection, but the supplied JSON schema declared only an unconstrained array,
and repair feedback reduced the error to `invalid_contract_value`. The correction
exposes the existing minimum citation count in the schema and returns fixed,
safe guidance for empty or duplicate citation lists. A regression exercises a
single correction while preserving proposed scope additions. Offline replay of
the exact final proposal remains rejected with precise nonempty-citation
feedback and makes no new model call or project execution.

There is also a separate semantic review problem. The third reviewer described
F0006's required obligation and success condition as present but kept it open
until a clean runtime run passed; F0003 deferred resolution until scope acceptance
itself. Those are circular source-review decisions. Other findings concern
genuinely unread source or missing explicit obligations. This diagnostic does
not resolve any finding, grant source acceptance or waive runtime proof. The
citation correction alone does not establish that those semantic problems are
fixed. Monorepo acceptance and subsequent Dettmore validation remain pending.

## Only commands that ran are fixed after execution, 2026-11-02

Dettmore e2e-46 (unattended) held at `attempt_coverage_limit` after 8 coverage
revisions with only 1 of 4 execution repairs used. Every review reply validated;
the reviewer kept answering revise for a real defect no repair could fix. Ruby
failed to install, so all 15 required c01 checks stayed `not_run`, yet the
2026-10-18 rule pinned every required check once any project command executed,
including unrun ones. Those checks export `DATABASE_PORT=5432`, while the pg17
service, which did run and is therefore pinned, publishes 5439.

Ruling (Jason, 2026-11-02): a command is fixed only if it executed (an exit code
or a nonzero duration). A required service's lifecycle stays fixed once any of
its commands executed. The Nare case is unchanged: a check that ran and failed
keeps its definition, so exclusions and retry wrappers are still rejected. A
check that never ran may be corrected but not dropped (the obligation ledger
and criterion coverage still bind it), and the independent review judges the
change like any unexecuted check.

## Dettmore e2e-47 and the review's execution evidence, 2026-11-03

e2e-47 (unattended, `51d16270`) was the first run in which every generation's
repair was accepted and executed. Each repair fixed real failures (an invalid
downloaded package, then a missing libreadline8). It held as `installer_failed`
after its third execution, with one configured execution repair unused.

Two corrections follow. The repair reviewer saw only install ids and per-command
statuses, so neither the daemon nor a Pi review spike (#375) could tell that a
failed install-ruby step was resubmitted unchanged: part reviewers now see the
candidate's install commands, and the execution history carries each failed
command's output, bounded exactly as the repair's authors receive it and still
marked untrusted. Install text is left out of a part's standing, so an install
repair still re-reviews only the global part. Second, the execution history held
three rejected executions while the repair budget allows four repairs: the bound
is now the first execution plus one per repair (5), the history byte bound scales
with it, and the validation harness runs as many generations as that budget allows.

## Dettmore e2e-48: a private probe guest timed out, 2026-11-03

e2e-48 (`e8043e75`) executed generation 0, then held at `probe_observation_incomplete`
in generation 1's probe batch after 2 hours: `probe-node-toolchain: private probe
guest unavailable: TimeoutError`. Each private probe boots its own emulated guest
inside one 120 second window for boot and command; the batch's five probes took
about 2.4 minutes each, and one boot ran out of time before observing anything.
That machinery failure alone is now retried once in a fresh guest within the
batch's own 30 minute allowance. A second timeout, or any other failure, still
holds the attempt, and no observation is ever invented.

## Dettmore e2e-49: the journal's generation bound, 2026-11-03

e2e-49 (`dce0a988`) accepted and executed three generations; the third failed only
on a gem native extension that could not find the OpenSSL headers (Ruby itself
installed). Preparing the fourth generation then held with `environment repair
journal is invalid`: the e8043e75 change raised the rejected-history bound to the
repair budget but left the journal's `generation` field capped at 2. The field is
now bounded by the execution repair limit, and a regression walks one journal
through every generation of the full budget, across snapshot roundtrips.

## Dettmore e2e-50: probe guests outran their window, 2026-11-03

e2e-50 (`e15eace0`) executed two generations (remaining failures: no prebuilt
Ruby 3.4.2 arm64 archive, and a missing activation path), then held in
generation 2's probe batch: three private guests and their retries each ran out
of the 120 second boot-and-command window at about 2.7 minutes. No probe guest
or container from an earlier generation was left running; the host was loaded
by unrelated work. Ruling (Jason, 2026-11-03): the window is widened to 300
seconds. The batch's 30 minute allowance still bounds the whole batch.

## Dettmore e2e-51: the attempt deadline, and reviewers asking for fixed commands, 2026-11-04

e2e-51 (`a791b306`) is the furthest run so far: three generations reviewed,
accepted and executed (generations 1 and 2 in about 15 minutes each), and no
probe guest timed out. It held at `attempt_deadline` (6 hours) while reviewing
generation 3, after 34 review calls. Generation 0 took about 2.5 hours, mostly
the scope review every run repeats.

Generation 3's review churned on a deadlock of the e2e-46 kind: the maxio mock's
health failed in every execution because `svc-maxio-start` runs it without
bundler, and since that start command ran, it is fixed. Reviewers, never told
which commands are fixed, kept asking for that command to change; an activation
repair (such as `RUBYOPT=-rbundler/setup`) was never proposed. Ruling (Jason,
2026-11-04): reviewers now receive `fixed_ids` and are told a finding about a
fixed command must ask for an installation, activation or other service or check
change. Separately, ruby-build kept the real failure in its build log for two
generations: a failed command whose output names a `/tmp/*.log` build log now
gets that log's redacted tail, within the same output bound.

## Dettmore e2e-52: decisions dropped between review corrections, 2026-11-04

e2e-52 (`9c1482c9`) held in generation 0 at `attempt_schema_limit` (2.6 hours,
148 calls) before any installation. Its reviewers' first replies kept omitting
the status of some finding decisions; each correction restored the named ones and
dropped others (1, 5, 1, 7, 1, 6 errors), 39 such corrections in one generation.
The same pattern appeared in e2e-46; e2e-49 to e2e-51 got through by chance.
Ruling (Jason, 2026-11-04): within one review conversation, a decision already
given for a finding is kept; a later reply that drops it, or its status, gets it
back, so a correction redoes only what it names. The validator still judges the
merged reply.

## Dettmore e2e-53: two groups wrote the same check, 2026-11-04

e2e-53 (`452d65eb`) held in generation 0 at `executable_merge_invalid` after 68
minutes: c00 and c01 each wrote `bundle exec rspec`, only c01's after
`c01-db-seed-reference`. Promotion to a shared global check was refused (a global
check may not depend on a group's check), neither group may name the other's,
and all three merge rounds rejected the pair. Ruling (Jason, 2026-11-04): two
different groups' identical checks whose prerequisites differ both stand, since
they run against different prior state. Copies within one group, copies with
equal prerequisites, and group copies of a global check are still one obligation.
