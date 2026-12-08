# Architecture Overview

`agent-harness` v2.0 is built as a **zero-dependency hexagonal (Ports & Adapters) architecture** using only **Python 3.10+ stdlib** and **Git**. All orchestration invariants, security gates, declarative workflows, capability routing, and conformance grading live inside pure domain modules (`core/`), completely decoupled from task boards, lease stores, hosting platforms, CI engines, and AI coding agent runtimes.

---

## High-Level Hexagonal Architecture

```mermaid
flowchart TB
    subgraph Runtimes["AI Agent Runtimes & Humans"]
        CC["Claude Code<br/>(hooks, agents, slash cmds)"]
        AGY["Antigravity<br/>(hooks, skills, transcripts)"]
        HL["Headless / Custom CLIs<br/>(Codex, OpenCode, Aider, Cursor)"]
        CI["CI Pipelines<br/>(GitHub Actions / Custom)"]
    end

    subgraph Entrypoints["Entrypoints & Adapters"]
        CLI["cli.py<br/>(Command Router & JSON/Text I/O)"]
        HOOKS["hooks/<br/>(session_start, claude_session_start,<br/>claude_subagent_stop)"]
        BOOT["bootstrap.py & templates/<br/>(Project & Hook Scaffolder)"]
    end

    subgraph Core["Hexagonal Core (src/agent_harness/core/)"]
        PORTS["ports.py<br/>(Domain Models + 4 Abstract Protocols)"]
        LAY["layout.py<br/>(5 Storage Profiles & ProjectResolver)"]
        WF["workflows.py / artifacts.py<br/>workflow_diagram.py / workflow_insights.py"]
        CAP["capability.py<br/>(2D L1-L5 Router, Handshake, Grants)"]
        SEC["security.py & glob_match.py<br/>(HMAC Receipts, CWD Lock, AST Globs)"]
        DEL["delivery.py & ci_verify.py<br/>(Merge, PR, Stacked PR, Hybrid CI)"]
        WS["workspace.py<br/>(Multi-Repo & <repo>@<ref>:<path>)"]
        CONF["conformance.py / doctor.py / inspect_repo.py / runner.py"]
    end

    subgraph Providers["Pluggable Providers (src/agent_harness/providers/)"]
        REG["registry.py<br/>(URI & plugin:// Loader)"]
        MB["markdown_board.py<br/>(markdown://docs/tasks)"]
        GL["git_branch_lease.py<br/>(git://origin & local-only)"]
        GH["github_delivery.py<br/>(github:// PR & Actions CI)"]
        EXT["External Plugins<br/>(plugin://module:Class)"]
    end

    Runtimes --> CLI
    Runtimes --> HOOKS
    CLI --> Core
    HOOKS --> Core
    BOOT --> Core
    Core --> PORTS
    PORTS --> REG
    REG --> MB
    REG --> GL
    REG --> GH
    REG --> EXT
```

---

## Layer Responsibilities

### 1. Hexagonal Core (`src/agent_harness/core/`)

Every module in `core/` depends strictly on Python stdlib, Git subprocesses, and the frozen domain models/Protocols in `core/ports.py`. Core modules never import concrete provider adapters directly.

| Module | Responsibility |
| :--- | :--- |
| `ports.py` | Immutable domain value objects (`TaskSpec`, `LeaseRecord`, `DispatchGrant`, `VerificationReceipt`, `AuditFinding`, `ArtifactRef`, `ArtifactAttestation`, `DeliveryResult`, `CiCheckResult`, `RuntimeMenu`) and 4 `@runtime_checkable` Protocols (`TaskBoardProvider`, `LeaseCoordinator`, `DeliveryProvider`, `CiProvider`). |
| `layout.py` | 5 storage profiles (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`), XDG `projects.json` registry, `ProjectResolver`, `.git/info/exclude`, `external-ledger`/`git-notes`, and atomic `storage migrate`. |
| `glob_match.py` | Exact AST-based glob matching and `owned_paths` overlap detection (`owned_sets_overlap`), plus crash-safe atomic JSON/text writes (`tempfile` + `fsync` + `os.replace`). |
| `security.py` | Tree-bound HMAC-SHA256 verification receipts (`build_receipt`, `validate_receipt`), strict worktree CWD locking, ownership boundary checks, and stateless protected-branch auditing. |
| `capability.py` | 100% vendor-agnostic 2D (`model_class x reasoning_effort`) capability router, Runtime Capability Handshake (`runtime-menu-<runtime>.json`), budget profiles (`budget`/`balanced`/`quality`), signed `DispatchGrant` anti-drift verification, 3-stage escalation, and read-only `analyze_model_insights`. |
| `workflows.py` | Level 1 mutable, versioned DAG workflows (`workflows/<id>.json` + immutable `workflows/history/<id>.v<N>.json`), `WorkItemStore`, request auto-classification, scope guards, `reclassify`, `grandfather`/`migrate`, and dynamic `guide` rendering. |
| `artifacts.py` | Location-agnostic artifact URI validation (`file://`, `mcp://`, `url://`) and structured `ArtifactAttestation` checks. |
| `workflow_diagram.py` | Compiles any workflow version into Mermaid flowcharts and living `WORKFLOW.md` documentation with optional `--live` work-item status overlays. |
| `workflow_insights.py` | Read-only analysis of local `events.jsonl` and work-item history to surface advisory workflow refinements. |
| `delivery.py` | Explicit delivery policy resolution (`local-merge`, `pull-request`, `branch-only`), stealth scrubbing, stacked PR resolution, and remote PR sync transitions. |
| `ci_verify.py` | `local`, `ci`, and `hybrid` verification orchestration embedding SHA-bound `ci_evidence` inside signed receipts. |
| `workspace.py` | Multi-repo coordination (parent-folder or virtual workspace, zero extra Git repo), repo-scoped ownership checks, strictly versioned `<repo>@<ref>:<path>` resolution via `git show`, `CROSS_REPO_REF_DRIFT` detection, and coordinated PR cross-linking. |
| `inspect_repo.py` | Read-only repository inspector detecting stacks, commit age, CI workflows, existing hooks, and `AGENTS.md`/`CLAUDE.md` conflicts. |
| `doctor.py` | Live environment diagnostics verifying Python/Git versions, active hooks, worktrees, state directory health, and stealth leak hygiene. |
| `runner.py` | Headless external CLI execution (`HARNESS_RUNNER_CMD` / `local.json` profiles), background lease heartbeats, exclusive-resource overlap checks, and `session-brief` rendering. |
| `conformance.py` | Standardized conformance suite (`C1`–`C6`), disposable sandbox generator, objective grader, `RuntimeTelemetryInspector`, headless runner, and Markdown parity report renderer. |

### 2. Pluggable Providers (`src/agent_harness/providers/`)

Providers implement the 4 Protocols in `core/ports.py` and are resolved at runtime through `PluginRegistry` (`providers/registry.py`):

- **`MarkdownBoardProvider` (`markdown://docs/tasks`)**: zero-DB task board storing one YAML-frontmatter Markdown file per task (`docs/tasks/<ID>.md`).
- **`GitBranchLeaseCoordinator` (`git://origin`)**: distributed Compare-And-Swap (CAS) locking over Git branch refs (`task/<id>`) with automatic offline and `local-only` fallback.
- **`GitHubDeliveryProvider` & `GitHubCiProvider` (`github://`)**: pull-request creation/sync and GitHub Actions check inspection via the `gh` CLI without Python HTTP dependencies.
- **External Plugins (`plugin://module.path:ClassName`)**: dynamic import + structural Protocol validation for Linear, Jira, GitLab, Buildkite, Notion, or internal enterprise systems.

See [Writing Provider Plugins](./provider-plugins.md) for full implementation guidelines.

### 3. Runtime Hooks & CLI (`src/agent_harness/hooks/`, `src/agent_harness/cli.py`)

- **`cli.py`** exposes a single consistent command surface across interactive sessions, native subagents, headless runners, and CI jobs, with deterministic exit codes (`0` success, `1` error/verification fail, `2` lock/capability/policy conflict, `3` hard completion gate rejection, `4` anti-stall/loop stop).
- **`hooks/`** translates `agent-harness` state into native JSON hook protocols for Antigravity (`session-start`) and Claude Code (`claude-session-start`, `claude-subagent-stop`), supporting both per-repo and user-global (`install-runtime-hooks --global`) installations.

---

## State Separation & Concurrency Model

```mermaid
flowchart LR
    subgraph Repo["Git Working Tree (Main Checkout)"]
        DOCS["docs/tasks/<ID>.md<br/>(or external/untracked)"]
        CFG[".harness/config.json<br/>governance.json & workflows/"]
    end

    subgraph Common["Shared Git Common Dir (<git-common-dir>/harness/)"]
        LOCK[".lock (fcntl advisory lock)"]
        STATE["state.json & STATUS.md"]
        EV["events.jsonl"]
        SEC["secret (0600 HMAC key)"]
        REC["receipts/<ID>-attempt-<N>.json"]
        GR["grants/<ID>.json"]
        MENU["runtime-menu-<rt>.json"]
        DEPS["deps/<lockfile-hash>/"]
    end

    subgraph Worktrees["Isolated Task Worktrees"]
        W1[".worktrees/T01 (branch task/t01)"]
        W2[".worktrees/T02 (branch task/t02)"]
    end

    Repo <--> Common
    W1 <--> Common
    W2 <--> Common
```

- **Shared `<git-common-dir>/harness/`**: both the main checkout and every linked `.worktrees/<ID>` resolve the same runtime state directory via `git rev-parse --git-common-dir` (or `--state-dir` / `HARNESS_STATE_DIR`).
- **Crash-safe persistence**: state mutations are serialized with `fcntl` file locking (`.lock`) and written atomically (`tempfile` → `fsync` → `os.replace`).
- **Zero-DB reconstruction**: a fresh `git clone` reconstructs completed/merged task state directly from `<tasks_dir>/*.md` and Git trailers (`commit`, `git-notes`, or `external-ledger`).

---

## Related Architecture & Reference Docs

- [Security Model & Threat Analysis](./security-model.md)
- [2D Capability Routing & Handshake](./capability-routing.md)
- [Writing Provider Plugins](./provider-plugins.md)
- [Conformance Testing Architecture](./conformance-testing.md)
- [ADR 0001: Zero-DB Git-Native State](../adr/0001-zero-db-git-native-state.md)
- [ADR 0002: Declarative Mutable Workflows](../adr/0002-declarative-mutable-workflows.md)
- [ADR 0003: Stealth & Untracked Storage Profiles](../adr/0003-stealth-and-untracked-storage-profiles.md)
- [ADR 0004: Adaptive Sparse Worktrees & Dep Snapshots](../adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md)
- [ADR 0005: Multi-Repo Without Control-Plane Repo](../adr/0005-multi-repo-without-control-plane-repo.md)
