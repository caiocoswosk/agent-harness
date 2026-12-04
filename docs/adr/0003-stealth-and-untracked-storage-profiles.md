# ADR 0003: Stealth and Untracked Storage Profiles

- **Status:** Accepted
- **Date:** 2026-12-04
- **Scope:** Phase A (`V2-01`–`V2-04`)

---

## Context

In many real-world repositories (enterprise teams, open-source upstreams, client codebases), individual engineers want the safety guarantees of `agent-harness` — isolated worktrees, `owned_paths` boundary checks, HMAC verification receipts, and `pre-commit` guards — without committing `.harness/`, `docs/tasks/`, `.githooks/`, `.gitignore` edits, `AGENTS.md` modifications, or `Harness-*` commit trailers to the shared repository.

Conversely, projects that later adopt `agent-harness` team-wide need a safe, reversible path to migrate from personal stealth usage into tracked repository files (or vice versa).

## Decision

Introduce a unified `ProjectLayout` and `ProjectResolver` (`src/agent_harness/core/layout.py`) supporting **5 explicit storage profiles**:

1. **`in-repo-tracked`:** Standard team layout (`.harness/`, `docs/`, `docs/tasks/`, `.worktrees/`).
2. **`in-repo-hidden`:** Self-contained `.harness/` layout (`.harness/docs`, `.harness/tasks`) leaving `docs/` untouched.
3. **`in-repo-untracked` (Local Stealth):** Stores `.harness/` and `.worktrees/` inside the repo directory while managing a delimited ignore block (`# >>> agent-harness (managed) >>>` ... `# <<< agent-harness <<<`) in `<git-common-dir>/info/exclude` — **never editing `.gitignore`**.
4. **`external-docs`:** Keeps a lightweight `.harness/config.json` in-repo while pointing `docs_dir` and `tasks_dir` to an external directory.
5. **`external-home` (Full Stealth):** Stores 100% of harness config, docs, tasks, state, and worktrees outside the repository under `$XDG_DATA_HOME/agent-harness/projects/<slug>` (or a custom `--target-dir`).

To keep stealth profiles truly zero-footprint without sacrificing safety:

- **XDG Project Registry (`$XDG_CONFIG_HOME/agent-harness/projects.json`):** Maps `repo_root` (canonicalized via `git rev-parse --git-common-dir`) and `remote_fingerprint` (SHA-256 of normalized `origin` URL, falling back to root commit SHA) to `harness_home`, enabling discovery from any subdirectory, worktree, or moved checkout.
- **Configurable Trailer & Lease Sync Modes:**
  - `trailers`: `"commit"` | `"git-notes"` (`refs/notes/agent-harness`) | `"external-ledger"` (`<state_dir>/ledger.jsonl`). Stealth profiles default to `external-ledger` so zero `Harness-*` metadata enters Git commits or refs.
  - `lease_sync`: `"remote"` | `"local-only"`. Stealth profiles default to `local-only`, disabling remote `git fetch`/`push` of `task/<id>` branches.
- **Non-Interference with Team Agent Docs & Hooks:**
  - Stealth bootstrap never creates or edits `AGENTS.md`, `CLAUDE.md`, `.claude/`, `.agents/`, `.github/`, or `.gitignore`.
  - Pre-commit guards install into `<git-common-dir>/hooks/pre-commit` and chain pre-existing hooks (`pre-commit.pre-harness`) rather than overwriting `core.hooksPath`.
  - Global `SessionStart` hooks (`agent-harness install-runtime-hooks --global`) inject harness guidance additively at runtime and return `{}` silently in unregistered repositories.
- **Reversible Migration (`storage migrate`):**
  - `migrate_storage()` supports `--dry-run`, copies artifacts with SHA-256 verification, updates `config.json`, XDG `projects.json`, and `.git/info/exclude`, and reports any previously tracked files.

## Consequences

### Positive
- Individual engineers get full worktree isolation, ownership boundaries, HMAC verification, and pre-commit protection with **zero** entries in `git status`, `git diff`, `.gitignore`, or PR commit messages.
- Existing team `AGENTS.md`, `CLAUDE.md`, Husky, `pre-commit`, and Lefthook setups remain intact.
- Teams can start personally in `in-repo-untracked` or `external-home` and graduate to `in-repo-tracked` cleanly via `agent-harness storage migrate`.

### Negative / Trade-offs
- **Local-only proof:** In `external-ledger` mode, cryptographic receipt verification stays local to the developer's workstation rather than being visible to remote CI runners.
- **Global hook step:** Full stealth discovery in Claude Code / Antigravity requires running `agent-harness install-runtime-hooks --global` once per machine.
