# agent-harness

A **universal, vendor-neutral, zero-dependency** orchestration, Git worktree isolation, 2D capability routing, and governance harness for AI coding agents.

Works with **Claude Code**, **Antigravity**, **Codex**, **OpenCode**, **Aider**, **Cursor**, **Goose**, or any custom headless/native agent runtime — using only **Python 3.10+ stdlib** and **Git**.

---

## Why agent-harness?

When multiple AI agents work on the same codebase, three failure modes show up immediately:
1. **File collisions** between parallel agents editing overlapping paths.
2. **"Trust me, tests pass"** prose claims without verifiable execution proof.
3. **Unreviewed direct commits** to `main` that bypass task ownership, verification, or audit trails.

`agent-harness` enforces objective engineering invariants across any repository:

- **Strict Orchestrator / Worker separation:** the orchestrator registers tasks, dispatches conflict-free parallel waves, and merges; each worker runs in an isolated `.worktrees/<ID>` branch (`task/<id>`).
- **Exact Glob Ownership & Exclusive Resources:** AST-level glob overlap detection (`core/glob_match.py`) prevents parallel tasks from touching overlapping files or shared resources (e.g., `db-local`).
- **Cryptographic Verification Receipts:** `verify` locks execution CWD to the assigned worktree, checks committed and uncommitted ownership boundaries, and writes an HMAC-SHA256 receipt bound to both `head_sha` and `tree_sha`.
- **Single-Commit Atomic Merges & Zero-DB State:** `merge` folds `docs/tasks/<ID>.md` (`status: merged`) into a single `--no-ff` commit with Git trailers (`Harness-Task`, `Harness-Verified-Tree`, `Harness-Receipt-HMAC`). Runtime state lives outside the working tree in `<git-common-dir>/harness/`, and a fresh `git clone` reconstructs full task state directly from `docs/tasks/*.md` and Git trailers.
- **2D Capability × Effort Gate (`L1`–`L5`):** tasks declare semantic complexity (`L1`–`L5`), never hardcoded vendor SKUs. Evaluates live sessions (`--session <model>:<effort>` or Antigravity transcript auto-discovery), blocks underprovisioned or over-ceiling claims, issues signed short-lived `DispatchGrant`s, and applies 3-stage cognitive escalation on retries.
- **Pluggable Providers (`PluginRegistry`):** swap task boards (`markdown://docs/tasks`) and lease coordinators (`git://origin`) via CLI flags, env vars, `.harness/local.json`, or `plugin://module:Class` URIs.
- **Fast Worktrees:** automatically symlinks `node_modules` and `.venv` into task worktrees when dependency manifests/lockfiles are unowned.

---

## Installation

Zero third-party Python dependencies — install once globally with `uv`, `pipx`, or `pip`:

```bash
# Using uv (recommended)
uv tool install git+https://github.com/<OWNER>/agent-harness.git

# Using pipx
pipx install git+https://github.com/<OWNER>/agent-harness.git

# Using pip
pip install git+https://github.com/<OWNER>/agent-harness.git
```

Verify installation:

```bash
agent-harness --version
```

---

## Quickstart (Any Git Repository)

Inside any existing or new Git repository:

```bash
cd /path/to/your-project
agent-harness bootstrap --preset auto --runtimes all --commit
```

> Using `--commit` commits the scaffolded files once and tags `harness-baseline` as `audit_since` so `agent-harness audit` is immediately clean on local checkouts, fresh clones, and CI. Omit `--commit` if you prefer to review and commit the generated files manually.

`bootstrap` auto-detects your stack (`node`, `python`, `go`, `rust`, or `generic`) and scaffolds only lightweight, project-specific files (never overwriting existing files unless `--force` is passed):

- `.harness/governance.json` — protected branch, stack-specific `guarded_paths`, `audit_since` anchored at current `HEAD`
- `.githooks/pre-commit` — blocks direct guarded commits on the protected branch (and sets `git config core.hooksPath .githooks`)
- `AGENTS.md` — vendor-neutral agent instructions
- `CLAUDE.md`, `.claude/` — Claude Code agents, slash commands, and hooks (`agent-harness hook ...`)
- `.agents/` — Antigravity hooks and skills (`harness-orchestrator`, `harness-worker`)
- `.github/workflows/harness-governance.yml` — CI plan validation and stateless branch audit
- `docs/tasks/`, `docs/plans/`, and `.gitignore` entries for `.worktrees/` and `.harness/local.json`

Commit the bootstrapped config once (with `HARNESS_ALLOW_DIRECT_COMMIT=1` on an already-initialized repo if needed), then start registering and executing tasks:

```bash
# 1. Register a task (Orchestrator)
agent-harness add-task \
  --title "Add healthcheck endpoint" \
  --plan-doc docs/plans/healthcheck.md \
  --owned "src/health/**" \
  --verify "pytest tests/test_health.py" \
  --dod "GET /health returns 200 JSON"

# 2. Compute next conflict-free parallel wave
agent-harness next --runtime claude_code --json

# 3. Render self-contained worker brief
agent-harness dispatch-prompt T01 --runtime claude_code

# 4. Worker lifecycle (inside isolated .worktrees/T01)
agent-harness claim T01 --agent claude-t01-att1 --runtime claude_code
agent-harness heartbeat T01 --agent claude-t01-att1 --iteration --note "Implemented route"
agent-harness verify T01 --agent claude-t01-att1
agent-harness complete T01 --agent claude-t01-att1 --summary "Added /health with tests"

# 5. Orchestrator atomic merge & audit
agent-harness merge T01
agent-harness audit
```

---

## GitHub Actions Reusable Workflow

Any project using `agent-harness` can enable stateless CI governance in ~10 lines:

```yaml
name: harness-governance

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

permissions:
  contents: read

jobs:
  governance:
    uses: <OWNER>/agent-harness/.github/workflows/governance.yml@v1
    with:
      protected-branch: main
      harness-repo: <OWNER>/agent-harness
      harness-ref: v1
```

Or generate this automatically via:

```bash
agent-harness bootstrap --github-repo <OWNER>/agent-harness --harness-ref v1
```

---

## Key Commands

| Command | Role | Purpose |
| :--- | :--- | :--- |
| `agent-harness bootstrap` | Setup | Scaffold governance, hooks, runtime adapters, and CI |
| `agent-harness add-task` | Orchestrator | Register a task in `docs/tasks/<ID>.md` |
| `agent-harness validate-plan` | Any / CI | Validate task DAG, cycles, and parallel ownership |
| `agent-harness next` | Orchestrator | Compute conflict-free wave + capability-routed selectors |
| `agent-harness dispatch-prompt <ID>` | Orchestrator | Render self-contained worker brief + signed `DispatchGrant` |
| `agent-harness claim <ID>` | Worker | Atomically lease task, enforce capability gate, provision worktree |
| `agent-harness heartbeat <ID>` | Worker | Renew lease TTL and detect repeated-error loops |
| `agent-harness verify <ID>` | Worker | Run `verify_commands` in locked worktree CWD and sign HMAC receipt |
| `agent-harness complete <ID>` | Worker | Hard-gated completion requiring passing HMAC + tree-bound receipt |
| `agent-harness fail <ID>` | Worker / Orch. | Release lease, preserve WIP branch, trigger 3-stage escalation |
| `agent-harness merge <ID>` | Orchestrator | Atomic 1-commit `--no-ff` merge with Git trailers |
| `agent-harness audit` | Orchestrator / CI | Stateless audit of protected branch history and receipts |
| `agent-harness hook <name>` | Runtime | Built-in `session-start`, `claude-session-start`, `claude-subagent-stop` |
| `agent-harness protocol` | Any | Print the bundled normative protocol (`docs/PROTOCOL.md`) |

---

## Local Customization (`.harness/local.json`)

Each developer or machine can add a gitignored `.harness/local.json` to override model classes, selector profiles, cost ceilings, or provider URIs without polluting the repository:

```json
{
  "providers": {
    "board": "markdown://docs/tasks",
    "coordinator": "git://origin"
  },
  "capability": {
    "top_tier_class": "frontier",
    "model_overrides": {
      "my-local-model*": "standard"
    }
  }
}
```

---

## Development & Testing

```bash
python3 -m unittest discover -s tests -v
```

See [docs/PROTOCOL.md](./docs/PROTOCOL.md) for the complete normative specification.

## License

MIT
