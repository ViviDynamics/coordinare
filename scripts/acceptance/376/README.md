# Issue 376 acceptance launchers

Copies of the attended acceptance launchers and operator tools, so they are tracked.
They run from the gitignored `.agents/state`, which holds every run directory and proof. Each
proof (`.agents/state/376-local-validation-<sha>.json`) pins the sha256 of the copy it was run
with, so the copies here are a record and are not run in place.

- `launch-nonrails.py`: nare and Dettmore (non-Rails lane). Example:
  `uv run python .agents/state/376-launch-nonrails.py nare nare-native-0NN --base sha256:<pin> --head <sha>`
- `launch-rails.py`: Monorepo (Rails lane). It still reads `353-snapshots` from a deleted checkout, and
  must be repointed before Monorepo can run.
- `route.json`: the shape of the model route the launchers read (no secret). The gateway address and the route
  name are placeholders here and live in the untracked `.agents/state/376-route.json`. The copies here take
  `--model` explicitly and read the gateway credential from the file `COORDINARE_GATEWAY_ENV_FILE` names, so no
  private route or checkout is named in a tracked file.
- `tools/`: `approval_watch.py` (waits for a probe or execution approval), `approve_probe.py` and
  `approve_exec.py` (identity-bound approvals after review), and `diff_gens.py` (diff two generations).

The base image pin, its rebuild recipe and its tar backup are recorded in the progress ledger.
