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
| `HARNESS_DELIVERY` | Override `DeliveryProvider` URI (`github://...` or `plugin://...`). |
| `HARNESS_CI` | Override `CiProvider` URI (`github://...` or `plugin://...`). |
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
| `XDG_CONFIG_HOME` | Base directory for `agent-harness/projects.json` and `agent-harness/workspaces.json` (default: `~/.config`). |
| `XDG_DATA_HOME` | Base directory for `external-home` project storage and virtual workspaces (`agent-harness/workspaces/<name>/`) (default: `~/.local/share`). |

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

Read-only repository scan reporting Git age (`greenfield` vs. `brownfield`), detected stacks/manifests/lockfiles, CI workflows, existing hooks (Husky, `pre-commit`, Lefthook, Overcommit, `core.hooksPath`), agent instruction files and their Git tracked status, LFS indicators, and recommended profile/enforcement settings. See [Greenfield vs. Brownfield Setup](../guides/setup-greenfield-brownfield.md).

```bash
agent-harness inspect [--json]
```

### `setup`

Two-phase repository setup: Phase 1 runs `inspect_repository()` read-only; Phase 2 applies storage profile, governance enforcement, human approval mode (`config.json` `human_approval.mode`), workflow preset (`default_workflow`), explicit delivery strategy, and verification mode, previews the compiled Mermaid flowchart, and writes `WORKFLOW.md` (`<docs_dir>/WORKFLOW.md` in non-stealth profiles, `<harness_home>/WORKFLOW.md` in stealth profiles so `git status` remains clean). Never silently hides delivery or verification defaults. See [Greenfield vs. Brownfield Setup](../guides/setup-greenfield-brownfield.md).

```bash
agent-harness setup [OPTIONS]
```

- `--profile <profile>`: Storage profile (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`; default: inspection recommendation).
- `--preset <name>`: Workflow preset (`minimal`, `dev-standard`, `product-full`, `hybrid-research`; default: `dev-standard`).
- `--enforcement <mode>`: Governance enforcement (`advisory`, `scoped`, `strict`; default: inspection recommendation).
- `--approval-mode <mode>`: Human approval mode (`chat_or_cli` or `cli_only`; default: `chat_or_cli`).
- `--delivery <strategy>`: Explicit delivery strategy (`local-merge`, `pull-request`, `branch-only`).
- `--verification <mode>`: Explicit verification mode (`local`, `ci`, `hybrid`).
- `--reconfigure`: Reconfigure existing configuration, evolve the active workflow version (`vN -> vN+1`), and regenerate `WORKFLOW.md`.
- `--non-interactive`: Run non-interactively without prompting `stdin`.
- `--json`: Output structured JSON setup report including Phase 1 inspection, Phase 2 explicit choices, `explicit_notices`, `workflow_md_path`, and `mermaid_preview`.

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

## Workflow, Work Item & Dynamic Guide Commands

### `workflow`

Manage declarative versioned workflows (`<harness_home>/workflows/<id>.json` with immutable snapshots in `<harness_home>/workflows/history/<id>.v<N>.json`), Mermaid diagrams, and read-only workflow insights. See [Custom, Mutable Workflows](../guides/custom-workflows.md) and [`workflow.json` Schema](./schemas.md#7-workflowjson-schema-v2).

#### `workflow list`

List all registered workflows (with active version, stage IDs, `applies_to` tags, and available historical versions) alongside bundled presets.

```bash
agent-harness workflow list [--json]
```

#### `workflow show`

Show a workflow definition (active version or an immutable historical snapshot via `--version <N>`).

```bash
agent-harness workflow show <workflow_id> [--version <N>] [--json]
```

#### `workflow add`

Register a new workflow from a bundled preset (`minimal`, `dev-standard`, `product-full`, `hybrid-research`) or a JSON file, writing both the active definition and its immutable `v1` snapshot. If neither `--preset` nor `--from-file` is passed, uses the preset matching `<workflow_id>` if available or falls back to `minimal`.

```bash
agent-harness workflow add <workflow_id> [--preset <name> | --from-file <path>] [--overwrite] [--json]
```

#### `workflow edit`

Evolve an existing workflow definition, validating DAG acyclicity/reachability, automatically bumping its version (`vN -> vN+1`), preserving immutable history snapshots, and reporting any active items still on prior versions.

```bash
agent-harness workflow edit <workflow_id> [OPTIONS]
```

- `--add-stage <id>`: Stage ID to insert (paired with `--name`, `--actor`, `--mode`, `--capability`, `--after`, `--before`, `--optional`, `--artifact`, `--gate`, `--on-reject`).
- `--gate <spec>`: Repeatable gate specification for `--add-stage`. Accepts bare gate names (`receipt_valid`), `<type>:<arg>` shorthands (`human_approval:cli_only`, `artifact_exists:file://...`, `artifact_modified:file://...`, `artifact_attested:mcp://...`, `plan_exists:file://...`, `command:pytest`), or a raw JSON gate object.
- `--remove-stage <id>`: Stage ID to remove cleanly (rewiring incoming `next` transitions to the removed stage's `next`).
- `--set-delivery <strategy|json>`: Update delivery strategy (`local-merge`, `pull-request`, `branch-only`, or JSON object; optional `--merge-owner <human|harness|auto>`, `--dependent-policy <wait_for_merge|stacked_pr>`, `--stage <id>`).
- `--set-verification <mode|json>`: Update verification mode (`local`, `ci`, `hybrid`, or JSON object; optional `--stage <id>`).
- `--description <text>`: Update workflow description.
- `--from-file <path>`: Replace workflow definition from a JSON file (version auto-bumped).
- `--json`: Output structured JSON result including `active_items_on_previous_versions`.

#### `workflow migrate`

Apply a version evolution policy to active work items bound to an earlier version of `<workflow_id>`.

```bash
agent-harness workflow migrate <workflow_id> --to-version <N> [--policy grandfather|migrate] [--map old=new ...] [--include-earlier skip|run] [--json]
```

- `--to-version <N>` (required): Target workflow version.
- `--policy <grandfather|migrate>`: Strategy A (`grandfather`, default) keeps active items on their birth version snapshot; Strategy B (`migrate`) moves active items to version `N`.
- `--map <old=new>` (repeatable): Explicit stage mapping required when an active item's current stage was removed or renamed.
- `--include-earlier <skip|run>`: Mark newly inserted earlier stages `grandfathered_skipped` (`skip`, default) or run them retroactively (`run`).
- `--json`: Output structured JSON migration report (`grandfathered`, `migrated`, `details`).

#### `workflow diagram`

Compile a workflow into a Mermaid `flowchart TD` diagram or full `WORKFLOW.md` document (`--markdown` or `--out *.md`), optionally overlaid with live work-item stage statuses (`:::done`, `:::active`, `:::blocked`, `:::skipped`, `:::pending`). When `--live` is passed without `--item`, auto-selects the item if exactly one active item exists for the workflow.

```bash
agent-harness workflow diagram [<workflow_id>] [--item <ITEM_ID>] [--version <N>] [--live] [--markdown] [--out <path>]
```

#### `workflow insights`

Analyze local `events.jsonl` logs and work items read-only (`"mutated": false` — never mutates workflows) to surface data-backed suggestions (`skipped_stage`, `recurring_reclassification`, `emerging_pattern`).

```bash
agent-harness workflow insights [--min-occurrences <N>] [--json]
```

### `item`

Manage optional Level 1 tracked work items (`<state_dir>/items/<ITEM_ID>.json`) across declarative workflow stages. See [`WorkItem` Schema](./schemas.md#8-workitem-state_diritemsitem_idjson).

#### `item start`

Start a Level 1 work item on an explicit workflow (`--workflow`) or deterministically auto-classified workflow (`--auto`, scoring `applies_to`, `workflow_id`, `description`, and stage names via `classify_request()`). Captures initial SHA-256 baseline hashes for the entry stage.

```bash
agent-harness item start --title <title> [--workflow <id> | --auto] [--request <text>] [--id <ITEM_ID>] [--actor <actor>] [--json]
```

#### `item show`

Show detailed state, stage progress, approvals, attestations, linked tasks, and next command for `<item_id>`.

```bash
agent-harness item show <item_id> [--json]
```

#### `item list`

List all Level 1 work items stored in `<state_dir>/items/`.

```bash
agent-harness item list [--json]
```

#### `item advance`

Evaluate all gates and required artifacts (`file://`, `mcp://`, `url://`, `human_approval`, `command`, `tasks_registered_and_valid`, `all_tasks_delivered`, `receipt_valid`, `ci_passed`, `pr_merged`) for the current stage and advance `<item_id>` to `stage.next`, or skip an optional/skippable stage with `--skip` (audited with `--skip-reason`). Exits `0` if advanced, `1` if any gate fails (persisting any newly supplied `--attest` records), or `2` on invalid `--attest` syntax.

```bash
agent-harness item advance <item_id> [--actor <actor>] [--skip] [--skip-reason <text>] [--attest <uri>=<summary> ...] [--json]
```

#### `item approve`

Record human approval for `<item_id>`'s current stage, strictly enforcing `human_approval.mode` from `config.json` and stage gates. When the effective mode is `cli_only` (note: project-level `cli_only` overrides stage-level `chat_or_cli`), submitting `--via chat` is rejected with exit code `2` (`ApprovalModeError`).

```bash
agent-harness item approve <item_id> [--via cli|chat] [--actor <actor>] [--note <text>] [--json]
```

#### `item reject`

Reject `<item_id>`'s current stage, rolling back to `stage.on_reject` (resetting intervening stage statuses and approvals) or marking the stage `blocked` when `on_reject` is unset.

```bash
agent-harness item reject <item_id> --reason <text> [--actor <actor>] [--json]
```

#### `item reclassify`

Reclassify `<item_id>` to another workflow (`--to <workflow_id>`), preserving `completed_stages`, `history`, `attestations`, `approvals`, and linked `task_ids` while inserting any missing earlier stages and routing `current_stage` to the earliest incomplete stage of the target workflow.

```bash
agent-harness item reclassify <item_id> --to <workflow_id> --reason <text> [--actor <actor>] [--json]
```

### `guide`

Render a concise, dynamic execution brief for an AI agent working on either a Level 1 `WorkItem` (`I01`, `CH03`, etc.) or a Level 2 `Task` (`T01`, etc.), detailing the current stage/task, required artifacts, active gates, `scope_guard` checklist (inherited onto linked tasks as well), effective `approval_mode`, and exact `next_command`.

```bash
agent-harness guide <id> [--json]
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
- `--repo <alias>`: Target repository alias for multi-repo workspaces (scopes `owned_paths` conflict detection to `(repo, path)` and persists `repo:` in task frontmatter).
- `--cross-repo-ref <repo@ref:path>` (repeatable): Strictly versioned cross-repo file reference validated against `<repo>@<ref>:<path>` syntax (persisted in `cross_repo_refs:` frontmatter).
- `--exclusive-resource <tag>` (repeatable): Exclusive resource lock tag.
- `--timeout-sec <int>`: Hard task timeout in seconds.
- `--max-iterations <int>`: Maximum worker iterations.
- `--dry-run`: Preview task creation without writing files.

### `validate-plan`

Validate task DAG acyclicity, capability routing, `<repo>@<ref>:<path>` syntax on `cross_repo_refs`, and repo-scoped `(repo, path)` parallel `owned_paths` safety (identical paths in different repos do not collide).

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

---

## Multi-Repo Workspace & Versioned Reference Commands

See [Multi-Repo Workspaces](../guides/multi-repo-workspaces.md) and [ADR 0005](../adr/0005-multi-repo-without-control-plane-repo.md).

### `workspace`

Manage multi-repo workspaces (parent-folder or virtual) without creating any extra control-plane Git repository.

#### `workspace create`

Create a parent-folder workspace (`<dir>/.harness/workspace.json`, rejecting any Git repo root with `WORKSPACE_IS_GIT_REPO`) or a virtual workspace (`<xdg_data>/agent-harness/workspaces/<name>/workspace.json`, indexed in `<xdg_config>/agent-harness/workspaces.json`).

```bash
agent-harness workspace create <name> [--dir <path> | --virtual] [--repo <alias>=<path> ...] [--docs-dir <path>] [--json]
```

- `<name>`: Workspace display name.
- `--dir <path>`: Parent directory for a parent-folder workspace (mutually exclusive with `--virtual`; must not be a Git repo).
- `--virtual`: Create a virtual workspace under XDG data/config directories for repositories scattered across the filesystem.
- `--repo <alias>=<path>` (repeatable): Attach one or more initial Git repositories.
- `--docs-dir <path>`: Custom shared documentation directory.
- `--json`: Output structured JSON workspace definition (`created`, `name`, `mode`, `workspace_root`, `config_path`, `docs_dir`, `repos`).

#### `workspace attach`

Attach or update a Git repository alias inside an existing workspace.

```bash
agent-harness workspace attach <alias> <path> [--workspace <name|path>] [--branch <default_branch>] [--profile <storage_profile>] [--json]
```

- `<alias>`: Repository alias (e.g., `payments-service`, `bff-api`, `web-frontend`).
- `<path>`: Path to an existing Git repository.
- `--workspace <name|path>`: Explicit workspace name, directory, or `workspace.json` path (default: auto-discover from cwd / `--root`).
- `--branch <default_branch>`: Override auto-detected default branch.
- `--profile <storage_profile>`: Override auto-detected storage profile (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`).
- `--json`: Output structured JSON attachment result (`attached`, `repo`, `workspace`).

#### `workspace status`

Inspect every attached repository's checked-out branch, `HEAD` SHA, clean/dirty file count, remote divergence (`behind_origin` / `ahead_origin`), and detected storage/stealth profile.

```bash
agent-harness workspace status [--workspace <name|path>] [--json]
```

- `--workspace <name|path>`: Explicit workspace name or path (default: auto-discover).
- `--json`: Output structured JSON status report (`name`, `mode`, `repo_count`, `clean_repos`, `dirty_repos`, `missing_repos`, `repos`).

#### `workspace audit`

Run a consolidated multi-repo health and invariant audit checking that the workspace root is NOT a Git repository (`WORKSPACE_ROOT_IS_GIT_REPO`), verifying all attached repositories exist and are valid Git repos, flagging duplicate paths, dirty trees, and remote lag, and reporting any cross-repo drift findings. Exits `0` when clean (`ok: true`) or `1` when error/drift findings are present.

```bash
agent-harness workspace audit [--workspace <name|path>] [--json]
```

- `--workspace <name|path>`: Explicit workspace name or path (default: auto-discover).
- `--json`: Output structured JSON audit report (`ok`, `workspace_root_is_git_repo`, `findings`, `drift_findings`, `errors_count`, `warnings_count`, `drift_count`).

### `ref`

Resolve strictly versioned cross-repo file references (`<repo>@<ref>:<path>`).

#### `ref resolve`

Resolve a strictly versioned `<repo>@<ref>:<path>` reference to an exact commit SHA (preferring the latest passing task verification receipt `head_sha` for `task/<id>` refs, otherwise Git branch/tag/SHA), read exact file contents via `git show <sha>:<path>` immune to the target repository's checked-out working tree branch, warn if behind `origin/<ref>`, and optionally materialize an immutable read-only (`0444`) snapshot under `<state_dir>/cross-refs/`. Unversioned references are rejected with exit code `2`.

```bash
agent-harness ref resolve <repo@ref:path> [--workspace <name|path>] [--materialize] [--json]
```

- `<repo@ref:path>`: Strictly versioned cross-repo file reference (e.g., `bff-api@main:src/routes/checkout.ts` or `bff-api@task/t02:openapi.yaml`).
- `--workspace <name|path>`: Explicit workspace name or path (default: auto-discover).
- `--materialize`: Write a read-only (`0444`) snapshot under `<state_dir>/cross-refs/` and return `snapshot_path`.
- `--json`: Output structured JSON resolution payload (`raw`, `repo`, `ref`, `path`, `resolved_sha`, `resolved_from`, `content`, `content_sha256`, `checked_out_branch`, `snapshot_path`, `behind_origin`, `behind_count`, `warnings`).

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

Lock execution to the task worktree, validate committed and uncommitted changes against `owned_paths`, run every command in `verify_commands` (and/or external CI workflows in `ci` or `hybrid` mode via `CiProvider`), and write an HMAC-SHA256 verification receipt bound to `head_sha`, `tree_sha`, and optional `ci_evidence` (`<state_dir>/receipts/<ID>-attempt-<N>.json`). Effective mode and workflow settings resolve in order: CLI flags > active workflow stage `verification` block > `<harness_home>/config.json` `verification` block. See [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md#3-verification-modes-local-ci-hybrid--ci_evidence) and [`VerificationReceipt` Schema](./schemas.md#9-verificationreceipt-with-ci_evidence).

```bash
agent-harness verify <task_id> --agent <id> [--cwd <dir>] [--cmd-timeout <sec>] [--keep-going] [--mode local|ci|hybrid] [--ci-workflow <name> ...] [--ci-provider <uri>] [--push]
```

- `--cwd <dir>`: Working directory assertion; must resolve to the assigned task worktree (or repo root in `--no-worktree` mode), otherwise rejected with exit `3` (`CWD_LOCKED`).
- `--cmd-timeout <sec>`: Per-command timeout in seconds for local `verify_commands` (default: `300`).
- `--keep-going`: Continue running remaining `verify_commands` after a failure instead of stopping at the first non-zero exit code.
- `--mode <local|ci|hybrid>`: Verification mode (`local` runs local commands only; `ci` verifies remote CI runs bound to exact `head_sha`; `hybrid` runs local commands first and invokes CI only when local passes). In `ci` and `hybrid` modes, uncommitted changes cause exit `3` (`DIRTY_WORKTREE`).
- `--ci-workflow <name>` (repeatable): CI workflow name or filename to require in `ci`/`hybrid` mode.
- `--ci-provider <uri>`: Override `CiProvider` URI (`github://...` or `plugin://...`; default: `github://`; env: `HARNESS_CI`).
- `--push`: Push the task branch before checking CI (never pushes unless explicitly requested or configured via `verification.push`).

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

## Delivery, Merge, Governance & Runtime Hook Commands

### `deliver`

Deliver a verified task branch according to an explicit delivery strategy (`local-merge`, `pull-request`, or `branch-only`) resolved in strict precedence: CLI flags > active workflow stage `delivery` block > project `config.json` `delivery` block (exits `2` with `STRATEGY_REQUIRED` if unset everywhere — never silently invents a hidden strategy). Validates deliverable status (`done` or `verified`, plus `awaiting_review`/`pr_open` when updating a PR), clean worktree, HMAC receipt (`head_sha`/`tree_sha` binding and `ci_evidence` when present), and `owned_paths` boundaries before delivery; automatically enables stealth scrubbing when `storage.profile` is stealth or `storage.trailers != "commit"`; and automatically injects coordinated **Related Pull Requests** cross-links + topological merge order (`build_coordinated_pr_links`, stealth-safe) when delivering PRs for multi-repo or sibling-PR tasks. See [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md), [Multi-Repo Workspaces](../guides/multi-repo-workspaces.md), and [Delivery & Verification Config Schema](./schemas.md#10-delivery--verification-configuration).

```bash
agent-harness deliver <task_id> [--strategy local-merge|pull-request|branch-only] [OPTIONS]
```

- `--strategy <local-merge|pull-request|branch-only>`: Explicit delivery strategy (`local-merge` delegates to the atomic `--no-ff` merge flow; `pull-request` opens/updates a PR via `DeliveryProvider` and transitions status to `awaiting_review`, `pr_open` if `--draft`, or `merged` if `merge_owner: harness`; `branch-only` pushes if enabled and marks the task `delivered`).
- `--base <branch>`: Target base branch for a pull request or local merge (alias: `--into`; defaults to `delivery.base_branch` or `governance.protected_branch`, or `task/<parent>` when `stacked_pr` resolves a single unmerged parent).
- `--into <branch>`: Alias for `--base` when using `local-merge`.
- `--stacked`: Shortcut for `--dependent-policy stacked_pr` (targets an unmerged parent dependency's `task/<parent>` branch; fails with `AMBIGUOUS_STACK_BASE` if multiple unmerged parents exist without explicit `--base`).
- `--merge-owner <human|harness|auto>`: Pull request merge ownership (`human` awaits review; `harness` runs `gh pr merge` immediately; `auto` enables `gh pr merge --auto`).
- `--dependent-policy <wait_for_merge|stacked_pr>`: Control whether dependent tasks wait for parent merge (`wait_for_merge`) or unlock on `awaiting_review`/`pr_open`/`verified` (`stacked_pr`).
- `--delivery-provider <uri>`: Override `DeliveryProvider` URI (`github://...` or `plugin://...`; default: `github://`; env: `HARNESS_DELIVERY`).
- `--trailer "<Key: value>"` (repeatable): Extra trailer appended to merge commits or non-stealth PR bodies (automatically omitted/scrubbed in stealth profiles).
- `--draft`: Open the pull request in draft state (`pr_open`).
- `--push` / `--no-push`: Explicitly enable or skip pushing the branch before delivery (respects `local-only` lease sync when unset).
- `--dry-run`: Preview delivery actions and resolved policy JSON without modifying Git, pull requests, state, or board files.
- `--keep-branch`: Keep `task/<id>` after `local-merge`.

### `sync`

Synchronize open pull-request deliveries (`awaiting_review`, `pr_open`, or non-terminal tasks carrying `pr_number`/`pr_url`) via `DeliveryProvider` (`sync_status()`). Transitions remotely merged PRs to `merged` across `state.json` and board frontmatter (`status`, `delivery_status`, `merge_commit`), appends `TASK_MERGED` events, unlocks waiting dependents, recomputes `ready_wave`, and cleans up completed task worktrees (`git worktree prune`). Exits `0` on success, `1` on provider sync error, or `2` on invalid provider URI. See [Remote PR Sync](../guides/pr-and-ci-verification.md#4-remote-pr-sync-agent-harness-sync).

```bash
agent-harness sync [--delivery-provider <uri>] [--json]
```

- `--delivery-provider <uri>`: Override `DeliveryProvider` URI (`github://...` or `plugin://...`; default: `github://`; env: `HARNESS_DELIVERY`).
- `--json`: Output structured JSON sync report (`synced`, `merged_tasks`, `unlocked_dependents`, `cleaned_worktrees`, `ready_wave`, `transitions`).

### `merge`

Backwards-compatible alias for `deliver --strategy local-merge`. Merges a `done` task branch into the protected branch with `--no-ff`, folding `status: merged` and `merge_commit` into `<ID>.md` and recording verification proof according to `storage.trailers` (`commit`, `git-notes`, or `external-ledger`). See [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md#1-explicit-delivery-strategies-zero-silent-defaults).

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

---

## Session Handshake, Telemetry & Conformance Commands

### `session`

Parent command group for the vendor-agnostic Runtime Capability Handshake (`runtime-menu-<runtime>.json`) and read-only empirical model telemetry (`events.jsonl`). See [2D Capability Routing & Handshake](../architecture/capability-routing.md) and [`runtime-menu.json` Schema](./schemas.md#11-runtime-menujson-runtime-capability-handshake).

```bash
agent-harness session <register-menu|show-menu|model-insights> [OPTIONS]
```

#### `session register-menu`

Validate and persist an ephemeral Runtime Capability Handshake menu at `<state_dir>/runtime-menu-<runtime>.json`. Once registered, `next`, `dispatch-prompt`, and `claim` automatically evaluate 2D capability and budget gates against the menu without requiring hardcoded vendor tables.

```bash
agent-harness session register-menu --runtime <name> \
  [--file <path> | --json-data <json>] \
  [--session-model <model>] [--session-class economy|standard|frontier] \
  [--session-effort low|medium|high] \
  [--can-override-effort | --no-override-effort] \
  [--selector <name:class[:effort]> ...] [--json]
```

- `--runtime <name>` (required): Runtime identifier (e.g., `claude_code`, `antigravity`, `codex`, `opencode`, `generic`).
- `--file <path>` / `--json-data <json>`: Load base menu fields from a JSON file or inline JSON string (mutually exclusive; CLI flags overlay on top).
- `--session-model <model>`: Current parent session model identifier.
- `--session-class <economy|standard|frontier>`: Parent session model class.
- `--session-effort <low|medium|high>`: Parent session reasoning effort.
- `--can-override-effort` / `--no-override-effort`: Advertise whether the runtime can override reasoning effort on subagent dispatch.
- `--selector <name:class[:effort]>` (repeatable): Register an available selector (e.g., `fast:economy:low`, `balanced:standard`, `deep:frontier:high`, or `inherit`).
- `--json`: Output structured JSON (`registered`, `runtime`, `path`, `menu`).

#### `session show-menu`

Display registered runtime capability menu(s) from `<state_dir>`.

```bash
agent-harness session show-menu [--runtime <name>] [--json]
```

- `--runtime <name>`: Inspect a single runtime's menu; omit to list all registered menus under `<state_dir>`.
- `--json`: Output structured JSON menu payload.

#### `session model-insights`

Strictly read-only empirical telemetry analyzer scanning `<state_dir>/events.jsonl` to aggregate success, failure, and post-escalation recovery rates per `(model_or_selector, capability_level)` and propose non-mutating reclassifications.

```bash
agent-harness session model-insights [--min-samples <N>] [--failure-threshold <float>] [--runtime <name>] [--json]
```

- `--min-samples <N>`: Minimum outcome samples required before emitting reclassification proposals (default: `3`).
- `--failure-threshold <float>`: Failure rate threshold (`0.0`–`1.0`) for downgrade proposals (default: `0.5`).
- `--runtime <name>`: Optional runtime whose registered menu enriches `registered_class`.
- `--json`: Output structured JSON insights report (`mutated` is always `false`).

### `conformance`

Parent command group for the vendor-agnostic Conformance Suite (`C1`–`C6`), objective sandbox grader, headless runner, and Markdown parity report generator. See [Conformance Testing Architecture](../architecture/conformance-testing.md).

```bash
agent-harness conformance <init-sandbox|grade|run|report> [OPTIONS]
```

#### `conformance init-sandbox`

Create a disposable conformance sandbox for scenario `C1`–`C6` with isolated XDG directories (never mutates the caller's real `$HOME`).

```bash
agent-harness conformance init-sandbox <C1|C2|C3|C4|C5|C6> [--dir <path>] [--stealth-profile in-repo-untracked|external-home] [--json]
```

- `scenario_id`: Target conformance scenario (`C1`–`C6`, case-insensitive).
- `--dir <path>`: Optional target directory for the sandbox (defaults to a fresh temporary directory).
- `--stealth-profile <in-repo-untracked|external-home>`: Stealth profile used when initializing scenario `C4` (default: `in-repo-untracked`).
- `--json`: Output structured `SandboxSpec` JSON metadata and prompt.

#### `conformance grade`

Objectively grade an executed conformance sandbox (`C1`–`C6`) by inspecting Git history, `events.jsonl`, HMAC verification receipts, stealth cleanliness, multi-repo refs, and `RuntimeTelemetryInspector` observations. Exits `0` if all error-severity checks pass, else `1`.

```bash
agent-harness conformance grade <sandbox_dir> [--scenario C1..C6] [--runtime <name>] [--telemetry <path> ...] [--json]
```

- `sandbox_dir`: Path to the conformance sandbox directory (or inner repository directory).
- `--scenario <C1..C6>`: Override scenario ID (auto-detected from `sandbox-meta.json` when omitted).
- `--runtime <name>`: Runtime identifier recorded in the grade report (default: `generic`).
- `--telemetry <path>` (repeatable): Optional transcript JSONL, runner log, or directory inspected by `RuntimeTelemetryInspector` (used by `C6`).
- `--json`: Output structured `ConformanceGrade` JSON.

#### `conformance run`

Execute standardized conformance scenarios (`C1`–`C6`) headlessly against a driver command or initialize all sandboxes in `--dry-run` mode, optionally persisting per-scenario grade JSONs and rendering a Markdown parity report. Exits `0` if all scenarios pass, else `1`.

```bash
agent-harness conformance run --runtime <name> [--scenarios C1,C2,...] \
  [--driver-cmd <cmd>] [--results-dir <path>] [--sandboxes-root <path>] \
  [--out <path>] [--timeout <sec>] [--dry-run] [--json]
```

- `--runtime <name>` (required): Runtime identifier being evaluated.
- `--scenarios <C1,C2,...>`: Comma-separated scenario IDs (default: `C1,C2,C3,C4,C5,C6`).
- `--driver-cmd <cmd>`: Headless driver command template supporting `{sandbox_dir}`, `{repo_dir}`, `{scenario_id}`, `{runtime}`, and `{prompt}` placeholders.
- `--results-dir <path>`: Directory to persist `<runtime>-<scenario>.json` grade files.
- `--sandboxes-root <path>`: Optional root directory for generated sandboxes.
- `--out <path>`: Optional path to write a Markdown parity report (`conformance-report.md`).
- `--timeout <sec>`: Per-scenario driver timeout in seconds (default: `300`).
- `--dry-run`: Initialize sandboxes without running a driver or grading.
- `--json`: Output structured JSON run summary and grades.

#### `conformance report`

Aggregate persisted conformance grade JSON files from `--results <dir>` and render a side-by-side Markdown parity matrix comparing all tested runtimes across `C1`–`C6`.

```bash
agent-harness conformance report [--results <dir>] [--out <path>] [--title <str>] [--json]
```

- `--results <dir>`: Directory containing `<runtime>-<scenario>.json` grade files (default: `<state_dir>/conformance`).
- `--out <path>`: Optional output path for Markdown `conformance-report.md` (prints Markdown to stdout when omitted).
- `--title <str>`: Custom Markdown report title.
- `--json`: Output structured JSON summary including rendered Markdown.
