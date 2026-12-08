# Troubleshooting & Error Codes

This guide maps common `agent-harness` v2.0 error codes, exit codes, and operational issues to their exact root causes and deterministic fixes.

---

## Exit Codes Quick Reference

| Exit Code | Meaning | Typical Commands |
| :---: | :--- | :--- |
| `0` | Success (or advisory-only warning) | All commands |
| `1` | Verification failed, audit error finding, or general error | `verify`, `audit`, `conformance grade/run` |
| `2` | Conflict, unmet dependency, policy violation, or capability/budget gate rejection | `claim`, `next`, `dispatch-prompt`, `deliver` |
| `3` | Hard completion gate rejected (missing, forged, or stale receipt; out-of-bounds edit) | `complete`, `deliver`, `merge` |
| `4` | Anti-stall stop (iteration cap, timeout, or repeated `--error-sig` loop) | `heartbeat` |

---

## Common Error Scenarios & Fixes

### 1. Stale or Expired Lease (`Lease conflict` / `Task cannot be claimed`)

**Symptoms:**
- `claim` exits `2` reporting `Task <ID> cannot be claimed (current status: in_progress)` or `Lease conflict`, even though no worker is actively running.

**Cause:**
- A previous worker crashed, lost network connectivity, or ran a long command without sending keepalive heartbeats before `heartbeat_ttl_sec` expired.

**Fix:**
1. Preview and reclaim expired leases from the orchestrator:
   ```bash
   agent-harness reap-stale --dry-run
   agent-harness reap-stale
   ```
2. For future long-running commands, wrap them with automatic background heartbeats:
   ```bash
   agent-harness exec <ID> --agent <AGENT> --interval 60 --cwd .worktrees/<ID> -- <command>
   ```
3. During long reads/waits, send keepalive heartbeats **without** `--iteration` so you do not exhaust `max_iterations`.

---

### 2. `CWD_LOCKED` (Verification Refused Outside Worktree)

**Symptoms:**
- `agent-harness verify <ID> --agent <AGENT>` fails with `CWD_LOCKED` or reports that the working directory is outside `.worktrees/<ID>`.

**Cause:**
- `verify` enforces a strict CWD lock so an agent cannot pass tests against the clean main checkout while leaving broken code in its assigned task worktree.

**Fix:**
- Run `verify` inside the task worktree, or explicitly pass `--cwd .worktrees/<ID>`:
  ```bash
  agent-harness --root /path/to/repo verify <ID> --agent <AGENT> --cwd /path/to/repo/.worktrees/<ID>
  ```

---

### 3. `CAPABILITY_INSUFFICIENT` (Exit `2`)

**Symptoms:**
- `next` places a task in `blocked_by_capability`, or `dispatch-prompt` / `claim` exits `2` with `CAPABILITY_INSUFFICIENT`.

**Cause:**
- The live session (or registered `RuntimeMenu`) cannot reach the task's effective capability level (`L1`–`L5`, including any retry escalation bump). For example, attempting an `L4` task from an `economy:high` session (`max_level = L2`).

**Fix:**
1. Register your runtime's full selector menu if you have stronger subagent tiers available:
   ```bash
   agent-harness session register-menu --runtime <RUNTIME> \
     --session-model <model> --session-class standard --session-effort medium \
     --can-override-effort \
     --selector fast:economy:low --selector std:standard --selector deep:frontier:high
   ```
2. Or switch to a stronger session (`--session <model>:high`) / update `top_tier_class: "standard"` in `.harness/local.json` if `frontier` is unavailable on your plan.
3. Inspect what the router sees with `agent-harness session show-menu --runtime <RUNTIME> --json`.

---

### 4. `COST_CEILING_EXCEEDED` (Exit `2`)

**Symptoms:**
- `next`, `dispatch-prompt`, or `claim` exits `2` with `COST_CEILING_EXCEEDED`.

**Cause:**
- The cheapest available selector/effort pair that meets the task's capability level exceeds the level's cost ceiling (or uses `frontier` under `budget_profile: "budget"`). This protects against burning frontier tokens on trivial `L1`/`L2` tasks.

**Fix:**
1. Register an `economy` or `standard` selector via `agent-harness session register-menu` so trivial tasks route to cheaper tiers automatically.
2. Adjust the project or local budget profile (`budget` | `balanced` | `quality`) via `HARNESS_BUDGET_PROFILE=balanced`, `.harness/local.json`, or `<harness_home>/config.json`.
3. For a deliberate one-off override, pass `--allow-overcost` (or `HARNESS_ALLOW_OVERCOST=1`).

---

### 5. `SESSION_DRIFT_DETECTED` / `GRANT_EXPIRED` / `INHERIT_UNVERIFIED` (Exit `2`)

**Symptoms:**
- `claim --grant <grant_id>` exits `2` with `SESSION_DRIFT_DETECTED`, `GRANT_EXPIRED`, or `INHERIT_UNVERIFIED`.

**Cause:**
- `SESSION_DRIFT_DETECTED`: the live session's model, effort, or transcript backend model changed after `next` / `dispatch-prompt` issued the grant.
- `GRANT_EXPIRED`: more than `grant.default_ttl_sec` (default `120s`) elapsed between dispatch and `claim`.
- `INHERIT_UNVERIFIED`: a dispatch attempted to use `inherit` without known parent session model and effort.

**Fix:**
- Re-run `agent-harness next --runtime <RUNTIME> --json` or `agent-harness dispatch-prompt <ID> --runtime <RUNTIME>` to mint a fresh grant matching the current live session, or register your live session via `session register-menu` / `--session <model>:<effort>`.

---

### 6. `CROSS_REPO_REF_DRIFT`

**Symptoms:**
- `workspace audit` or `ref resolve` reports `CROSS_REPO_REF_DRIFT`.

**Cause:**
- A task depends on a versioned cross-repo reference (`<repo>@<ref>:<path>`) whose target ref (for example `api-repo@main`) has moved to a newer commit SHA since the snapshot or task was bound.

**Fix:**
1. Inspect the latest contract safely via `git show`:
   ```bash
   agent-harness ref resolve api-repo@main:contracts/schema.json --materialize --json
   ```
2. Update the consuming task against the new contract SHA, re-verify, and re-run `agent-harness workspace audit`.
3. To pin a contract immutably, reference an explicit Git tag or commit SHA (`api-repo@v2.1.0:contracts/schema.json`).

---

### 7. Pre-Commit Hook Conflicts (Husky, Lefthook, `pre-commit`)

**Symptoms:**
- Existing Husky (`.husky/`), Lefthook, or Python `pre-commit` hooks stopped firing, or `doctor` warns about hook conflicts.

**Cause:**
- Overwriting `git config core.hooksPath` replaces an existing hook manager.

**Fix:**
1. Always bootstrap/setup with the default `--respect-existing-hooks` (enabled by default in v2.0). `agent-harness` chains existing hooks (`pre-commit.pre-harness` or appends a guarded call into `.husky/pre-commit`) instead of clobbering `core.hooksPath`.
2. If `core.hooksPath` was previously overwritten, restore your team's hook path and re-run `agent-harness bootstrap --respect-existing-hooks` or `agent-harness doctor --json` to verify chaining.
3. For an urgent hotfix commit on `main`, bypass once with `HARNESS_ALLOW_DIRECT_COMMIT=1 git commit ...`, then retroactively register the task and add an exemption in `governance.json` in the same session.

---

### 8. Stealth Mode Leak Remediation (`in-repo-untracked` / `external-home`)

**Symptoms:**
- `agent-harness doctor` or `git status` shows `.harness/`, `.worktrees/`, `.agents/`, `.claude/`, modified `AGENTS.md`, or `Harness-*` trailers in a stealth repository.

**Cause:**
- A manual `git add -A`, a missing `.git/info/exclude` entry, or running `merge`/`deliver` with explicit commit trailers while outside a stealth layout.

**Fix:**
1. Diagnose exact leaks immediately:
   ```bash
   agent-harness doctor --json
   agent-harness storage status --json
   ```
2. Restore any accidentally modified tracked `AGENTS.md` or `.gitignore`:
   ```bash
   git checkout -- AGENTS.md .gitignore
   ```
3. Unstage any untracked harness directories if staged (without deleting local state):
   ```bash
   git rm -r --cached .harness .worktrees .agents .claude 2>/dev/null || true
   ```
4. Re-apply stealth exclusions or migrate cleanly to zero-repo-file `external-home`:
   ```bash
   agent-harness storage migrate --to external-home
   agent-harness install-runtime-hooks --global
   ```

---

### 9. `STRATEGY_REQUIRED` or `AMBIGUOUS_STACK_BASE` on `deliver`

**Symptoms:**
- `agent-harness deliver <ID>` exits `2` with `STRATEGY_REQUIRED` or `AMBIGUOUS_STACK_BASE`.

**Cause:**
- `STRATEGY_REQUIRED`: no delivery strategy (`local-merge`, `pull-request`, or `branch-only`) is configured in CLI flags, the active workflow stage, or `<harness_home>/config.json`. `agent-harness` v2 never guesses a delivery strategy silently.
- `AMBIGUOUS_STACK_BASE`: `--stacked` was used on a task with two or more unmerged parent dependencies.

**Fix:**
- Pass `--strategy local-merge|pull-request|branch-only` (or configure `delivery.strategy` via `agent-harness setup` or `workflow edit --set-delivery`), and pass an explicit `--base <branch>` when stacking on multi-parent tasks.

---

### 10. Receipt Invalidated Before `complete` or `deliver` (Exit `3`)

**Symptoms:**
- `complete`, `deliver`, or `merge` exits `3` saying `tree_sha` or `head_sha` changed after `verify`, or `ci_evidence` SHA mismatch.

**Cause:**
- Additional edits or commits occurred inside `.worktrees/<ID>` after `verify` wrote the receipt, or a CI run completed against an older commit SHA.

**Fix:**
1. Commit all remaining owned changes inside `.worktrees/<ID>` so `git status` is clean.
2. Re-run `agent-harness verify <ID> --agent <AGENT>` (with `--mode hybrid --push` if CI evidence is required).
3. Run `agent-harness complete <ID> --agent <AGENT> --summary "..."`.

---

## See Also

- [CLI Reference](./cli-reference.md)
- [Security Model & Threat Analysis](../architecture/security-model.md)
- [Storage Profiles & Stealth Mode](../guides/storage-and-stealth-mode.md)
- [2D Capability Routing](../architecture/capability-routing.md)
