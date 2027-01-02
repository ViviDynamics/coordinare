# Amendment: install reuse across execution-repair generations

Status: approved by the maintainer on 2026-12-05 (issue 376). This narrows "A repaired generation must never mount or
reuse the failed generation" (repair-amendment.md) and "a fresh cache generation that reruns every install"
(repair-trial-amendment.md, ruling 4) for repair iterations only. What can become ready is unchanged.

## Why

In run dettmore-scope-012, each repair generation spent 40 to 50 minutes executing. About 40 of those minutes went to
rebuilding a container image (2,377 s) that passed every time and had nothing to do with the failure.

## Ruling

1. **Reuse.** In a repair generation, an install that passed in the previous generation is reused, not run, when:
   - its own command record and its whole depends_on closure (every record it depends on, transitively, by full
     record content) are unchanged;
   - the execution source tree digest, the runtime (guest base, carrier image, platform), the verifier image, the
     platform and the activation are the same.
2. **What still runs.** A changed or failed install runs again, together with everything that depends on it. Services
   and checks always run.
3. **Carried state.** The previous generation's last installer run keeps its cache directory and, for a private
   runtime, its guest disk (`carry.qcow2`, or the trial or installed disk it sealed, bound by a `CarryReceipt`). The
   reusing run boots that disk and runs the invalidated installs in that cache, mounted where its content was built.
   Restoring single installs' output is not possible: nothing records which files or images an install wrote.
4. **Never evidence.** A report that names reused installs is refused as acceptance evidence, and a passing reusing
   run seals no consumer receipt. Its failure is the generation's ordinary execution failure for repair, and the
   rejected evidence names the reused installs.
5. **Clean confirmation.** A generation whose reusing run passes gets one clean full run from its own never used,
   empty cache generation, then the clean consumer and the provenance freeze, exactly as a first generation does.
   Only that can make it ready; if it fails, that is an ordinary execution failure for repair.
6. **Unchanged.** A first generation, a resumed run and all gate evidence keep their semantics. Review rules, budgets,
   repair counters, security checks, cache link checks and the provenance freeze are unchanged; the link checks and
   the freeze only ever judge a cache built from nothing.

## Scope of this change

- Carrying and reuse are wired in the validation harness (`--no-install-reuse` turns them off). The daemon's
  performer installer path supplies no reuse plan and keeps no carried disk, so production repairs behave exactly as
  before until it is wired there.
- A carried guest disk the reusing installer boots is a verified, unchanged input; its allocation does not count
  against that installer's cache ceiling. Every other resource bound is unchanged.
