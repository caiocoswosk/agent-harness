# CLI Reference

Complete command-line reference for `agent-harness` (`src/agent_harness/cli.py`).

```text
agent-harness [GLOBAL OPTIONS] <command> [COMMAND OPTIONS]
```

---

## Global Options

| Option | Description |
| :--- | :--- |
| `--version` | Print the installed `agent-harness` version and exit. |
| `--root <path>` | Workspace root directory (defaults to `git rev-parse --show-toplevel`, or current working directory). |
| `--now <iso>` | Override UTC ISO-8601 timestamp for deterministic testing. |
| `--state-dir <path>` | Override runtime state directory (exported as `HARNESS_STATE_DIR` to child processes). Default: `<git-common-dir>/harness`, or `<harness_home>/state` in stealth profiles. |
| `--board <uri>` | Override `TaskBoardProvider` URI (default: `markdown://docs/tasks`; env: `HARNESS_BOARD`). |
| `--coordinator <uri>` | Override `LeaseCoordinator` URI (default: `git://origin`; env: `HARNESS_COORDINATOR`). |

---

## Exit Codes

| Code | Meaning |
| :---: | :--- |
| **`0`** | Success (or clean `audit` / `doctor` / `advisory` mode). |
| **`1`** | Verification failed, `audit` found unmapped work (`scoped`/`strict`), `doctor` reported a failure, `guard-commit` blocked a direct commit, or general error. |
| **`2`** | Conflict or gate rejection: overlapping `owned_paths`, unmet dependency, exclusive resource contention, insufficient capability (`CAPABILITY_INSUFFICIENT`), over-ceiling cost (`COST_CEILING_EXCEEDED`), or invalid configuration. |
| **`3`** | Hard completion gate rejected: missing, failed, tampered, or stale verification receipt (`HEAD` or tree SHA moved after `verify`), or out-of-bounds edits. |
| **`4`** | Anti-stall / iteration cap / hard deadline timeout / repeated `--error-sig` loop detected. |

---

## Environment Variables

| Variable | Purpose |
| :--- | :--- |
| `HARNESS_CLI_CMD` | CLI binary name emitted in generated templates and hooks (default: `agent-harness`). |
| `HARNESS_STATE_DIR` | Override runtime state directory (`state.json`, `events.jsonl`, `receipts/`, `secret`). |
| `HARNESS_BOARD` | Override `TaskBoardProvider` URI (`markdown://...` or `plugin://...`). |
| `HARNESS_COORDINATOR` | Override `LeaseCoordinator` URI (`git://...` or `plugin://...`). |
| `HARNESS_LOCAL_CONFIG` | Path to a local override JSON file (overrides default `.harness/local.json`). |
| `HARNESS_ALLOW_DIRECT_COMMIT` | Set to `1` for emergency bypass of `guard-commit` (must be followed by retroactive registration in the same session). |
| `HARNESS_SESSION` | Live session specification formatted as `<model>:<effort>`. |
| `HARNESS_SESSION_MODEL` | Live session model identifier. |
| `HARNESS_SESSION_EFFORT` | Live session reasoning effort (`low` \| `medium` \| `high`). |
| `HARNESS_MODEL_OVERRIDES` | JSON object or comma-separated `model=class` capability overrides. |
| `HARNESS_TOP_TIER_CLASS` | Override top-tier model class (`frontier` \| `standard`). |
| `HARNESS_ALLOW_OVERCOST` | Set to `1` or `true` to allow dispatch exceeding task cost ceilings. |
| `HARNESS_GRANT_TTL_SEC` | Override short-lived `DispatchGrant` TTL in seconds. |
| `HARNESS_GRANT_SECRET` | Optional shared HMAC secret for cross-process grant verification. |
| `HARNESS_TRANSCRIPT_PATH` | Path to a live JSONL transcript for backend model introspection. |
| `HARNESS_CONVERSATION_ID` | Active conversation ID used for transcript auto-discovery. |
| `HARNESS_BRAIN_DIR` | Override brain directory for transcript auto-discovery. |
| `HARNESS_APP_DATA_DIR` | Override Antigravity app data directory (also honors `ANTIGRAVITY_APP_DATA_DIR`). |
| `HARNESS_RUNTIME` | Default runtime identifier for headless runners (`run-task`, `run-wave`). |
| `HARNESS_RUNNER_CMD` | Headless runner command executed by `run-task` and `run-wave`. |
| `HARNESS_RUNNER_PROFILE` | Named runner profile from `local.json` (`runner.profiles.<name>`). |
| `XDG_CONFIG_HOME` | Base directory for `agent-harness/projects.json` (default: `~/.config`). |
| `XDG_DATA_HOME` | Base directory for `external-home` project storage (default: `~/.local/share`). |

---

## Setup, Inspection & Storage Commands

### `bootstrap`

Scaffold `agent-harness` configuration, Git hooks, runtime adapters, and CI into a repository.

```bash
agent-harness bootstrap [OPTIONS]
```

- `--preset <list>`: Stack preset (`auto`, `generic`, `node`, `python`, `go`, `rust`, comma-separated; default: `auto`).
- `--runtimes <list>`: Runtime adapters to scaffold (`all`, `none`, `claude`, `antigravity`; default: `all`).
- `--branch <name>`: Protected branch name (default: current branch or `main`).
- `--name <name>`: Project display name (default: directory name).
- `--cli-cmd <cmd>`: CLI command written into generated templates (default: `agent-harness`).
- `--github-repo <owner/repo>`: Optional `OWNER/REPO` hosting `agent-harness` for Reusable Workflow CI.
- `--harness-ref <ref>`: Git ref/tag used by generated CI workflow (default: `v1`).
- `--profile <profile>`: Storage profile (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`; default: `in-repo-tracked`).
- `--target-dir <dir>`: External target directory (for `external-home` or `external-docs`).
- `--docs-dir <dir>`: Custom documentation directory.
- `--enforcement <mode>`: Governance enforcement mode (`advisory`, `scoped`, `strict`; default: `strict`).
- `--respect-existing-hooks` / `--overwrite-hooks`: Chain/preserve existing Git hooks instead of overwriting `core.hooksPath` (default: `--respect-existing-hooks`).
- `--force`: Overwrite existing scaffolded files.
- `--no-hooks`: Skip Git hook configuration.
- `--no-ci`: Skip generating `.github/workflows/harness-governance.yml`.
- `--commit`: Commit scaffolded files once and tag `--baseline-tag` as `audit_since` (disallowed for stealth profiles).
- `--baseline-tag <tag>`: Git tag created when `--commit` is set (default: `harness-baseline`).

### `inspect`

Read-only repository scan reporting Git age (`greenfield` vs. `brownfield`), detected stacks/manifests/lockfiles, CI workflows, existing hooks (Husky, `pre-commit`, Lefthook, Overcommit, `core.hooksPath`), agent instruction files and their Git tracked status, LFS indicators, and recommended profile/enforcement settings.

```bash
agent-harness inspect [--json]
```

### `doctor`

Run read-only live diagnostics across runtime/model detection, storage profile and stealth leak checks (`git status --porcelain`), runtime hook JSON & `SKILL.md` syntax, pre-commit hook permissions & `sh -n` syntax, governance validity, worktrees, HMAC secret permissions (`0600`), and optional `gh`/`glab` CLI availability.

```bash
agent-harness doctor [--json]
```

### `storage`

Inspect or migrate the project's active storage layout.

#### `storage status`

Show active storage profile, resolved paths (`harness_home`, `docs_dir`, `tasks_dir`, `worktrees_dir`, `state_dir`), trailer mode, lease sync mode, enforcement mode, XDG registration status, `.git/info/exclude` managed entries, and `git status` cleanliness.

```bash
agent-harness storage status [--json]
```

#### `storage migrate`

Atomically migrate project configuration, governance, workflows, tasks, optional docs, and ledger between any of the 5 storage profiles with SHA-256 copy verification.

```bash
agent-harness storage migrate --to <profile> [OPTIONS]
```

- `--to <profile>` (required): Target storage profile (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`).
- `--target <dir>`: Target external directory (for `external-home` or `external-docs`).
- `--docs-dir <dir>`: Target docs directory.
- `--include-docs` / `--no-include-docs`: Include or exclude the docs directory during migration (default: `--include-docs`).
- `--dry-run`: Output the full migration plan JSON without modifying disk.

### `install-runtime-hooks`

Idempotently merge `agent-harness` `SessionStart` hooks into Claude Code (`settings.json`) and/or Antigravity (`hooks.json`) without clobbering existing user hooks.

```bash
agent-harness install-runtime-hooks [--global] [--runtimes all|claude|antigravity] [--claude-dir <dir>] [--antigravity-dir <dir>] [--dry-run]
```

### `install-hooks`

Point `git config core.hooksPath` to `.githooks` (idempotent).

```bash
agent-harness install-hooks
```

---

## Work Intake & Planning Commands

### `add-task`

Register a new task in `<tasks_dir>/<ID>.md` and ensure its plan document exists.

```bash
agent-harness add-task --title <str> --plan-doc <path> --owned <glob> --verify <cmd> --dod <str> [OPTIONS]
```

- `--title <str>` (required): Task title.
- `--plan-doc <path>` (required): Path to the plan document.
- `--owned <glob>` (required, repeatable): Owned path glob pattern.
- `--verify <cmd>` (required, repeatable): Objective verification command.
- `--dod <str>` (required, repeatable): Definition-of-Done criterion.
- `--id <id>`: Explicit task ID (default: next `T<n>`).
- `--phase <name>`: Task phase (default: phase of the last task).
- `--depends-on <id>` (repeatable): Upstream task ID dependency.
- `--effort <low|medium|high>`: Legacy effort hint (default: `medium`).
- `--capability <L1|L2|L3|L4|L5>`: Semantic capability level.
- `--kind <feature|fix|hotfix|ops|chore>`: Task kind (default: `feature`).
- `--request <str>`: Verbatim user request for traceability.
- `--readonly <glob>` (repeatable): Read-only context path pattern.
- `--exclusive-resource <tag>` (repeatable): Exclusive resource lock tag.
- `--timeout-sec <int>`: Hard task timeout in seconds.
- `--max-iterations <int>`: Maximum worker iterations.
- `--dry-run`: Preview task creation without writing files.

### `validate-plan`

Validate task DAG acyclicity, capability routing, and parallel `owned_paths` safety.

```bash
agent-harness validate-plan
```

### `init`

Initialize or synchronize runtime `state.json` and `STATUS.md` inside `state_dir`.

```bash
agent-harness init
```

### `migrate-tasks`

Losslessly import legacy v1 `.harness/tasks.json` and `state.json` into `docs/tasks/*.md`.

```bash
agent-harness migrate-tasks
```

---

## Orchestration & Wave Scheduling Commands

### `next`

Compute the next conflict-free parallel wave of ready tasks and evaluate 2D capability routing.

```bash
agent-harness next [--runtime <name>] [--session <model:effort>] [--allow-overcost] [--max <n>] [--json]
```

*(Note: `--ecosystem` is accepted as an alias for `--runtime`.)*

### `dispatch-prompt`

Render a self-contained worker brief and issue a short-lived signed `DispatchGrant` for `<task_id>`.

```bash
agent-harness dispatch-prompt <task_id> [--runtime <name>] [--session <model:effort>] [--allow-overcost] [--agent <id>]
```

### `status`

Display the live task board and lease progress dashboard.

```bash
agent-harness status [--json]
```

### `state-dir`

Print the resolved runtime state directory path (running one-shot legacy state migration if needed).

```bash
agent-harness state-dir
```

### `events`

Display recent harness events from `<state_dir>/events.jsonl`.

```bash
agent-harness events [--tail <n>]
```

### `reap-stale`

Detect and reclaim expired heartbeat leases or hard-deadline timeouts, preserving WIP branches and escalating tasks.

```bash
agent-harness reap-stale [--dry-run]
```

### `unblock`

Unblock a `blocked` task after human intervention.

```bash
agent-harness unblock <task_id> [--effort <low|medium|high>] [--note <str>]
```

### `reserve-wave`

Pre-reserve the next ready wave on the Git lease coordinator so concurrent orchestrators do not double-spawn.

```bash
agent-harness reserve-wave [--runtime <name>] [--agent <id>] [--max <n>] [--ttl <sec>] [--runner-cmd <cmd>] [--profile <name>] [--offline]
```

### `run-task`

Headless mode: spawn `HARNESS_RUNNER_CMD` (or a configured runner profile) for a single `<task_id>` with automatic background lease heartbeats.

```bash
agent-harness run-task <task_id> [--runtime <name>] [--agent <id>] [--max <n>] [--ttl <sec>] [--runner-cmd <cmd>] [--profile <name>] [--offline]
```

### `run-wave`

Headless mode: spawn `HARNESS_RUNNER_CMD` in parallel for the next ready wave with automatic background heartbeats.

```bash
agent-harness run-wave [--runtime <name>] [--agent <id>] [--max <n>] [--ttl <sec>] [--runner-cmd <cmd>] [--profile <name>] [--offline]
```

---

## Worker Lifecycle Commands

### `claim`

Atomically acquire a lease on `<task_id>`, enforce ownership & capability gates, and provision `.worktrees/<ID>` using the adaptive worktree engine (full checkout on small repos, automatic `sparse-worktree` + `GIT_LFS_SKIP_SMUDGE=1` on large or Git LFS repos, plus lockfile-hash dependency isolation and shared caches), or `ownership_lock` mode with `--no-worktree`.

```bash
agent-harness claim <task_id> --agent <id> [OPTIONS]
```

- `--agent <id>` (required): Unique worker agent identifier.
- `--runtime <name>` (alias `--ecosystem`): Runtime name.
- `--session <model:effort>`: Live session spec.
- `--allow-overcost`: Allow claim exceeding task cost ceiling.
- `--grant <grant>`: Signed `DispatchGrant` (JSON, file path, or `grant_id`).
- `--worktree` / `--no-worktree`: Require a Git worktree or force in-place ownership lock.
- `--offline`: Skip remote `git fetch`/`push` during lease synchronization.

### `worktree`

Manage isolated task worktrees provisioned by the adaptive isolation engine.

#### `worktree include`

Materialize an additional relative directory (or file's parent cone directory) read-only inside `<task_id>`'s active sparse worktree via `git sparse-checkout add` with `GIT_LFS_SKIP_SMUDGE=1`. Never loosens `owned_paths` write enforcement.

```bash
agent-harness worktree include <task_id> <path> [--json]
```

- `<task_id>`: Task ID owning the active worktree.
- `<path>`: Relative directory or file path to materialize read-only.
- `--json`: Output structured JSON result (`ok`, `task_id`, `worktree_path`, `requested_path`, `added_path`, `sparse_enabled`, `already_full`, `sparse_paths`).

### `deps`

Manage immutable lockfile-hash dependency snapshots under `<state_dir>/deps/`.

#### `deps gc`

Garbage-collect unused lockfile-hash dependency snapshots, retaining any snapshot referenced by an active Git worktree or matching the current `HEAD` lockfile hash.

```bash
agent-harness deps gc [--dry-run] [--json]
```

- `--dry-run`: Preview snapshots that would be removed and bytes that would be freed without deleting anything.
- `--json`: Output structured JSON report (`deps_dir`, `dry_run`, `kept`, `removed`, `kept_count`, `removed_count`, `freed_bytes`).

### `heartbeat`

Renew lease TTL, optionally increment the iteration counter, and evaluate repeated-error loop detection.

```bash
agent-harness heartbeat <task_id> --agent <id> [--iteration] [--note <str>] [--error-sig <sig>]
```

### `exec`

Run a long-lived synchronous command with automatic background lease heartbeats.

```bash
agent-harness exec <task_id> --agent <id> [--interval <sec>] [--cwd <dir>] -- <cmd...>
```

### `verify`

Lock execution to the task worktree, validate committed and uncommitted changes against `owned_paths`, run every command in `verify_commands`, and write an HMAC-SHA256 verification receipt bound to `head_sha` and `tree_sha`.

```bash
agent-harness verify <task_id> --agent <id> [--cwd <dir>] [--cmd-timeout <sec>] [--keep-going]
```

### `complete`

Transition `<task_id>` to `done` (hard gate: requires a passing, non-stale HMAC verification receipt matching the current `HEAD` and tree).

```bash
agent-harness complete <task_id> --agent <id> [--summary <str>] [--skip-ownership-check]
```

### `fail`

Release the active lease, preserve WIP commits on `task/<id>`, record the failure reason, and advance escalation or mark `blocked`.

```bash
agent-harness fail <task_id> --agent <id> --reason <str> [--error-sig <sig>] [--force]
```

---

## Merge, Governance & Runtime Hook Commands

### `merge`

Merge a `done` task branch into the protected branch with `--no-ff`, folding `status: merged` and `merge_commit` into `<ID>.md` and recording verification proof according to `storage.trailers` (`commit`, `git-notes`, or `external-ledger`).

```bash
agent-harness merge <task_id> [--into <branch>] [--trailer "<Key: value>"] [--dry-run] [--keep-branch]
```

### `audit`

Single-pass verification of protected branch history since `audit_since`, checking direct guarded commits, merge ownership boundaries, task receipt/ledger/notes integrity, and clean checkout state. Honors `governance.enforcement` (`advisory`, `scoped`, `strict`).

```bash
agent-harness audit [--json]
```

### `guard-commit`

Pre-commit hook handler blocking (or warning in `advisory` mode) direct commits that stage `guarded_paths` on the protected branch.

```bash
agent-harness guard-commit [--cwd <dir>]
```

### `hook`

Run a built-in runtime hook adapter reading optional JSON from `stdin`.

```bash
agent-harness hook <session-start|claude-session-start|claude-subagent-stop>
```

- `session-start`: Antigravity `SessionStart` adapter emitting `injectSteps` (or `{}` if unconfigured).
- `claude-session-start`: Claude Code `SessionStart` adapter emitting `hookSpecificOutput` (or `{}`).
- `claude-subagent-stop`: Claude Code `SubagentStop` adapter auditing subagent completion.

### `session-brief`

Emit a compact one-line status snapshot used by session hooks.

```bash
agent-harness session-brief [--runtime <name>]
```

### `protocol`

Print the bundled normative `PROTOCOL.md` specification (or its filesystem path with `--path`).

```bash
agent-harness protocol [--path]
```
