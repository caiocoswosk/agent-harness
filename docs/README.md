# agent-harness v2.0 Documentation

Welcome to the official documentation for **agent-harness v2.0.0** — a universal, vendor-neutral, zero-dependency orchestration, declarative workflow, Git worktree isolation, 2D capability routing, multi-repo workspace, and Git governance harness for AI coding agents.

All runtime functionality uses **Python 3.10+ stdlib** and **Git** only (`dependencies = []`).

---

## Documentation Map by Audience

```mermaid
flowchart LR
    START["Who are you?"] --> NU["New Users"]
    START --> PE["Production Engineers"]
    START --> RT["Runtime Operators"]
    START --> AR["Architects & Contributors"]
    START --> AI["AI Coding Agents"]

    NU --> QS["getting-started/quickstart.md"]
    NU --> HW["getting-started/how-it-works.md"]
    NU --> CC["getting-started/concepts.md"]

    PE --> SG["guides/setup-greenfield-brownfield.md"]
    PE --> ST["guides/storage-and-stealth-mode.md"]
    PE --> CW["guides/custom-workflows.md"]
    PE --> PRG["guides/pr-and-ci-verification.md"]
    PE --> LR["guides/large-repositories.md"]
    PE --> MR["guides/multi-repo-workspaces.md"]

    RT --> RC["guides/runtimes/claude-code.md"]
    RT --> RA["guides/runtimes/antigravity.md"]
    RT --> RH["guides/runtimes/headless-and-custom.md"]
    RT --> TR["reference/troubleshooting.md"]

    AR --> AO["architecture/overview.md"]
    AR --> AS["architecture/security-model.md"]
    AR --> AC["architecture/capability-routing.md"]
    AR --> AP["architecture/provider-plugins.md"]
    AR --> AF["architecture/conformance-testing.md"]

    AI --> PR["PROTOCOL.md"]
    AI --> CL["reference/cli-reference.md"]
    AI --> SC["reference/schemas.md"]
```

---

## 1. Getting Started (New Users)

Understand what `agent-harness` solves, how Orchestrator/Worker separation works, and run your first audited task merge in five minutes.

- [5-Minute Quickstart](./getting-started/quickstart.md) — Inspect a repository, bootstrap governance, run a task through `claim` → `verify` → `complete` → `merge`, and verify with `audit`.
- [How It Works](./getting-started/how-it-works.md) — End-to-end architecture flowchart, Orchestrator/Worker sequence diagram, and core glossary.
- [Core Concepts](./getting-started/concepts.md) — Orchestrator vs. Worker separation, conflict-free Waves, Exact Glob Ownership, Leases, HMAC Verification Receipts, Storage Profiles, and the Governance Enforcement Ladder.

---

## 2. Operational Guides (Production Engineers)

Configure `agent-harness` for greenfield, brownfield, stealth, monorepo, PR/CI, and multi-repo engineering teams.

- [Greenfield & Brownfield Setup](./guides/setup-greenfield-brownfield.md) — Two-phase `inspect` → `setup` onboarding, enforcement ramp-up, and safe hook chaining.
- [Storage Profiles & Stealth Mode](./guides/storage-and-stealth-mode.md) — All 5 storage profiles (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`), `.git/info/exclude`, XDG `projects.json`, `external-ledger` / `git-notes`, `AGENTS.md` coexistence, global runtime hooks, and reversible `storage migrate`.
- [Custom & Mutable Workflows](./guides/custom-workflows.md) — Declarative versioned DAG workflows (`workflow.json`), Level 1 work items (`item start --auto`, `advance`, `approve`, `reclassify`), `file://`/`mcp://`/`url://` artifacts, `guide`, live Mermaid `WORKFLOW.md`, `grandfather`/`migrate`, and `workflow insights`.
- [PR Delivery & Hybrid/CI Verification](./guides/pr-and-ci-verification.md) — Explicit delivery strategies (`local-merge`, `pull-request`, `branch-only`), `stacked_pr` vs `wait_for_merge`, `local`/`ci`/`hybrid` SHA-bound `ci_evidence`, and remote `sync`.
- [Large Repositories & Monorepos](./guides/large-repositories.md) — Adaptive sparse worktrees, read-only `worktree include`, immutable lockfile-hash dependency snapshots, and `deps gc`.
- [Multi-Repo Workspaces](./guides/multi-repo-workspaces.md) — Parent-folder and virtual multi-repo workspaces (zero extra Git repo), repo-scoped ownership, strictly versioned `<repo>@<ref>:<path>` resolution, drift detection, and coordinated PR cross-linking.

---

## 3. Runtime Integration Guides

Configure native hooks, skills, subagent dispatch rules, and the Runtime Capability Handshake (`session register-menu`) for your AI coding tool:

- [Claude Code Guide](./guides/runtimes/claude-code.md) — Per-repo and global hooks, agents, slash commands, subagent isolation, and capability handshake.
- [Antigravity Guide](./guides/runtimes/antigravity.md) — Skills, global hooks, `Workspace: inherit`, JSONL transcript auto-discovery, and capability handshake.
- [Headless & Custom Runtimes Guide](./guides/runtimes/headless-and-custom.md) — Codex, OpenCode, Aider, Cursor, `HARNESS_RUNNER_CMD`, `local.json` runner profiles, `exec`, and headless conformance evaluation.

---

## 4. Architecture Deep Dives

Internal design of the hexagonal core, cryptographic security model, vendor-agnostic capability router, provider plugin contract, and 3-layer conformance testing system:

- [Architecture Overview](./architecture/overview.md) — Hexagonal `core/` vs. `providers/` vs. `hooks/` vs. `cli.py`, shared `<git-common-dir>/harness/` state separation, and concurrency model.
- [Security Model & Threat Analysis](./architecture/security-model.md) — Threat matrix, tree-bound HMAC receipts + `ci_evidence`, CWD locking, `external-ledger`/`git-notes`, pre-commit chaining, and stateless `audit`.
- [2D Capability Routing & Handshake](./architecture/capability-routing.md) — `L1`–`L5` × `(economy|standard|frontier) x (low|medium|high)`, zero hardcoded vendor tables, `session register-menu`, `DispatchGrant` anti-drift, budget profiles, 3-stage escalation, and `session model-insights`.
- [Writing Provider Plugins](./architecture/provider-plugins.md) — Implementing custom `TaskBoardProvider`, `LeaseCoordinator`, `DeliveryProvider`, and `CiProvider` backends via `plugin://module.path:ClassName`.
- [Conformance Testing Architecture](./architecture/conformance-testing.md) — Layer 1 (`$0` CI contract tests + Blind Agent E2E), Layer 2 (`doctor`), and Layer 3 (Conformance Suite `C1`–`C6` + `RuntimeTelemetryInspector` + parity matrix).

---

## 5. Reference & Normative Specification

- [CLI Reference](./reference/cli-reference.md) — Every top-level and nested subcommand, flag, environment variable, and exit code (`0`–`4`) — verified automatically by `tests/test_docs_sync.py`.
- [Configuration & Artifact Schemas](./reference/schemas.md) — Strictly validated JSON and frontmatter schemas for `config.json`, `governance.json`, `local.json`, `capabilities.json`, `projects.json`, task Markdown, `workflow.json`, `WorkItem`, `VerificationReceipt`, delivery/verification config, `runtime-menu.json`, and `workspace.json`.
- [Troubleshooting & Error Codes](./reference/troubleshooting.md) — Root causes and fixes for stale leases, `CWD_LOCKED`, `CAPABILITY_INSUFFICIENT`, `COST_CEILING_EXCEEDED`, `SESSION_DRIFT_DETECTED`, `CROSS_REPO_REF_DRIFT`, Husky hook conflicts, and stealth leak remediation.
- [Harness Protocol v2.0 (Normative Spec)](./PROTOCOL.md) — Token-efficient normative protocol consumed directly by AI agents (`agent-harness protocol`).

---

## 6. Architecture Decision Records (ADRs) & v2 Plans

- [ADR 0001: Zero-DB Git-Native State](./adr/0001-zero-db-git-native-state.md)
- [ADR 0002: Declarative Mutable Workflows](./adr/0002-declarative-mutable-workflows.md)
- [ADR 0003: Stealth and Untracked Storage Profiles](./adr/0003-stealth-and-untracked-storage-profiles.md)
- [ADR 0004: Adaptive Sparse Worktrees and Dependency Snapshots](./adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md)
- [ADR 0005: Multi-Repo Coordination Without a Control-Plane Repo](./adr/0005-multi-repo-without-control-plane-repo.md)
- [v2 Phase A Plan](./plans/v2-phase-a.md)
- [v2 Phases B–F Plan](./plans/v2-phases-b-to-f.md)
