# Harness Protocol (v2.0, Vendor-Neutral)

This is the single normative specification for every AI coding agent (any runtime, any vendor) operating on a repository governed by `agent-harness` v2.0. Runtime adapter files (`AGENTS.md`, `CLAUDE.md`, `.agents/**`, `.claude/**`, and global runtime hooks) defer to this protocol.

Conventions: `<ID>` is a task ID (`T<n>`), `<ITEM>` is an optional Level 1 work-item ID (`I<n>`), `<AGENT>` is your worker identifier, and `<RUNTIME>` is a free-form runtime name (for example `claude_code`, `antigravity`, `codex`, `opencode`, `aider`, `cursor`, `generic`). `--ecosystem` is an alias of `--runtime`.

---

## 0. Setup, Storage Profiles & Stealth Mode

Before mutating a repository, inspect or initialize its layout:

- **Inspect (read-only):** `agent-harness inspect [--json]` — detects stacks, hooks, CI workflows, existing `AGENTS.md`/`CLAUDE.md`, and recommends a storage profile.
- **Setup:** `agent-harness setup [--profile <profile>] [--preset <preset>] [--delivery <strategy>] [--verification <mode>]` — two-phase configuration generating `<harness_home>/config.json`, workflows, and `WORKFLOW.md`.
- **Diagnostics:** `agent-harness doctor [--json]` — validates runtime environment, hooks, worktrees, and stealth leak hygiene.

Five storage profiles are supported (`storage.profile` in `config.json`, reversible via `agent-harness storage migrate --to <profile>`):

| Profile | Tracked in Git | Footprint & Trailers |
| :--- | :---: | :--- |
| `in-repo-tracked` | Yes | `.harness/`, `docs/tasks/`, `Harness-*` commit trailers |
| `in-repo-hidden` | Yes | Config and docs consolidated under `.harness/` |
| `in-repo-untracked` | **No** (Stealth) | Hidden via `.git/info/exclude`; `external-ledger` or `git-notes`; `local-only` leases |
| `external-docs` | Partial | Config in `.harness/`; docs and plans live in an external directory |
| `external-home` | **No** (Stealth) | Zero repo files; all state under `$XDG_DATA_HOME/agent-harness/projects/<slug>/` indexed in `$XDG_CONFIG_HOME/agent-harness/projects.json` |

**Stealth invariants (`in-repo-untracked`, `external-home`):**
- Never modify a pre-existing tracked `AGENTS.md`, `CLAUDE.md`, or `.gitignore`.
- Never write `Harness-*` trailers into commits or pull request bodies (`storage.trailers` uses `external-ledger` or `git-notes`).
- Keep `git status --porcelain` completely clean of harness artifacts.

---

## 1. Work Intake, Declarative Workflows & `guide`

Every change to a guarded path (configured in `<harness_home>/governance.json`) or production/cloud configuration MUST be registered **before** editing files. Urgency never skips registration.

### Level 1 — Optional Declarative Workflows (`workflow` / `item`)

Repositories may define mutable, versioned DAG workflows in `<harness_home>/workflows/<workflow_id>.json` (immutable history under `workflows/history/<id>.v<N>.json`).

- Start a tracked work item: `agent-harness item start --title "<title>" (--workflow <id> | --auto) [--request "<verbatim>"]`
- Follow dynamic stage instructions: `agent-harness guide <ITEM_ID>` (or `agent-harness guide <TASK_ID>` for Level 2 tasks). Always consult `guide` rather than guessing stage rules.
- Evaluate stage gates and transition: `agent-harness item advance <ITEM_ID> [--attest <uri>=<summary>] [--skip --skip-reason "<reason>"]`
- Record human approvals or rejections: `agent-harness item approve <ITEM_ID> --via <cli|chat>` (honors `human_approval.mode`: `chat_or_cli` or `cli_only`) / `agent-harness item reject <ITEM_ID> --reason "<reason>"`
- Reclassify scope cleanly without losing history: `agent-harness item reclassify <ITEM_ID> --to <workflow_id> --reason "<justification>"`

### Level 2 — Parallel Task Board (`add-task`)

```bash
agent-harness add-task --title "<title>" --plan-doc <plan.md> \
  --owned "<path/glob>" --verify "<objective command>" --dod "<criterion>" \
  [--capability L1|L2|L3|L4|L5] [--kind feature|fix|hotfix|ops|chore] \
  [--depends-on <ID>] [--readonly <path>] [--exclusive-resource <tag>] \
  [--repo <alias>] [--cross-repo-ref <repo>@<ref>:<path>] [--request "<verbatim>"]
```

- Each task is a Markdown file (`<tasks_dir>/<ID>.md` with YAML frontmatter + plan body).
- Out-of-band emergency work must be registered retroactively in the same session (`add-task` → `claim --no-worktree` → `verify` → `complete`, plus a `governance.json` exemption referencing the commit prefix `>= 7` hex chars).

---

## 2. Roles

- **Orchestrator** (one per session, any runtime): never edits guarded paths directly. It runs `reap-stale`, registers the runtime menu (`session register-menu`), computes conflict-free waves (`next`), dispatches workers (`dispatch-prompt` or `run-wave`/`reserve-wave`), monitors (`status`/`events`), delivers verified work (`deliver` / `merge` / `sync`), and audits (`audit`).
- **Worker** (one per task): executes exactly one `<ID>` through §3 inside its isolated worktree. Workers never merge, never push unless explicitly instructed, never edit orchestrator-owned paths, and never touch files outside `owned_paths`.

---

## 3. Worker Lifecycle

1. **Claim** — `agent-harness claim <ID> --agent <AGENT> --runtime <RUNTIME> [--session <model>:<effort>] [--grant <grant_id>]`
   - Exit `2` indicates a conflict (owned-path overlap, exclusive resource, unmet dependency, or capability/budget gate rejection). Stop and report.
   - Returns `lease.worktree_path` (`.worktrees/<ID>` on branch `task/<id>`). All edits and commands MUST run inside that directory. For large repositories, sparse worktrees materialize `owned_paths`, `readonly_paths`, and lockfile-hash dependency snapshots automatically; add extra read-only paths via `agent-harness worktree include <ID> <path>`.
2. **Edit** strictly within `owned_paths`. Read `readonly_paths`, the plan doc, and any versioned cross-repo refs (`agent-harness ref resolve <repo>@<ref>:<path>`), but never modify them.
3. **Heartbeat** each cycle (at least every 60–120 s):
   `agent-harness heartbeat <ID> --agent <AGENT> [--iteration] --note "<progress>" [--error-sig <code_id>]`
   - Omit `--iteration` for keepalive-only renewals during long reads/waits; pass `--iteration` once per edit/test cycle.
   - Exit `4` (repeated error loop, iteration cap, or timeout) means stop immediately and call `fail`. Wrap long synchronous commands with `agent-harness exec <ID> --agent <AGENT> -- <cmd>`.
4. **Commit** all owned changes cleanly on `task/<id>` inside the worktree before running `verify`.
5. **Verify** — `agent-harness verify <ID> --agent <AGENT> [--mode local|ci|hybrid] [--ci-workflow <name>] [--push]`
   - Locks execution CWD to the assigned worktree, checks committed (`merge-base..HEAD`) and uncommitted ownership boundaries, executes `verify_commands`, optionally validates external CI checks bound to the exact `head_sha` (`ci` / `hybrid` modes), and writes an HMAC-SHA256 receipt bound to `head_sha`, `tree_sha`, and `ci_evidence`.
6. **Complete** only after `verify` exits `0`: `agent-harness complete <ID> --agent <AGENT> --summary "<factual summary>"`. Any subsequent commit invalidates the receipt (exit `3`).
7. **Fail** when blocked or unable to pass verification: `agent-harness fail <ID> --agent <AGENT> --reason "<root cause>" --error-sig <code_id>`. Prior WIP commits on `task/<id>` are preserved for the escalated retry.

Prose is never proof. Only a passing HMAC-signed receipt from `verify` followed by `complete` counts.

---

## 4. Vendor-Agnostic 2D Capability Routing & Runtime Handshake

Tasks declare semantic complexity `L1`–`L5`, never commercial vendor SKUs. The router (`core/capability.py`, `data/capabilities.json`) maps `(model_class, reasoning_effort)` in O(1) time with zero hardcoded vendor tables:

| Level | Typical Scope | Default Balanced Pairs (`class:effort`) |
| :---: | :--- | :--- |
| `L1` | Configs, docs, shims, boilerplate | `economy:low` → `standard:low` |
| `L2` | Small fixes, straightforward adapters | `economy:high` → `standard:low` |
| `L3` | Feature modules, unit/integration suites | `standard:medium` |
| `L4` | Concurrency, security gates, complex state | `standard:high` → `frontier:medium` |
| `L5` | Cross-cutting architecture, surgical recovery | `frontier:high` → `standard:high` |

### Runtime Capability Handshake (`session register-menu`)

At session start, any runtime or orchestrator advertises its live model, effort, and available subagent selectors into `<state_dir>/runtime-menu-<runtime>.json`:

```bash
agent-harness session register-menu --runtime <RUNTIME> \
  --session-model <model> --session-class <economy|standard|frontier> \
  --session-effort <low|medium|high> [--can-override-effort | --no-override-effort] \
  --selector <name>:<class>[:<effort>]
```

Inspect active menus with `agent-harness session show-menu [--runtime <RUNTIME>] [--json]`, and review read-only empirical selector accuracy with `agent-harness session model-insights [--min-samples <N>] [--json]`.

### Enforcement Rules

- **4-Layer Resolution:** (1) registered `RuntimeMenu`, (2) extensible `SessionIntrospector` (generic env vars & transcript discovery), (3) `.harness/local.json` overrides, (4) universal `inherit`-only fallback (`handshake_recommended: true`).
- **Budget Profiles (`budget` | `balanced` | `quality`):** resolved via `HARNESS_BUDGET_PROFILE` > `.harness/local.json` > `config.json` > `balanced`.
- **Hard Floor & Cost Ceiling:** insufficient sessions fail with `CAPABILITY_INSUFFICIENT` (exit `2`); over-ceiling dispatches fail with `COST_CEILING_EXCEEDED` (exit `2`) unless `--allow-overcost` is explicitly passed.
- **Anti-Drift `DispatchGrant`:** `next` and `dispatch-prompt` issue short-lived HMAC-signed `DispatchGrant`s bound to the live session fingerprint; `claim --grant <id>` rejects expired or drifted sessions (`SESSION_DRIFT_DETECTED`, exit `2`).
- **3-Stage Cognitive Escalation:** retries escalate both capability level (+1/+2 up to `L5`) and prompt discipline (`Direct` → `Diagnostic + Diff/Stderr` → `Surgical Containment`).

---

## 5. Delivery, Hybrid/CI Verification & Remote Sync

Delivery strategies are **explicit** — never silently inferred if unconfigured everywhere (exits `2` with `STRATEGY_REQUIRED`). Precedence: CLI flags > active workflow stage `delivery` block > `config.json` `delivery` block.

- **`local-merge`** (or backwards-compatible `agent-harness merge <ID>`): validates receipt and clean worktree, merges `--no-ff task/<id>` into the protected branch, folds `status: merged` and `merge_commit` into `<ID>.md`, and writes proof per `storage.trailers` (`commit`, `git-notes`, or `external-ledger`).
- **`pull-request`**: pushes branch (when enabled), opens or updates a PR via `DeliveryProvider` (`github://` or `plugin://`), injects stealth-safe **Related Pull Requests** cross-links for multi-repo or sibling PRs, and transitions status to `awaiting_review`, `pr_open` (`--draft`), or `merged` (`--merge-owner harness`). Supports `--dependent-policy wait_for_merge` (default) or `stacked_pr` (`--stacked`).
- **`branch-only`**: pushes the verified branch (if enabled) and marks the task `delivered`.
- **Sync:** `agent-harness sync [--json]` queries `DeliveryProvider.sync_status()`, transitions remotely merged PRs to `merged`, unlocks waiting dependents, and prunes completed worktrees.

---

## 6. Multi-Repo Workspaces (Zero Extra Git Control-Plane Repo)

Coordinate sibling or scattered Git repositories without creating a parent `.git` repository:

- **Workspace modes:** parent-folder (`<parent>/.harness/workspace.json`) or virtual (`$XDG_DATA_HOME/agent-harness/workspaces/<name>/workspace.json` indexed in `$XDG_CONFIG_HOME/agent-harness/workspaces.json`).
- **Commands:** `workspace create`, `workspace attach`, `workspace status`, `workspace audit`.
- **Repo-scoped ownership:** tasks with `--repo <alias>` scope `owned_paths` to `(repo, path)`, so identical paths across different repositories never falsely collide.
- **Strictly versioned cross-repo refs:** `--cross-repo-ref <repo>@<ref>:<path>` resolved via `agent-harness ref resolve <repo>@<ref>:<path> [--materialize]`. Uses `git show <resolved_sha>:<path>` (immune to the checked-out branch) and flags `CROSS_REPO_REF_DRIFT` when the target ref moves.

---

## 7. State, Pluggable Providers & Security Gates

| Artifact | Location | Tracked in Git |
| :--- | :--- | :---: |
| Task board | `<tasks_dir>/<ID>.md` (`markdown://docs/tasks`) | Profile-dependent |
| Workflows & history | `<harness_home>/workflows/<id>.json` & `history/` | Profile-dependent |
| Runtime state, receipts, events, grants, menus, secret (`0600`) | `<git-common-dir>/harness/` (override: `--state-dir` / `HARNESS_STATE_DIR`) | No |
| Machine-local overrides | `<harness_home>/local.json` | No |
| Lease coordination | `git://origin` (`task/<id>` refs, offline/local-only fallback) | Branch refs |

Four abstract Dependency Inversion ports (`core/ports.py`) are resolved via `PluginRegistry` (`providers/registry.py`) in order: CLI flag > env (`HARNESS_BOARD`, `HARNESS_COORDINATOR`, `HARNESS_DELIVERY`, `HARNESS_CI`) > `local.json` > built-in defaults (`markdown://`, `git://`, `github://`, or `plugin://module.path:ClassName`).

---

## 8. Audit, Commit Guard & Conformance

- **`audit [--json]`:** stateless single-pass verification of protected branch history since `audit_since`, merge ownership, receipt/ledger/notes integrity, and checkout cleanliness. Honors `governance.enforcement`: `advisory` (warn, exit `0`), `scoped` (enforce harness-managed work), `strict` (enforce all guarded commits, exit `1` on findings).
- **`guard-commit`:** pre-commit hook blocking guarded commits on the protected branch; chains pre-existing hooks (`pre-commit.pre-harness`) when `respect_existing_hooks: true`. Emergency bypass: `HARNESS_ALLOW_DIRECT_COMMIT=1` followed by retroactive intake (§1).
- **Conformance (`conformance init-sandbox|grade|run|report`):** objectively grades any agent runtime across standardized scenarios `C1`–`C6` using real Git state, HMAC receipts, stealth checks, multi-repo refs, and `RuntimeTelemetryInspector` (zero trust in agent prose).
