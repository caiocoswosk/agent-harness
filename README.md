# agent-harness v2.0.0

A **universal, vendor-neutral, zero-dependency** orchestration, declarative workflow, Git worktree isolation, 2D capability routing, multi-repo coordination, and Git governance harness for AI coding agents.

Works with **Claude Code**, **Antigravity**, **Codex**, **OpenCode**, **Aider**, **Cursor**, **Goose**, or any custom headless/native agent runtime — using only **Python 3.10+ stdlib** and **Git** (`dependencies = []`).

---

## Why `agent-harness`?

When AI coding agents collaborate on a real repository, deterministic engineering guarantees matter more than prompt reminders:

1. **Zero File Collisions:** Exact AST-level glob overlap detection (`core/glob_match.py`) and exclusive-resource locks prevent parallel workers from colliding, while every task executes inside an isolated `.worktrees/<ID>` branch (`task/<id>`).
2. **Cryptographic Verification Receipts (No "Trust Me, Tests Pass"):** `verify` locks CWD to the assigned worktree, checks committed and uncommitted `owned_paths`, runs objective `verify_commands` (plus optional SHA-bound external CI checks in `ci`/`hybrid` mode), and signs an HMAC-SHA256 receipt bound to `head_sha` and `tree_sha`.
3. **5 Storage Profiles & Zero-Footprint Stealth Mode:** Choose `in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, or `external-home` (zero repo files, `.git/info/exclude`, XDG `projects.json`, `external-ledger`/`git-notes`, and global runtime hooks) — reversible via `storage migrate`.
4. **Declarative Mutable Workflows (`workflow` / `item` / `guide`):** Define versioned DAG lifecycles with `file://`, `mcp://`, and `url://` artifact gates, scope guards, live Mermaid `WORKFLOW.md` diagrams, and lossless `reclassify` / `migrate`.
5. **100% Vendor-Agnostic 2D Capability Routing (`L1`–`L5`):** Zero hardcoded commercial model tables. Runtimes advertise live selectors via the Runtime Capability Handshake (`session register-menu`), enforced with budget profiles (`budget` | `balanced` | `quality`), short-lived signed `DispatchGrant`s, 3-stage cognitive escalation, and read-only `session model-insights`.
6. **Explicit PR Delivery, Large-Repo Scaling & Multi-Repo Workspaces:** Deliver via `local-merge`, `pull-request` (including `stacked_pr` and `sync`), or `branch-only`; scale monorepos with adaptive sparse worktrees and lockfile-hash dependency snapshots; coordinate sibling or scattered repositories with zero extra Git repo and strictly versioned `<repo>@<ref>:<path>` refs.
7. **Pluggable Providers & Standardized Conformance (`C1`–`C6`):** Swap `TaskBoardProvider`, `LeaseCoordinator`, `DeliveryProvider`, and `CiProvider` via `plugin://module:Class`, and grade any AI runtime objectively with `agent-harness conformance`.

---

## Installation

Zero third-party Python dependencies — install once globally with `uv`, `pipx`, or `pip`:

```bash
# Using uv (recommended)
uv tool install git+https://github.com/caiocoswosk/agent-harness.git

# Using pipx
pipx install git+https://github.com/caiocoswosk/agent-harness.git

# Using pip
pip install git+https://github.com/caiocoswosk/agent-harness.git
```

Verify installation:

```bash
agent-harness --version
# agent-harness 2.0.0
```

---

## Quickstart (Any Git Repository)

```bash
cd /path/to/your-project

# 1. Read-only inspection (stacks, CI, hooks, existing AGENTS.md, profile recommendation)
agent-harness inspect

# 2. Guided two-phase setup (or one-shot bootstrap --preset auto --runtimes all --commit)
agent-harness setup

# 3. Optional: Register live runtime selectors (Runtime Capability Handshake)
agent-harness session register-menu --runtime claude_code \
  --session-model balanced-coder --session-class standard --session-effort medium \
  --can-override-effort \
  --selector fast:economy:low --selector balanced:standard --selector deep:frontier:high

# 4. Register a task (Orchestrator)
agent-harness add-task \
  --title "Add healthcheck endpoint" \
  --plan-doc docs/plans/healthcheck.md \
  --owned "src/health/**" \
  --verify "python3 -m unittest tests/test_health.py" \
  --dod "GET /health returns 200 JSON"

# 5. Compute conflict-free parallel wave & render worker brief
agent-harness next --runtime claude_code --json
agent-harness dispatch-prompt T01 --runtime claude_code

# 6. Worker lifecycle (inside isolated .worktrees/T01)
agent-harness claim T01 --agent claude-t01-att1 --runtime claude_code
agent-harness heartbeat T01 --agent claude-t01-att1 --iteration --note "Implemented route"
agent-harness verify T01 --agent claude-t01-att1
agent-harness complete T01 --agent claude-t01-att1 --summary "Added /health with tests"

# 7. Orchestrator delivery & stateless audit
agent-harness deliver T01 --strategy local-merge   # or --strategy pull-request
agent-harness audit
```

---

## Documentation Index

Browse the complete [v2.0 Documentation Hub](./docs/README.md):

| Section | Key Documents |
| :--- | :--- |
| **Getting Started** | [5-Minute Quickstart](./docs/getting-started/quickstart.md) · [How It Works](./docs/getting-started/how-it-works.md) · [Core Concepts](./docs/getting-started/concepts.md) |
| **Guides** | [Greenfield & Brownfield Setup](./docs/guides/setup-greenfield-brownfield.md) · [Storage & Stealth Mode](./docs/guides/storage-and-stealth-mode.md) · [Custom Workflows](./docs/guides/custom-workflows.md) · [PR & CI Verification](./docs/guides/pr-and-ci-verification.md) · [Large Repositories](./docs/guides/large-repositories.md) · [Multi-Repo Workspaces](./docs/guides/multi-repo-workspaces.md) |
| **Runtimes** | [Claude Code](./docs/guides/runtimes/claude-code.md) · [Antigravity](./docs/guides/runtimes/antigravity.md) · [Headless & Custom CLIs](./docs/guides/runtimes/headless-and-custom.md) |
| **Architecture** | [Overview](./docs/architecture/overview.md) · [Security Model](./docs/architecture/security-model.md) · [Capability Routing](./docs/architecture/capability-routing.md) · [Provider Plugins](./docs/architecture/provider-plugins.md) · [Conformance Testing](./docs/architecture/conformance-testing.md) |
| **Reference** | [CLI Reference](./docs/reference/cli-reference.md) · [Schemas](./docs/reference/schemas.md) · [Troubleshooting](./docs/reference/troubleshooting.md) · [Normative PROTOCOL.md](./docs/PROTOCOL.md) |
| **ADRs** | [0001 Zero-DB State](./docs/adr/0001-zero-db-git-native-state.md) · [0002 Mutable Workflows](./docs/adr/0002-declarative-mutable-workflows.md) · [0003 Stealth Storage](./docs/adr/0003-stealth-and-untracked-storage-profiles.md) · [0004 Sparse Worktrees](./docs/adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md) · [0005 Multi-Repo](./docs/adr/0005-multi-repo-without-control-plane-repo.md) |

---

## Key Command Groups

| Command | Role | Purpose |
| :--- | :--- | :--- |
| `inspect` / `setup` / `bootstrap` / `doctor` | Setup | Read-only repo analysis, two-phase onboarding, scaffolding, and live diagnostics |
| `storage status` / `storage migrate` | Storage | Inspect layout or atomically migrate among the 5 storage profiles |
| `workflow` / `item` / `guide` | Workflows | Manage versioned DAG workflows, Mermaid `WORKFLOW.md`, work items, and dynamic briefs |
| `session register-menu` / `show-menu` / `model-insights` | Capability | Runtime Capability Handshake and read-only empirical selector telemetry |
| `add-task` / `validate-plan` / `next` / `dispatch-prompt` | Orchestrator | Register tasks, check DAG/ownership safety, compute waves, and issue `DispatchGrant`s |
| `claim` / `heartbeat` / `verify` / `complete` / `fail` / `exec` | Worker | Isolated worktree lifecycle, CWD-locked local/CI/hybrid verification, and HMAC receipts |
| `deliver` / `merge` / `sync` / `audit` / `guard-commit` | Delivery & Gov. | Explicit merge/PR/branch delivery, remote PR sync, pre-commit guard, and stateless audit |
| `worktree include` / `deps gc` | Large Repos | Read-only sparse materialization and lockfile-hash dependency snapshot GC |
| `workspace` / `ref resolve` | Multi-Repo | Parent-folder/virtual workspaces and strictly versioned `<repo>@<ref>:<path>` refs |
| `conformance init-sandbox` / `grade` / `run` / `report` | Conformance | Standardized `C1`–`C6` sandboxes, objective grader, telemetry inspector, and parity report |
| `hook` / `install-runtime-hooks` / `session-brief` / `protocol` | Runtime | Built-in Claude Code & Antigravity hook adapters, global installation, and bundled spec |

---

## Development & Testing

```bash
PYTHONPATH="$(pwd)/src" python3 -m unittest discover -s tests -v
```

Living documentation sync (CLI subcommands, zero broken relative links, and strictly valid JSON schema blocks):

```bash
PYTHONPATH="$(pwd)/src" python3 -m unittest tests/test_docs_sync.py -v
```

## License

MIT
