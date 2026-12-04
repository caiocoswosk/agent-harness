# Agent Harness v2.0 — Phase A Implementation Plan

> **Scope:** Phase A (`V2-01` to `V2-04`) — ProjectResolver, 5 Storage Profiles, Stealth/Untracked Footprint, `inspect`, `doctor`, Governance Adoption Modes, Global Runtime Hooks, and Living Documentation Base (`/docs` + `test_docs_sync.py`).
>
> **Non-Negotiable Invariants:**
> 1. Zero external runtime dependencies (`dependencies = []`, Python 3.10+ stdlib + Git only).
> 2. 100% backwards compatibility with all 178 existing tests.
> 3. All code, tests, docs, schemas, and commits in English.
> 4. Strict worktree isolation and clean `audit` after every merged wave.

---

## Task `V2-01` — ProjectLayout, ProjectResolver (XDG), 5 Storage Profiles, `.git/info/exclude`, External Ledger & Local-Only Leases

- **Capability:** `L4`
- **Depends on:** none
- **Owned Paths:** `src/agent_harness/core/layout.py`, `src/agent_harness/core/security.py`, `src/agent_harness/providers/git_branch_lease.py`, `tests/test_layout_and_storage.py`

### Architectural Requirements

1. **`src/agent_harness/core/layout.py` (new module):**
   - Define constants:
     - `STORAGE_PROFILES = ("in-repo-tracked", "in-repo-hidden", "in-repo-untracked", "external-docs", "external-home")`
     - `TRAILER_MODES = ("commit", "git-notes", "external-ledger")`
     - `LEASE_SYNC_MODES = ("remote", "local-only")`
     - `ENFORCEMENT_MODES = ("advisory", "scoped", "strict")`
     - `CONFIG_SCHEMA_VERSION = 2`
   - Define frozen `ProjectLayout` dataclass containing:
     - `repo_root: pathlib.Path` (canonical primary checkout root via `git rev-parse --git-common-dir` when inside a Git repo/worktree)
     - `profile: str`
     - `project_name: str`
     - `harness_home: pathlib.Path`
     - `config_path: pathlib.Path`
     - `docs_dir: pathlib.Path`
     - `tasks_dir: pathlib.Path`
     - `worktrees_dir: pathlib.Path`
     - `state_dir: pathlib.Path`
     - `trailers: str` (`commit` | `git-notes` | `external-ledger`)
     - `lease_sync: str` (`remote` | `local-only`)
     - `config: Mapping[str, Any]`
     - Properties/helpers: `is_stealth` (`profile in ("in-repo-untracked", "external-home")`), `external_ledger_path` (`state_dir / "ledger.jsonl"`), `governance_path` (`harness_home / "governance.json"`), `template_vars()` returning `{{repo_root}}`, `{{harness_home}}`, `{{docs_dir}}`, `{{tasks_dir}}`, `{{worktrees_dir}}`, `{{state_dir}}`, and `to_dict()`.
   - Canonical `config.json` v2 builder `default_config_for_profile(repo_root, profile, *, project_name=None, target_dir=None, docs_dir=None, protected_branch="main", enforcement="strict", audit_since=None, guarded_paths=None, respect_existing_hooks=True, xdg_data_home=None)`:
     - `in-repo-tracked`: `harness_home=".harness"`, `docs_dir="docs"`, `tasks_dir="docs/tasks"`, `worktrees_dir=".worktrees"`, `trailers="commit"`, `lease_sync="remote"`
     - `in-repo-hidden`: `harness_home=".harness"`, `docs_dir=".harness/docs"`, `tasks_dir=".harness/tasks"`, `worktrees_dir=".worktrees"`, `trailers="commit"`, `lease_sync="remote"`
     - `in-repo-untracked`: `harness_home=".harness"`, `docs_dir=".harness/docs"`, `tasks_dir=".harness/tasks"`, `worktrees_dir=".worktrees"`, `trailers="external-ledger"`, `lease_sync="local-only"`
     - `external-docs`: `harness_home=".harness"`, `docs_dir=<external>`, `tasks_dir=<external>/tasks`, `worktrees_dir=".worktrees"`, `trailers="commit"`, `lease_sync="remote"`
     - `external-home`: `harness_home=<xdg_data>/agent-harness/projects/<slug>` (or `target_dir`), `docs_dir=<harness_home>/docs`, `tasks_dir=<harness_home>/tasks`, `worktrees_dir=<harness_home>/worktrees`, `trailers="external-ledger"`, `lease_sync="local-only"`
   - XDG Registry & `ProjectResolver`:
     - Respects `XDG_CONFIG_HOME` (default `~/.config`) -> `<xdg_config>/agent-harness/projects.json`, and `XDG_DATA_HOME` (default `~/.local/share`) -> `<xdg_data>/agent-harness/projects/<slug>`.
     - `compute_remote_fingerprint(repo_root)`: SHA-256 hex digest of normalized `origin` remote URL, falling back to first root commit SHA (`git rev-list --max-parents=0 HEAD`).
     - `ProjectResolver.resolve(path)`:
       1. Canonicalize `repo_root` via `git rev-parse --git-common-dir` (so worktrees and subdirectories resolve identically).
       2. Check `<repo_root>/.harness/config.json`.
       3. Check XDG `projects.json` by exact `repo_root`.
       4. Fallback: check XDG `projects.json` by `remote_fingerprint` (handles moved repo directories).
       5. Legacy v1 fallback: if `<repo_root>/.harness/governance.json` or `.harness/tasks.json` or `docs/tasks/` exists, return an `in-repo-tracked` `ProjectLayout`.
       6. Otherwise return `None`.
     - `register_project(...)`, `unregister_project(...)`, `list_projects()`.
   - `.git/info/exclude` management:
     - `ensure_git_info_exclude(repo_root, entries)` and `remove_git_info_exclude(repo_root)` using a managed block (`# >>> agent-harness (managed) >>>` ... `# <<< agent-harness <<<`) inside `<git-common-dir>/info/exclude`.
     - Never edits `.gitignore`!
     - `in-repo-untracked` automatically excludes `.harness/`, `.worktrees/`, and `CLAUDE.local.md`.
   - `migrate_storage(repo_root, target_profile, *, target_dir=None, docs_dir=None, include_docs=True, dry_run=False, xdg_config_home=None, xdg_data_home=None)`:
     - Supports `--dry-run` returning full plan JSON without mutating disk.
     - Atomically copies config, governance, workflows, tasks, and optional docs to the new target layout, verifies copy integrity, updates `config.json`, updates XDG `projects.json`, updates `.git/info/exclude`, adjusts `trailers` and `lease_sync` defaults, and reports any previously tracked files if migrating into a stealth/untracked profile.
     - Verify 0 untracked/modified files in `git status --porcelain` for both `in-repo-untracked` and `external-home`.

2. **`src/agent_harness/core/security.py` (extension):**
   - Add append-only external ledger helpers:
     - `record_external_ledger(ledger_path, *, commit_sha, task_id, tree_sha="", receipt_hmac="", capability="", extra=None)`
     - `load_external_ledger(ledger_path) -> list[dict[str, Any]]` and `ledger_by_commit(ledger_path) -> dict[str, dict[str, Any]]`
   - Add Git notes helpers (`refs/notes/agent-harness`):
     - `write_git_note(repo, commit_sha, trailers, *, ref="refs/notes/agent-harness", git=run_git)`
     - `read_git_note(repo, commit_sha, *, ref="refs/notes/agent-harness", git=run_git) -> dict[str, str]`
   - Extend `audit_history(...)` with backwards-compatible optional parameters:
     - `trailer_mode: str = "commit"`, `ledger_path: pathlib.Path | str | None = None`, `notes_ref: str = "refs/notes/agent-harness"`, `enforcement: str = "strict"`
     - When `trailer_mode == "external-ledger"`, resolve task mapping from `ledger_path` instead of requiring commit trailers.
     - When `trailer_mode == "git-notes"`, resolve `Harness-Task` trailers from `notes_ref`.
     - When `enforcement == "advisory"`, downgrade finding severities to `"warning"`.
     - Keep all existing `test_security_and_audit.py` tests 100% passing.
   - Extend `guard_direct_commit(...)` with optional `enforcement: str = "strict"`:
     - `advisory`: logs a `direct_commit_advisory` event if `events_path` is provided and returns `(True, offending)`.
     - `scoped` / `strict`: enforces `guarded_paths` blocking as before.

3. **`src/agent_harness/providers/git_branch_lease.py` (extension):**
   - Support `lease_sync: str = "remote"` (`"remote"` | `"local-only"`) in `__init__` and `from_uri` (`?lease_sync=local-only` or `?local_only=1`).
   - When `lease_sync == "local-only"`, `self.online` MUST be `False` (never pushes or fetches to remote).
   - Support optional `trailer_mode: str = "commit"` in `merge_task(...)` so non-`"commit"` modes omit `Harness-*` trailers from the commit message.

4. **`tests/test_layout_and_storage.py` (new tests):**
   - Unit and integration tests covering all 5 profiles, XDG registration + moved-repo fingerprint fallback, `.git/info/exclude` zero-status guarantee, `external-ledger` and `git-notes` audit, `local-only` lease sync (with real bare remote proving 0 pushed refs), and `migrate_storage` (`--dry-run` and real round-trip migrations).

---

## Task `V2-02` — Repository Inspection (`inspect_repo.py`) and Live Diagnostics (`doctor.py`)

- **Capability:** `L3`
- **Depends on:** none
- **Owned Paths:** `src/agent_harness/core/inspect_repo.py`, `src/agent_harness/core/doctor.py`, `tests/test_inspect_and_doctor.py`

### Architectural Requirements

1. **`src/agent_harness/core/inspect_repo.py` (new module):**
   - `inspect_repository(repo_root: pathlib.Path | str) -> dict[str, Any]` and `render_inspection_text(report: Mapping[str, Any]) -> str`.
   - Scans a repository quickly (read-only, zero mutations) and returns structured diagnostics:
     - `repo_root`, `is_git_repo`, `current_branch`, `default_branch`, `commit_count`, `repo_age_profile` (`"greenfield"` | `"brownfield"`)
     - `stacks`: detected stacks (`python`, `node`, `go`, `rust`, `java`, `ruby`, `dotnet`, `generic`), `manifests`, `lockfiles`
     - `ci`: detected CI providers and workflow files (`.github/workflows/*.yml|*.yaml`, `.gitlab-ci.yml`, `Jenkinsfile`, `.circleci/config.yml`, `azure-pipelines.yml`)
     - `existing_hooks`: `core_hooks_path`, `husky` (`.husky/`), `pre_commit` (`.pre-commit-config.yaml`), `lefthook` (`lefthook.yml`/`.lefthook.yml`), `overcommit` (`.overcommit.yml`), `git_pre_commit_exists` (`.git/hooks/pre-commit`)
     - `agent_docs`: list of detected agent instruction files/dirs (`AGENTS.md`, `CLAUDE.md`, `CLAUDE.local.md`, `.claude`, `.agents`, `.cursorrules`, `.github/copilot-instructions.md`) with `{path, tracked}` status via `git ls-files`
     - `docs_dirs`: existing `docs`, `README.md`, `adr`, `wiki`
     - `size`: `tracked_file_count`, `has_lfs` (detecting `filter=lfs` in `.gitattributes`), `recommend_sparse_worktree` (bool)
     - `existing_harness`: `{config_json, governance_json, tasks_json, docs_tasks}`
     - `recommendations`: suggested `storage_profile`, `enforcement`, `respect_existing_hooks`, `notes`.

2. **`src/agent_harness/core/doctor.py` (new module):**
   - Frozen `DoctorCheck(id, category, status, message, fix_command=None, details=...)` where `status in ("ok", "warn", "fail")`.
   - `DoctorReport(ok, checks, summary)` with `.to_dict()` and `render_doctor_text(report)` using clear `✅` / `⚠️` / `❌` markers and exact remediation commands.
   - `run_doctor(repo_root: pathlib.Path | str, *, env=None, xdg_config_home=None, xdg_data_home=None, check_cli_tools=True) -> DoctorReport`:
     - Checks:
       1. `runtime_detection`: inspects active runtime/model from env (`HARNESS_SESSION`, `HARNESS_SESSION_MODEL`, `HARNESS_TRANSCRIPT_PATH`, `CLAUDE_CODE`, etc.) and validates transcript readability when set.
       2. `storage_and_footprint`: inspects active storage profile (via `.harness/config.json`, XDG `projects.json`, or legacy fallback; uses `core.layout` if importable or direct JSON reading so module has zero hard dependency races). For `in-repo-untracked` and `external-home`, checks `.git/info/exclude` coherence AND checks `git status --porcelain` for leaked harness files (`.harness/`, `.worktrees/`, `CLAUDE.local.md`) -> `fail` with exact fix if leaked!
       3. `hooks_and_adapters`: validates `.agents/hooks.json` and `.claude/settings.json` JSON syntax if present, checks `SKILL.md` frontmatter if present, checks global hooks config if in stealth mode.
       4. `pre_commit_and_governance`: validates `governance.json` / `config.json`, checks pre-commit hook executable bit & `sh -n` syntax, detects Husky/pre-commit/Lefthook coexistence.
       5. `worktrees_and_state`: checks `git worktree list --porcelain` for prunable/missing worktrees and `<git-common-dir>/harness/secret` `0600` mode if present.
       6. `optional_integrations`: checks `gh` / `glab` availability (`ok` if found, `warn` if missing — never fails basic local repos).

3. **`tests/test_inspect_and_doctor.py` (new tests):**
   - Covers greenfield vs brownfield detection, stack/CI/hooks/tracked `AGENTS.md`/LFS detection, `doctor` healthy repo, `doctor` stealth leak detection (`fail`), `doctor` invalid hook JSON/shell syntax detection, `doctor` secret permissions check, and JSON + text rendering.

---

## Task `V2-03` — Wire ProjectResolver, `inspect`, `doctor`, `storage`, Global Hooks & Governance Modes into CLI & Bootstrap

- **Capability:** `L4`
- **Depends on:** `V2-01`, `V2-02`
- **Owned Paths:** `src/agent_harness/cli.py`, `src/agent_harness/bootstrap.py`, `src/agent_harness/hooks/**`, `tests/test_governance.py`, `tests/test_bootstrap_and_standalone.py`

### Architectural Requirements

1. **`src/agent_harness/cli.py`:**
   - Integrate `ProjectResolver` / `ProjectLayout` into path resolution (`tasks_dir`, `worktrees_dir`, `governance`, `trailers`, `lease_sync`) while maintaining 100% backwards compatibility with all v1 repos and existing 178+ tests.
   - Respect `lease_sync == "local-only"` when constructing `GitBranchLeaseCoordinator`.
   - Respect `trailers` (`commit` | `git-notes` | `external-ledger`) in `cmd_merge` and `collect_audit_findings`:
     - In `external-ledger` mode, `merge` omits `Harness-*` trailers from the commit message and appends the verified mapping to `layout.external_ledger_path`; `audit` verifies against the external ledger.
     - In `git-notes` mode, `merge` omits `Harness-*` trailers from the commit message and writes them to `refs/notes/agent-harness`; `audit` verifies via git notes.
   - Support `governance.enforcement` (`advisory` | `scoped` | `strict`) in `cmd_guard_commit` and `cmd_audit`:
     - `advisory`: prints clear warnings, records event, returns exit code `0`.
     - `scoped`: blocks/audits only configured `guarded_paths`.
     - `strict`: existing full enforcement (default).
   - Add CLI subcommands to `build_parser()` and `dispatch`:
     - `inspect [--json]`
     - `doctor [--json]`
     - `storage` with subcommands:
       - `storage status [--json]`
       - `storage migrate --to <profile> [--target <dir>] [--docs-dir <dir>] [--include-docs] [--no-include-docs] [--dry-run]`
     - `install-runtime-hooks [--global] [--runtimes all|claude|antigravity] [--claude-dir <dir>] [--antigravity-dir <dir>] [--dry-run]`
   - Extend `bootstrap` CLI flags: `--profile`, `--target-dir`, `--docs-dir`, `--enforcement` (`advisory|scoped|strict`), `--respect-existing-hooks` / `--overwrite-hooks`.

2. **`src/agent_harness/bootstrap.py`:**
   - Support all 5 storage profiles via `bootstrap_project(..., profile="in-repo-tracked", target_dir=None, docs_dir=None, enforcement="strict", respect_existing_hooks=True, xdg_config_home=None, xdg_data_home=None)`.
   - Write canonical `config.json` v2 alongside `governance.json` (in `harness_home`).
   - **Stealth/Untracked absolute rules (`in-repo-untracked` and `external-home`):**
     - NEVER edit or overwrite an existing `AGENTS.md` or `CLAUDE.md` tracked in Git!
     - NEVER edit `.gitignore`!
     - Use `.git/info/exclude` for `in-repo-untracked` and external `harness_home` for `external-home`.
     - Register project in XDG `projects.json`.
     - Install pre-commit guard in `.git/hooks/pre-commit` (chaining cleanly if a pre-existing hook exists) without altering `core.hooksPath`.
   - **Safe hook chaining:** when `respect_existing_hooks=True` and Husky / pre-commit / Lefthook / existing `.git/hooks/pre-commit` is detected, chain or preserve existing hooks instead of clobbering them!
   - Implement `install_runtime_hooks(*, global_install=False, runtimes="all", claude_dir=None, antigravity_dir=None, dry_run=False)` cleanly merging `SessionStart` hook entries into user-level Claude Code (`settings.json`) and Antigravity (`hooks.json`) configs without clobbering existing user hooks.

3. **`src/agent_harness/hooks/` (`_audit_summary.py`, `session_start.py`, `claude_session_start.py`):**
   - Update `find_workspace_root` to resolve via `ProjectResolver` (so global hooks automatically detect stealth/`external-home`/`in-repo-untracked` projects via XDG `projects.json` and return `{}` silently for non-harness repos).
   - Ensure session-start hooks inject harness workflow guidance additively alongside any existing repo `AGENTS.md`/`CLAUDE.md`.

4. **Tests (`tests/test_governance.py`, `tests/test_bootstrap_and_standalone.py`):**
   - Add tests for `inspect`, `doctor`, `storage status`, `storage migrate`, `install-runtime-hooks --global` (using isolated temp dirs), `advisory`/`scoped`/`strict` enforcement in `guard-commit` and `audit`, stealth bootstrap preserving tracked `AGENTS.md` with clean `git status`, external-ledger merge+audit, and safe hook chaining.

---

## Task `V2-04` — Living Documentation Base (`/docs`), ADRs 0001 & 0003, and `tests/test_docs_sync.py`

- **Capability:** `L2`
- **Depends on:** `V2-03`
- **Owned Paths:** `docs/README.md`, `docs/getting-started/**`, `docs/guides/storage-and-stealth-mode.md`, `docs/reference/cli-reference.md`, `docs/reference/schemas.md`, `docs/adr/0001-*.md`, `docs/adr/0003-*.md`, `tests/test_docs_sync.py`

### Architectural Requirements

1. **Documentation structure (100% English, rich Mermaid diagrams, zero broken relative links):**
   - `docs/README.md`: navigable documentation hub organized by audience (New Users, Production Engineers, Architects, AI Agents), linking strictly to existing Phase A docs (future phase guides may be mentioned as plain text without broken links).
   - `docs/getting-started/quickstart.md`: 5-minute walkthrough (`inspect`, `bootstrap`, `doctor`, `add-task`, `next`, `claim`, `verify`, `complete`, `merge`, `audit`).
   - `docs/getting-started/how-it-works.md`: visual architecture flowchart + Orchestrator/Worker sequence diagram + glossary.
   - `docs/getting-started/concepts.md`: Orchestrator vs Worker, Waves, Exact Glob Ownership, Leases, Cryptographic Receipts, Storage Profiles, and Enforcement Ladder (`advisory` -> `scoped` -> `strict`).
   - `docs/guides/storage-and-stealth-mode.md`: comprehensive guide to all 5 profiles (`in-repo-tracked`, `in-repo-hidden`, `in-repo-untracked`, `external-docs`, `external-home`), `.git/info/exclude`, XDG `projects.json`, `external-ledger`/`git-notes`/`commit` trailers, `local-only` leases, `AGENTS.md` coexistence, `install-runtime-hooks --global`, and reversible `storage migrate`.
   - `docs/reference/cli-reference.md`: complete reference covering EVERY subcommand registered in `cli.py:build_parser()` (including nested `storage status` and `storage migrate`), global flags, env vars, and exit codes (`0, 1, 2, 3, 4`).
   - `docs/reference/schemas.md`: documented schemas with valid JSON blocks for `config.json` (v2), `governance.json`, `local.json`, `capabilities.json`, XDG `projects.json`, and Markdown task frontmatter.
   - `docs/adr/0001-zero-db-git-native-state.md`: Architecture Decision Record explaining zero-DB Git-native state.
   - `docs/adr/0003-stealth-and-untracked-storage-profiles.md`: Architecture Decision Record explaining the 5 storage profiles, `.git/info/exclude`, XDG registry, and `external-ledger`.

2. **`tests/test_docs_sync.py` (new test, zero external dependencies):**
   - Parses `agent_harness.cli.build_parser()` programmatically and asserts every top-level subcommand (and nested subcommands like `storage status` / `storage migrate`) is documented in `docs/reference/cli-reference.md`.
   - Scans `README.md` and all `docs/**/*.md` files and asserts every relative Markdown link resolves to an existing file on disk.
   - Extracts every ```` ```json ```` fenced code block from `docs/reference/schemas.md` and asserts every block parses cleanly via `json.loads(...)`.
