# How It Works

`agent-harness` separates **planning & governance** (the Orchestrator) from **isolated execution & proof** (Workers), backed by Git-native state and cryptographic verification receipts.

---

## Architecture Flowchart

```mermaid
flowchart TB
    USER["User / Product Request"] --> ORCH["Orchestrator (Protected Branch)"]

    subgraph Intake["1. Work Intake & Planning"]
        ORCH -->|"add-task"| BOARD["Task Board (docs/tasks/<ID>.md)"]
        ORCH -->|"validate-plan"| DAG["DAG & Ownership Validator"]
        ORCH -->|"next"| WAVE["Conflict-Free Wave + Capability Router (L1-L5)"]
    end

    subgraph Isolation["2. Worker Execution (Isolated Worktree)"]
        WAVE -->|"dispatch-prompt + DispatchGrant"| CLAIM["claim <ID>"]
        CLAIM --> WT[".worktrees/<ID> on task/<id>"]
        WT --> EDIT["Edit strictly within owned_paths"]
        EDIT --> HB["heartbeat (TTL renewal + loop guard)"]
        HB --> COMMIT["git commit on task/<id>"]
        COMMIT --> VERIFY["verify <ID> (CWD-locked + HMAC receipt)"]
        VERIFY --> COMP["complete <ID> (hard receipt gate)"]
    end

    subgraph Governance["3. Atomic Merge & Audit"]
        COMP --> MERGE["merge <ID> (--no-ff + trailers/ledger)"]
        MERGE --> MAIN["Protected Branch (main)"]
        HOOK["pre-commit (guard-commit)"] --> MAIN
        MAIN --> AUDIT["audit (single-pass Git verification)"]
    end
```

---

## Orchestrator & Worker Sequence

```mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant CLI as agent-harness CLI
    participant W as Worker (.worktrees/T01)
    participant G as Git / State Dir

    O->>CLI: add-task --owned "src/app/**" --verify "pytest"
    CLI->>G: Write docs/tasks/T01.md (status: pending)

    O->>CLI: next --runtime claude_code --json
    CLI-->>O: Ready wave [T01] + selector & capability level

    O->>CLI: dispatch-prompt T01
    CLI-->>O: Compact brief + signed DispatchGrant

    W->>CLI: claim T01 --agent w1 --runtime claude_code
    CLI->>G: Acquire lease on task/T01 + create .worktrees/T01
    CLI-->>W: Lease JSON + worktree_path

    loop Edit & Test Cycle
        W->>W: Edit & test inside .worktrees/T01
        W->>CLI: heartbeat T01 --agent w1 [--iteration]
        CLI->>G: Renew lease expires_at & check loop guard
    end

    W->>G: git commit on task/T01
    W->>CLI: verify T01 --agent w1
    CLI->>G: Check ownership diff & run verify_commands
    CLI->>G: Sign HMAC receipt (head_sha + tree_sha)
    CLI-->>W: Exit 0 (receipt written)

    W->>CLI: complete T01 --agent w1 --summary "..."
    CLI->>G: Validate HMAC receipt matches HEAD & tree_sha
    CLI-->>W: Task status -> done

    O->>CLI: merge T01
    CLI->>G: Verify receipt + merge --no-ff + record proof
    O->>CLI: audit
    CLI-->>O: Clean (exit 0)
```

---

## Storage & Resolution Layer (`ProjectResolver`)

Whenever any CLI command or runtime hook runs inside a directory, `ProjectResolver` locates the project's active `ProjectLayout`:

1. Canonicalize `repo_root` via `git rev-parse --git-common-dir` (so subdirectories and linked worktrees resolve identically).
2. Check `<repo_root>/.harness/config.json`.
3. Check `$XDG_CONFIG_HOME/agent-harness/projects.json` by exact `repo_root`.
4. Fallback to XDG `projects.json` by `remote_fingerprint` (SHA-256 of normalized `origin` URL, or root commit SHA) so moved checkouts stay linked.
5. Legacy v1 fallback if `.harness/governance.json`, `.harness/tasks.json`, or `docs/tasks/` exists.

---

## Glossary

| Term | Definition |
| :--- | :--- |
| **Orchestrator** | The single coordinating agent (or human operator) on the protected branch. Registers tasks, schedules waves, merges `done` branches, and runs `audit`. Never edits guarded paths directly. |
| **Worker** | An execution agent bound to a single task `<ID>` inside an isolated worktree `.worktrees/<ID>` (branch `task/<id>`). Never merges or edits outside `owned_paths`. |
| **Wave** | A set of ready tasks computed by `next` whose `depends_on` are all `merged`/`done`, whose `owned_paths` do not overlap, and whose `exclusive_resources` are disjoint. |
| **Owned Paths (`owned_paths`)** | Glob patterns declaring every file a task is permitted to create, modify, or delete. Enforced at `claim`, `verify`, `complete`, `merge`, and `audit`. |
| **Lease** | Time-bounded ownership lock held by an `<AGENT>` on `task/<id>` (with `expires_at` renewed by `heartbeat` and `hard_deadline` bounded by `timeout_sec`). |
| **Verification Receipt** | JSON artifact signed with HMAC-SHA256 using `<git-common-dir>/harness/secret` (`0600`), binding `task_id`, `attempt`, `head_sha`, `tree_sha`, `commands`, and `exit_codes`. |
| **Capability Level (`L1`–`L5`)** | Vendor-neutral 2D complexity scale mapped by `core/capability.py` to `(model_class, reasoning_effort)` pairs (`economy`, `standard`, `frontier` × `low`, `medium`, `high`). |
| **DispatchGrant** | Short-lived HMAC-signed token binding a `next`/`dispatch-prompt` capability decision to a live session fingerprint before `claim`. |
| **Storage Profile** | One of 5 layout modes (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`) controlling Git visibility, trailer storage, and lease sync. |
| **Enforcement Ladder** | Three governance modes (`advisory`, `scoped`, `strict`) controlling how `guard-commit` and `audit` treat unmapped changes on the protected branch. |
| **External Ledger** | Append-only `ledger.jsonl` inside `state_dir` used by `external-ledger` trailer mode to record verified `commit_sha ↔ task_id ↔ tree_sha ↔ receipt_hmac` mappings without Git commit trailers. |
