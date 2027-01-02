# Entry-point scope

Date: 2026-12-02
Status: approved by maintainer on 2026-12-02 (all slices); implementation follows in order

## Problem

A large, diverse microservice monorepo was the first large repository run through the model half (several
thousand files, dozens of CI jobs per pull request, several language stacks). The model-stages run held at the 8 hour attempt deadline while still
writing scope shards. It never reached consolidation, review or manifest authoring.

The large-monorepo model-stages run (GLM 5.3 Flash, no execution):

| Measure | Value |
| --- | --- |
| Calls | 1,642 (triage 120, shard authoring 1,522), about 90 s and 42k input tokens each |
| Shards | 24 planned, then follow-up rounds of 38, 46 and 16 (124 shard summaries) |
| Files read | 908 named or referenced files, 940 verification reads |
| Criteria proposed | 668 (Dettmore's accepted scope has 37) |

Even a finished scope would have failed: 668 is over the 512 criterion bound (`scope_size_limit`), and every later
phase (consolidation, shard review, merge review, revision, manifest authoring, executable review) scales with the
number of criteria.

Three causes, all generic rather than specific to that repository:

1. **Shared root files are restated by every shard.** Every shard agent receives the repository's small root files as
   shared context and is told to report every obligation "your shard or the spine establishes". 222 of the 668
   criteria cite only root files, restated by 32 different shards. The most repeated source set (AGENTS.md, Makefile,
   README.md) appears 25 times.
2. **Scope is driven by files, not by operations.** Triage names every file that could define the environment, each
   shard reports every obligation its files establish, and follow-up rounds chase every file a shard mentions, with no
   bound on rounds. For a monorepo that is most of the tree.
3. **The requested scope is fixed as the whole documented development and test environment.** For a large monorepo that
   includes hardware-specific lanes, other operating systems' installers, full-stack browser suites and image builds. The
   model has no anchor for what a developer or CI actually runs, so it treats all of it as obligations.

## Decision requested: what scope means

**Today:** any obligation that any environment-defining file in the repository establishes.

**Proposed:** the development and test operations the repository itself declares, and what those operations need.
Declared operations are CI jobs, task-runner targets, and the setup, build and test commands in its setup
documentation. A file matters when a declared operation reaches it.

What this keeps:

- Every declared operation is accounted for by name. It is either in scope (it maps to criteria) or excluded with a
  reason category: needs hardware or an operating system the runtime lacks, needs remote services or secrets,
  publishes or deploys, or is a scheduled maintenance job. Reviewers still adjudicate every exclusion, as today.
- Toolchain, dependency and service obligations stay, because declared operations need them.
- Reviewers still see unread areas and can require them read.

What this narrows:

- An obligation implied only by a file that no declared operation reaches (for example a compose file or script that
  nothing invokes and no setup document mentions) is no longer authored up front. It appears to reviewers as an unread
  area instead.

This is a narrowing of coverage, which is why it needs sign-off.

## Design

All of it stays stack agnostic: product code names no language, framework, package manager, CI system or service.
Entry points are recognized by the model from paths and contents, as triage already does.

### 1. Shared root files are authored once (independent, smallest slice)

- Shared root files become context only for shard agents. A shard criterion must cite at least one file of its own
  shard; a criterion citing only shared root files is refused with a correction naming the rule.
- One dedicated agent authors the obligations the shared root files establish on their own.

This alone would have removed about a third of the monorepo's criteria. It also helps nare and Dettmore and costs fewer calls on
every repository. It does not change what scope means, so it can ship before the rest.

### 2. Operation inventory

- Triage gains an `entry_point` verdict: a file that declares operations a person or CI runs (CI definitions, task
  runners, setup and test documentation, scripts documented as invoked directly).
- One agent per entry-point file lists its operations: an id, the exact source location, what it runs, and an in-scope
  or excluded decision with a reason category from the fixed list above.
- The inventory is recorded in the scope contract, so reviewers and the manifest author see the same list.

### 3. Operation-anchored authoring with bounded follow-up

- Authoring work is grouped by operation (or by operations sharing a toolchain), not by directory.
- Each in-scope operation must map to at least one criterion. Criteria stay at the existing granularity: a tool or
  service the environment provides, a dependency set that installs, or an operation with its observable result.
- Follow-up reads go only to files an operation's own commands reference, for at most two rounds. Anything left is
  recorded as unread for reviewers rather than chased further.

### 4. Review contract

- Coverage is judged against the operation inventory: every in-scope operation is mapped to criteria, and every
  exclusion has a valid reason.
- The requested scope value changes from `whole_documented_development_test_environment` to a new value for declared
  operations, and the scope policy version is bumped. Saved scopes under the old value still load for debug resumes,
  so the nare and Dettmore conformance sources keep working.

### Why this suits weak models

Each task becomes smaller and more structured: list the jobs in one file, decide each one with a reason from a fixed
list, then author criteria for a few operations. The model no longer has to judge from a 60 file shard which of
hundreds of possible obligations matter.

## Expected effect on the large monorepo

Rough count: dozens of workflow files, most of them release, deploy, scheduled or hardware lanes that would be
excluded by reason, plus the pull request jobs and task-runner targets, which overlap heavily. That suggests
roughly 60 to 120 criteria instead of 668, and a scope that finishes within one attempt. This is an estimate, not a
measurement.

## Delivery and validation

1. **Shared root files authored once.** Unit tests, plus a replay of the large-monorepo run's saved shard summaries counting the
   criteria the new rule refuses.
2. **Operation inventory and `entry_point` triage verdict.** Unit tests with fixture repositories of different stacks.
3. **Operation-anchored authoring and bounded follow-up.** Unit tests, including the two-round bound.
4. **Review contract, requested scope value and policy version.** Unit tests, and old saved scopes still load.
5. **Model-stage runs with GLM 5.3 Flash.** nare and Dettmore first, compared check by check against their known-good
   manifests (the planned scorecard), then the large monorepo.

Each slice follows the usual gate: related suites, exact-head preflight, push.

## Acceptance

- nare and Dettmore: the new scope still produces a manifest that covers every check in their known-good manifests.
- The large monorepo: scope accepted within one attempt, under the criterion bound, with every pull request CI job accounted for as
  in scope or excluded with a reason.
- A guard test confirms product code names no language, framework, package manager, CI system or service.

## Risks

- Narrower coverage is the point of the change. An operation a repository runs but never declares anywhere would be
  missed up front; reviewers are the backstop.
- The model must recognize entry points in repositories it has never seen. Triage already does a similar job from
  listings, and the reviewer checks the inventory.
- This does not address the large monorepo's runtime cost. It needs the emulated foreign-architecture guest, so its execution will be slow
  regardless.
