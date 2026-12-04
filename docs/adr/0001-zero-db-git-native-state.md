# ADR 0001: Zero-DB Git-Native State

- **Status:** Accepted
- **Date:** 2026-12-04
- **Scope:** Phase A (Core Architecture)

---

## Context

Multi-agent coding harnesses require durable task boards, dependency graphs, worker leases, and verification audit trails. Traditional orchestrators introduce an external database (SQLite, PostgreSQL, or a hosted daemon), which creates immediate operational friction:

1. **Sync drift:** Database state diverges from Git branches and commits when developers switch branches, clone fresh checkouts, or inspect history in CI.
2. **External dependencies & setup cost:** Requiring a database server or Python third-party packages violates the zero-dependency constraint and complicates CI and air-gapped environments.
3. **Opaque review:** Pull requests and Git history cannot be audited statelessly if task status and merge proof live only inside a local database file.

## Decision

Store all durable project state in **Git-native files and refs** using **Python 3.10+ stdlib + Git only**, with ephemeral runtime state isolated outside working trees:

1. **Markdown Task Board (`docs/tasks/<ID>.md` or `<tasks_dir>/<ID>.md`):**
   - Each task is a self-contained Markdown file with deterministic YAML frontmatter (`id`, `title`, `phase`, `kind`, `capability`, `status`, `depends_on`, `owned_paths`, `verify_commands`, `dod`, `merge_commit`, etc.) parsed and serialized with pure Python stdlib (`providers/markdown_board.py`).
   - Tasks are human-readable, diff-friendly, and merge atomically alongside code changes.
2. **Git Branch Leases (`providers/git_branch_lease.py`):**
   - Active task claims and reservations use Git branch refs (`task/<id>`) and structured lease metadata, coordinated via `origin` or `local-only` refs when offline or in stealth mode.
3. **Shared Ephemeral Runtime State (`<git-common-dir>/harness/`):**
   - `state.json`, `STATUS.md`, `events.jsonl`, `receipts/`, `grants/`, `.lock`, and the `0600` HMAC signing `secret` live in `<git-common-dir>/harness/` (or `<harness_home>/state/` in stealth profiles, or `$HARNESS_STATE_DIR` when overridden).
   - Because `<git-common-dir>` is shared across the primary checkout and every `.worktrees/<ID>` worktree, all worktrees share a single lock and HMAC secret while keeping `git status` clean.
4. **Stateless Reconstruction & Audit (`core/security.py`):**
   - `merge` writes `status: merged` and `merge_commit` into `<ID>.md` in a single `--no-ff` commit and records verification proof via Git commit trailers (`Harness-Task`, `Harness-Capability`, `Harness-Verified-Tree`, `Harness-Receipt-HMAC`), Git notes, or external ledger.
   - A fresh `git clone` or CI runner can run `validate-plan` and `audit` directly from checked-out task files and Git history with zero database initialization.

## Consequences

### Positive
- **Zero external runtime dependencies:** Works anywhere Python 3.10+ and Git are installed.
- **Worktree-safe coordination:** Shared `<git-common-dir>/harness/` coordinates locks and HMAC receipts across all concurrent worktrees.
- **Stateless CI verification:** CI pipelines run `agent-harness audit` on a shallow or full clone without restoring any database.
- **Pluggable via Ports:** `TaskBoardProvider` and `LeaseCoordinator` protocols in `core/ports.py` allow swapping in external boards (`plugin://...`) without changing core gates.

### Negative / Trade-offs
- **Concurrent board edits:** Because task files are Git-tracked in standard profiles, orchestrators own `docs/tasks/**` writes while workers own only their `owned_paths`.
- **Stealth visibility constraint:** Git commit trailers and remote lease branches expose harness usage in shared repositories, which motivates [ADR 0003](./0003-stealth-and-untracked-storage-profiles.md).
