# Storage Profiles & Stealth Mode

`agent-harness` supports **5 storage profiles** so you can adopt full orchestration and cryptographic verification in any repository — from greenfield team projects to locked-down brownfield repositories where **zero harness files or commit trailers** may appear in Git.

---

## 1. The 5 Storage Profiles

| Profile | Tracked in Git? | Harness Home | Docs & Tasks | Worktrees | Default Trailers | Default Lease Sync |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`in-repo-tracked`** | Yes | `.harness/` | `docs/`, `docs/tasks/` | `.worktrees/` | `commit` | `remote` |
| **`in-repo-hidden`** | Yes | `.harness/` | `.harness/docs/`, `.harness/tasks/` | `.worktrees/` | `commit` | `remote` |
| **`in-repo-untracked`** | **No** (`.git/info/exclude`) | `.harness/` | `.harness/docs/`, `.harness/tasks/` | `.worktrees/` | `external-ledger` | `local-only` |
| **`external-docs`** | Config only | `.harness/` | External directory (`--docs-dir` / `--target-dir`) | `.worktrees/` | `commit` | `remote` |
| **`external-home`** | **No** (zero files in repo) | `$XDG_DATA_HOME/agent-harness/projects/<slug>` | `<harness_home>/docs/`, `<harness_home>/tasks/` | `<harness_home>/worktrees/` | `external-ledger` | `local-only` |

### When to Choose Each Profile

- **`in-repo-tracked`:** Default for new or team-adopted repositories where `.harness/`, `docs/tasks/`, `.githooks/`, and CI workflows are shared in Git.
- **`in-repo-hidden`:** Repositories with an existing documentation tree (e.g., Docusaurus, MkDocs, Sphinx) that should stay separate from harness task boards.
- **`in-repo-untracked` (Local Stealth):** You want harness files accessible directly inside the project workspace while keeping `git status` 100% clean and leaving `.gitignore` untouched.
- **`external-docs`:** Teams whose product specs and task boards live outside the code repository while retaining `.harness/config.json` in-repo.
- **`external-home` (Full Stealth):** Zero harness files inside the repository directory — everything lives under `$XDG_DATA_HOME/agent-harness/projects/<slug>` (or `--target-dir`) and is indexed via `$XDG_CONFIG_HOME/agent-harness/projects.json`.

---

## 2. How `ProjectResolver` Discovers Your Project

```mermaid
flowchart TD
    CMD["agent-harness <command> (cwd, subdir, or worktree)"] --> CANON["Canonicalize repo_root via git rev-parse --git-common-dir"]
    CANON --> C1{"<repo_root>/.harness/config.json exists?"}
    C1 -->|"Yes"| L1["Load ProjectLayout from in-repo config.json"]
    C1 -->|"No"| C2{"Exact repo_root in XDG projects.json?"}
    C2 -->|"Yes"| L2["Load ProjectLayout from XDG harness_home"]
    C2 -->|"No"| C3{"remote_fingerprint match in XDG projects.json?"}
    C3 -->|"Yes"| L3["Load ProjectLayout (handles moved repo dirs)"]
    C3 -->|"No"| C4{"Legacy v1 markers (.harness/governance.json or docs/tasks/)?"}
    C4 -->|"Yes"| L4["Fallback to in-repo-tracked ProjectLayout"]
    C4 -->|"No"| NONE["Unconfigured (hooks return {} silently)"]
```

### XDG Registry & `remote_fingerprint` Fallback

For stealth profiles (`in-repo-untracked` and `external-home`), projects are registered in:

- `$XDG_CONFIG_HOME/agent-harness/projects.json` (defaults to `~/.config/agent-harness/projects.json`)
- `$XDG_DATA_HOME/agent-harness/projects/<slug>` (defaults to `~/.local/share/agent-harness/projects/<slug>`)

Each entry records `repo_root` and `remote_fingerprint`:
1. `compute_remote_fingerprint()` computes the **SHA-256 hex digest** of the normalized `origin` remote URL (stripping trailing `/` and `.git`).
2. If no `origin` remote exists, it falls back to the first root commit SHA (`git rev-list --max-parents=0 --reverse HEAD`).

If you move or rename your local checkout directory, `ProjectResolver` still finds the matching `harness_home` via `remote_fingerprint`.

---

## 3. Zero-Footprint Guarantees in Stealth Profiles

Both `in-repo-untracked` and `external-home` are classified as stealth profiles (`layout.is_stealth == True`) and enforce strict isolation rules:

1. **Zero `git status` footprint:**
   - `in-repo-untracked` writes a managed block into `<git-common-dir>/info/exclude`:
     ```text
     # >>> agent-harness (managed) >>>
     .harness/
     .worktrees/
     CLAUDE.local.md
     # <<< agent-harness <<<
     ```
   - `external-home` stores config, docs, tasks, state, and worktrees completely outside `repo_root`.
   - Neither profile ever modifies `.gitignore`.
2. **Pre-commit hooks without `.githooks/`:**
   - Stealth bootstrap installs the guard into `<git-common-dir>/hooks/pre-commit` rather than creating `.githooks/` or changing `core.hooksPath`.
   - If a pre-existing `.git/hooks/pre-commit` hook is found and `--respect-existing-hooks` is enabled (the default), `bootstrap` backs it up to `pre-commit.pre-harness` and chains it before running `agent-harness guard-commit`.
   - If `core.hooksPath` is already configured (e.g., Husky `.husky/`), stealth bootstrap preserves `core.hooksPath` and emits a chaining note instead of clobbering it.
3. **Coexistence with tracked `AGENTS.md` / `CLAUDE.md`:**
   - Stealth profiles **never** create or modify `AGENTS.md`, `CLAUDE.md`, `.claude/`, `.agents/`, or `.github/`.
   - When a team repository already tracks `AGENTS.md` or `CLAUDE.md`, `agent-harness` injects workflow guidance additively via global `SessionStart` hooks.

---

## 4. Trailer Modes & Lease Sync Modes

```mermaid
flowchart LR
    MERGE["agent-harness merge <ID>"] --> TM{"storage.trailers"}
    TM -->|"commit"| T1["Appends Harness-* trailers to merge commit message"]
    TM -->|"git-notes"| T2["Writes trailers to refs/notes/agent-harness (commit stays clean)"]
    TM -->|"external-ledger"| T3["Appends JSON record to <state_dir>/ledger.jsonl (zero Git metadata)"]
```

### Trailer Modes (`storage.trailers`)

- **`commit`** (default for tracked profiles): Embeds `Harness-Task`, `Harness-Capability`, `Harness-Verified-Tree`, and `Harness-Receipt-HMAC` directly in the merge commit message.
- **`git-notes`**: Keeps commit messages clean and stores trailer metadata under `refs/notes/agent-harness` (not pushed by default `git push`).
- **`external-ledger`** (default for `in-repo-untracked` and `external-home`): Keeps both commit messages and Git refs untouched, appending verified `{commit_sha, task_id, tree_sha, receipt_hmac, capability}` entries to `<state_dir>/ledger.jsonl`. `agent-harness audit` reads from the configured `trailer_mode` transparently.

### Lease Sync Modes (`storage.lease_sync`)

- **`remote`** (default for tracked profiles): Synchronizes `task/<id>` lease refs with `origin` when online.
- **`local-only`** (default for stealth profiles): Forces `GitBranchLeaseCoordinator(online=False)` so `claim`, `heartbeat`, `complete`, `fail`, and `reserve-wave` **never** fetch from or push `task/<id>` lease refs to `origin`.

---

## 5. Global Runtime Hooks for Stealth Discovery

Because stealth repositories do not contain `.claude/settings.json` or `.agents/hooks.json`, install the global `SessionStart` hooks once on your workstation:

```bash
# Preview changes without writing files
agent-harness install-runtime-hooks --global --dry-run

# Merge SessionStart hooks into ~/.claude/settings.json and ~/.gemini/antigravity/hooks.json
agent-harness install-runtime-hooks --global --runtimes all
```

At session startup:
- For **harness-enabled repos** (including stealth projects registered in XDG `projects.json`), the hook injects the active `session-brief`, audit status, and additive stealth coexistence instructions alongside any existing `AGENTS.md` / `CLAUDE.md`.
- For **non-harness repos**, the hook exits `0` and prints `{}` silently — zero noise in unrelated projects.

---

## 6. Reversible Storage Migration (`storage migrate`)

You can switch between any of the 5 storage profiles at any time — for example, prototyping personally in `external-home` and later graduating to `in-repo-tracked` when the team adopts `agent-harness`, or moving from `in-repo-tracked` to `in-repo-untracked`.

```bash
# 1. Always preview with --dry-run first
agent-harness storage status
agent-harness storage migrate --to external-home --dry-run

# 2. Execute atomic SHA-256 verified migration
agent-harness storage migrate --to external-home

# 3. Migrate back to in-repo-tracked later
agent-harness storage migrate --to in-repo-tracked
```

### What `migrate_storage` Guarantees

- **Dry-run planning:** `--dry-run` returns the exact JSON operation list (`copy`, `write_config`, `update_exclude`/`remove_exclude`, `register_xdg`, `remove_untracked`) without touching disk.
- **SHA-256 copy verification:** Copies `governance.json`, `WORKFLOW.md`, `local.json`, `capabilities.json`, `workflows/`, `tasks/`, `docs/` (unless `--no-include-docs`), and `ledger.jsonl`, verifying every file's SHA-256 hash after writing.
- **Safe cleanup:** Only removes superseded *untracked* in-repo copies after verification succeeds. If migrating into a stealth profile while harness files are still Git-tracked, `previously_tracked_files` lists every tracked path so you can `git rm` them intentionally without data loss.
- **Logical path variables:** Templates and workflows use `{{repo_root}}`, `{{harness_home}}`, `{{docs_dir}}`, `{{tasks_dir}}`, `{{worktrees_dir}}`, and `{{state_dir}}` so paths remain valid across migrations.

---

## 7. Diagnostics (`doctor`) for Stealth Leaks

Run `agent-harness doctor` to verify footprint hygiene:

- In `in-repo-untracked` and `external-home`, `doctor` inspects `<git-common-dir>/info/exclude` and `git status --porcelain`.
- If `.harness/`, `.worktrees/`, `.githooks/`, or `CLAUDE.local.md` leak into `git status`, `doctor` reports `❌` (`fail`) and prints the exact remediation command.
