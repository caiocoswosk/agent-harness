# Harness Protocol (v2, vendor-neutral)

This is the single normative specification for every agent (any runtime, any vendor) that works on this repository through `.harness/cli.py`. Adapter files (`AGENTS.md`, `CLAUDE.md`, `.agents/**`, `.claude/**`) only point here. Plan: [docs/plans/phase-9-universal-harness.md](../docs/plans/phase-9-universal-harness.md).

Conventions: `<ID>` is a task id (`T<n>`), `<AGENT>` is your agent id, `<RUNTIME>` is a free-form runtime name (for example `opencode`, `aider`, `codex`, `claude_code`, `antigravity`, `generic`). `--ecosystem` is an alias of `--runtime`.

---

## 0. Work Intake (every request is a task)

Any change to a guarded path (see `.harness/governance.json`) or to production/cloud configuration is registered **before** work starts. Urgency never skips registration.

```bash
agent-harness add-task --title "<title>" --plan-doc docs/plans/<phase>.md \
  --owned "<path/glob>" --verify "<objective command>" --dod "<criterion>" \
  [--kind feature|fix|hotfix|ops|chore] [--effort low|medium|high] [--request "<verbatim request>"] \
  [--depends-on <ID>] [--readonly <path>] [--phase <phase>] [--id T<n>] [--dry-run]
```

- Each task is one Markdown file, `docs/tasks/<ID>.md` (YAML frontmatter + plan body). `add-task` writes it and appends a stub section to the plan doc if missing.
- `kind` sets default limits: `hotfix` uses tighter limits and a minimal verify set; `ops` owns a runbook or report (for example `docs/reports/ops/**`) and verifies with objective probes.
- Out-of-band work is registered retroactively in the same session: `add-task` → `claim <ID> --no-worktree` → `verify` → `complete`, plus a `governance.json` exemption for the resulting commit.
- Migration: `migrate-tasks` can import a legacy v1 task list plus its state into `docs/tasks/` losslessly. `docs/tasks/` is the only board.

---

## 1. Roles

- **Orchestrator** (one per session, any runtime): never edits guarded paths itself. It runs `reap-stale`, `next`, `dispatch-prompt` (or `run-wave`/`reserve-wave`), monitors with `status`/`events`, merges with `merge`, and audits with `audit`.
- **Worker** (one per task): executes exactly one `<ID>` through the lifecycle in §2. Workers never merge, never edit orchestrator-owned files, and never edit files outside `owned_paths`.

Dispatch one worker per task. Native subagent mode, headless runner mode, and sequential single-agent mode (§4) all use the same gates.

---

## 2. Worker Lifecycle

1. **Claim** — `agent-harness claim <ID> --agent <AGENT> --runtime <RUNTIME>`
   - Exit `2` means a conflict (owned-path overlap, exclusive resource, unmet dependency, or insufficient capability). Stop and report.
   - Returns `lease.worktree_path` (`.worktrees/<ID>` on branch `task/<id>`). Do all edits and commands inside it.
2. **Edit** only inside `owned_paths`. Read `readonly_paths` and the plan section; never write to them.
3. **Heartbeat** each edit/test cycle, at least every 90–120 s:
   `agent-harness heartbeat <ID> --agent <AGENT> --iteration --note "<progress>"`
   Pass `--error-sig <short_code>` on repeated errors. Exit `4` (loop, iteration cap, or timeout) means stop and call `fail`. Headless runners and `exec` send heartbeats automatically.
4. **Commit** owned changes on `task/<id>` inside the worktree. Uncommitted or out-of-bounds changes block `verify`, `complete`, and `merge`.
5. **Verify** — `agent-harness verify <ID> --agent <AGENT>`. It runs every `verify_commands` in the worktree and writes an HMAC-signed receipt bound to `HEAD` and the tree SHA.
6. **Complete** only after `verify` exits `0`: `agent-harness complete <ID> --agent <AGENT> --summary "<factual summary>"`. Any later commit invalidates the receipt.
7. **Fail** when blocked or when `verify` cannot pass: `agent-harness fail <ID> --agent <AGENT> --reason "<root cause>" --error-sig <short_code>`. Prior commits on `task/<id>` are preserved for the next attempt.

Prose is never proof. Only `verify` exit `0` followed by `complete` counts.

---

## 3. Capability Gate (L1–L5)

Tasks declare a semantic `capability` level, never a vendor model name. The router (`.harness/capabilities.json`, `.harness/core/capability.py`) maps levels to `(model_class, reasoning_effort)` pairs in O(1) time.

| Level | Typical scope | Cost-ordered valid pairs (`class:effort`) |
| :---: | :--- | :--- |
| `L1` | configs, docs, shims, boilerplate | `economy:low` → `standard:low` |
| `L2` | small fixes, straightforward adapters | `economy:high` → `standard:low` |
| `L3` | feature modules, unit/integration suites | `standard:medium` |
| `L4` | concurrency, security gates, complex state | `standard:high` → `frontier:medium` |
| `L5` | cross-cutting architecture, surgical recovery | `frontier:high` → `standard:high` |

Rules the gate enforces:

- **Hard floor:** if the session's selectors and controllable effort cannot reach `required_level`, `next` withholds the task (`blocked_by_capability`) and `claim` exits `2` (`CAPABILITY_INSUFFICIENT`).
- **Cost ceiling:** a task of level `L1`–`L3` must not run on a session more expensive than its ceiling. Use the cheapest sufficient explicit selector, or pass `--allow-overcost` (otherwise `COST_CEILING_EXCEEDED`).
- **`inherit` policy:** `inherit` is never treated as `L3`. It is allowed only when the parent session's live `(class, effort)` is known and inside `[min_level, cost_ceiling]`.
- **Drift:** pass the live session with `--session <model>:<effort>` (or let the runtime adapter supply it). A model switch mid-session invalidates prior dispatch grants, and `claim` re-verifies the grant.
- **Escalation:** after a failed attempt the task moves to the next stage of the escalation ladder in `capabilities.json` (direct → diagnostic with diff/stderr → surgical containment). Ask `next` or `dispatch-prompt` for the current level; never guess it.

Each runtime adapter tells the orchestrator how to map levels to its own selectors. No adapter may hardcode a model name into the protocol.

---

## 4. Execution Modes

All three modes use the same claim/heartbeat/verify/complete gates.

1. **Native subagent mode** — the host's own subagent tool receives the compact output of `dispatch-prompt <ID> --runtime <RUNTIME>` and the selector/effort from `next --json`. The worker must not use runtime-level isolation; `claim` creates the worktree.
2. **Headless runner mode** — `run-task <ID>` and `run-wave` spawn an external AI CLI through `HARNESS_RUNNER_CMD` or a runner profile in `.harness/local.json` (`runner.cmd` or `runner.profiles.<name>`). The harness renews the lease in the background and checkpoints WIP commits. `reserve-wave` pre-reserves a wave on the coordinator so concurrent orchestrators do not double-spawn. Supported CLIs include OpenCode, Aider, Codex CLI, Claude Code, and custom scripts.
3. **Sequential single-agent mode** — one agent runs `claim → edit in .worktrees/<ID> → verify → complete → merge` itself.

For long synchronous commands (for example an E2E suite), wrap them with `exec <ID> --agent <AGENT> -- <cmd>`. It renews the lease while the command runs.

Use `session-brief --runtime <RUNTIME>` for a one-line snapshot in session hooks. Its output is the only status summary hooks should print.

---

## 5. State & Storage

| Artifact | Location | Tracked in Git |
| :--- | :--- | :--- |
| Task definitions and status | `docs/tasks/<ID>.md` (default board `markdown://docs/tasks`) | yes (orchestrator-owned) |
| Lease / claim lock | remote branch `task/<id>` (`git://origin`), local ref fallback when offline | branch refs |
| Merge proof | Git commit trailers on `main`: `Harness-Task`, `Harness-Capability`, `Harness-Verified-Tree`, `Harness-Receipt-HMAC` | yes (commits) |
| Receipt HMAC secret | `<git-common-dir>/harness/secret` (mode `0600`, outside worktrees) | no |
| Live status, state, event log, receipts, CLI lock | `<git-common-dir>/harness/{state.json,STATUS.md,events.jsonl,receipts/,.lock}`, shared by the main checkout and every `.worktrees/<ID>` (print it with `agent-harness state-dir`) | no (inside `.git/`) |
| Routing and capability matrix | `.harness/capabilities.json` | yes |
| Local overrides | `.harness/local.json` (gitignored) | no |

**State directory resolution:** `--state-dir <path>` (global flag, exported to child processes) or `HARNESS_STATE_DIR`, then `<git-common-dir>/harness/`, then `<root>/.harness/` when the root is not a git repository. Tests and sandboxes should set `HARNESS_STATE_DIR` instead of reading `.harness/` directly.

**Legacy migration:** state written by older CLIs to `<main checkout>/.harness/{state.json,STATUS.md,events.jsonl,receipts/}` is copied into the state directory on the first CLI run that resolves it (copy, fsync, sha256 verify). Existing target files are never overwritten; divergent ones are listed under `conflicts_kept_target` in `<state-dir>/MIGRATED_FROM_LEGACY.json`, whose presence makes later runs a no-op. Legacy files are left in place and are no longer read; remove them manually after checking the marker.

The legacy v1 task list and routing files are retired. The board is `docs/tasks/`; routing defaults are built into the CLI and refined by `capabilities.json`.

---

## 6. Adapters (pluggable task boards and leases)

The core depends on two ports, `TaskBoardProvider` and `LeaseCoordinator` (`.harness/core/ports.py`). They are selected by URI, in this precedence order: explicit argument, then env (`HARNESS_BOARD`, `HARNESS_COORDINATOR`), then `.harness/local.json` (`board_uri` / `coordinator_uri`), then defaults.

- Built-in: `markdown://docs/tasks` (board), `git://origin` (coordinator; offline local fallback).
- External: `plugin://<module.path>:<ClassName>[/target][?key=val]` loads a class implementing the port. GitHub Issues/Projects, Linear, and Notion are candidates. An adapter must implement the port's methods exactly and must not change `.harness/core/`.

---

## 7. Gates

1. **Ownership:** `claim` rejects overlapping `owned_paths` and `exclusive_resources`. `verify`, `complete`, `merge`, and `audit` check both committed (`merge-base..HEAD`) and uncommitted changes against `owned_paths`.
2. **Receipts:** `verify` runs in the task worktree only. A receipt embeds `head_sha` and `tree_sha` and is HMAC-SHA256 signed with the local secret. `complete` and `merge` reject a receipt whose `HEAD` or tree moved after `verify`, or whose signature does not match.
3. **Loop and limit guards:** `max_iterations`, `timeout_sec`, `heartbeat_ttl_sec`, and repeated `--error-sig` (exit `4`) stop a worker. `reap-stale` releases expired leases and escalates them.
4. **Dependencies:** dependents unlock only after the parent reaches `merged` on the protected branch, not at `verified`.

---

## 8. Merge

Only the orchestrator merges, and only through the harness:

```bash
agent-harness merge <ID> [--dry-run] [--trailer "<Key: value>"] [--into <branch>]
```

`merge` requires a `done` task, a valid receipt for the current attempt, a clean worktree, and a clean orchestrator checkout outside orchestrator-owned paths. It runs `git merge --no-ff task/<id>` on the protected branch, writes the trailers in §5, and never fast-forwards by hand. Never call `git merge` for task branches yourself.

---

## 9. Audit & Commit Guard

- `audit [--json]` exits `1` on unmapped work: direct commits to the protected branch that touch guarded paths, merges of non-`task/<id>` branches, `done` tasks without a valid receipt, task docs missing a plan section, and uncommitted guarded changes in the orchestrator checkout. It reads Git refs and trailers, so it works from any worktree.
- Configuration: `.harness/governance.json` (`protected_branch`, `guarded_paths`, `orchestrator_paths`, `audit_since`, `exemptions[]` with a commit prefix of at least 7 hex characters, `task`, and `reason`). Exemptions are for work already registered retroactively only.
- `.githooks/pre-commit` runs `guard-commit`, which blocks guarded commits on the protected branch. Install once per clone with `install-hooks`. Emergency bypass: `HARNESS_ALLOW_DIRECT_COMMIT=1`, which must be followed by retroactive registration (§0) in the same session.
- CI (`.github/workflows/harness-governance.yml`) runs the harness tests, `validate-plan`, and `audit` on pushes and pull requests to the protected branch.
- Session hooks run `session-brief` and print the intake reminder.
