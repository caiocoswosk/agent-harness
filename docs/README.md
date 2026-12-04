# agent-harness Documentation

Welcome to the official documentation for **agent-harness** — a universal, vendor-neutral, zero-dependency orchestration, Git worktree isolation, 2D capability routing, and Git governance harness for AI coding agents.

All runtime functionality uses **Python 3.10+ stdlib** and **Git** only (`dependencies = []`).

---

## Documentation Map by Audience

```mermaid
flowchart LR
    START["Who are you?"] --> NU["New Users"]
    START --> PE["Production Engineers"]
    START --> AR["Architects & Contributors"]
    START --> AI["AI Coding Agents"]

    NU --> QS["getting-started/quickstart.md"]
    NU --> HW["getting-started/how-it-works.md"]
    NU --> CC["getting-started/concepts.md"]

    PE --> ST["guides/storage-and-stealth-mode.md"]
    PE --> CL["reference/cli-reference.md"]
    PE --> SC["reference/schemas.md"]

    AR --> A1["adr/0001-zero-db-git-native-state.md"]
    AR --> A3["adr/0003-stealth-and-untracked-storage-profiles.md"]
    AR --> PL["plans/v2-phase-a.md"]

    AI --> PR["PROTOCOL.md"]
```

### 1. New Users (Getting Started)

Understand what `agent-harness` solves, how the Orchestrator/Worker model works, and run your first audited task merge in five minutes.

- [5-Minute Quickstart](./getting-started/quickstart.md) — Inspect a repository, bootstrap governance, run a task through `claim` → `verify` → `complete` → `merge`, and verify with `audit`.
- [How It Works](./getting-started/how-it-works.md) — End-to-end architecture flowchart, Orchestrator/Worker sequence diagram, and core glossary.
- [Core Concepts](./getting-started/concepts.md) — Orchestrator vs. Worker separation, conflict-free Waves, Exact Glob Ownership, Leases, HMAC Verification Receipts, Storage Profiles, and the Governance Enforcement Ladder.

### 2. Production Engineers (Guides & Operations)

Configure `agent-harness` for team repositories or personal zero-footprint workflows, inspect live environments, and validate configurations.

- [Storage Profiles & Stealth Mode](./guides/storage-and-stealth-mode.md) — Choose among all 5 storage profiles (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`), configure `.git/info/exclude`, XDG `projects.json`, `external-ledger` / `git-notes`, `local-only` leases, `AGENTS.md` coexistence, global runtime hooks, and reversible `storage migrate`.
- [CLI Reference](./reference/cli-reference.md) — Complete reference for every subcommand, nested subcommand, global flag, environment variable, and exit code (`0`–`4`).
- [Configuration & Artifact Schemas](./reference/schemas.md) — Validated schemas and examples for `config.json` (v2), `governance.json`, `local.json`, `capabilities.json`, XDG `projects.json`, and Markdown task frontmatter (`docs/tasks/<ID>.md`).

### 3. Architects & Contributors

Explore the design rationale behind zero-database Git-native state, stealth storage isolation, and the v2 rollout plan.

- [ADR 0001: Zero-DB Git-Native State](./adr/0001-zero-db-git-native-state.md) — Why task definitions live in Markdown, leases live on Git refs, runtime state lives in `<git-common-dir>/harness/`, and fresh clones reconstruct full audit state.
- [ADR 0003: Stealth and Untracked Storage Profiles](./adr/0003-stealth-and-untracked-storage-profiles.md) — How the 5 storage profiles, `.git/info/exclude`, XDG `projects.json`, `external-ledger`, and global hooks enable zero-footprint adoption.
- [Phase A Implementation Plan](./plans/v2-phase-a.md) — Specification for `ProjectLayout`, `ProjectResolver`, `inspect`, `doctor`, governance modes, and living documentation.

### 4. AI Coding Agents (Normative Spec)

- [Harness Protocol (v2)](./PROTOCOL.md) — Concise, token-efficient normative specification consumed by AI agents and runtime adapters.

---

## v2.0 Documentation Roadmap (Upcoming Phases)

The documentation grows alongside each v2 implementation phase:

- **Phase B (Mutable Workflows & Flowcharts):** `guides/custom-workflows.md`, `guides/setup-greenfield-brownfield.md`, and `adr/0002-declarative-mutable-workflows.md` (planned).
- **Phase C (PR Delivery & Hybrid/CI Verification):** `guides/pr-and-ci-verification.md` (planned).
- **Phase D (Adaptive Large Repositories):** `guides/large-repositories.md` and `adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md` (planned).
- **Phase E (Multi-Repo Workspaces):** `guides/multi-repo-workspaces.md` and `adr/0005-multi-repo-without-control-plane-repo.md` (planned).
- **Phase F (Architecture Deep Dives & Runtime Guides):** `architecture/*`, `guides/runtimes/*`, and `reference/troubleshooting.md` (planned).
