# ADR 0004: Adaptive Sparse-Worktree Engine & Lockfile-Hash Dependency Snapshots

- **Status:** Accepted
- **Date:** 2026-12-07
- **Scope:** Phase D (`V2-12`–`V2-13`)

---

## Context

`agent-harness` isolates every concurrent coding task in its own Git worktree (`.worktrees/<ID>` or `<harness_home>/worktrees/<ID>`). While standard full worktree checkouts and direct root `node_modules` symlinks work well on small repositories, they break down at scale in two critical ways:

1. **Large repositories and Git LFS assets:** Materializing tens of thousands of files or gigabytes of Git LFS assets for every parallel worker wastes disk space, slows `claim` from milliseconds to minutes, and stalls parallel waves. Asking users to pick between multiple isolation backends during setup creates configuration drift as repositories grow organically over time.
2. **Concurrent dependency mutation:** When Worker A modifies `package.json` / `package-lock.json` (or `pyproject.toml` / `uv.lock`) and merges to `main` while Workers B and C are still running tests, updating `<main>/node_modules` or `<main>/.venv` mutates dependencies underneath B and C if they symlink directly to the main checkout.

## Decision

Adopt a **single adaptive worktree isolation engine** in `src/agent_harness/core/runner.py` (exposed via `claim`, `worktree include`, and `deps gc` in `src/agent_harness/cli.py`) using Python 3.10+ stdlib and Git only:

1. **Dynamic per-`HEAD` Repository Measurement (`measure_repo_metrics`):**
   - Measure tracked file count (`git ls-tree -r -l -z HEAD`), estimated blob size, and Git LFS rules (`.gitattributes` containing `filter=lfs`).
   - Cache raw measurements in `<state_dir>/repo-metrics.json` keyed by `head_sha`. Same-`HEAD` claims reuse the cached entry in O(1); any new commit on `HEAD` automatically refreshes metrics so repositories seamlessly transition from `full` to `sparse` as they grow.
   - Default auto-activation thresholds: `>= 5000` tracked files, `>= 250 MB` estimated blob size, or any Git LFS rule detected. Developers may override locally in `local.json` (`worktree_mode`: `"auto"` | `"full"` | `"sparse"`, plus threshold overrides).
2. **Automatic `sparse-worktree` with `GIT_LFS_SKIP_SMUDGE=1`:**
   - When `sparse` mode activates (and the task does not own `**`, unless explicitly forced), provision worktrees via `git worktree add --no-checkout`, `git sparse-checkout init --cone`, and `git sparse-checkout set` covering `owned_paths` base directories, `readonly_paths` base directories, and root manifests — all with `GIT_LFS_SKIP_SMUDGE=1`.
   - Lightweight repositories continue using standard full worktrees with zero behavior change.
3. **On-Demand Read-Only Expansion (`worktree include <ID> <path>`):**
   - Expose `agent-harness worktree include <task_id> <path> [--json]` delegating to `expand_worktree_readonly()` (`git sparse-checkout add -- <dir>` with `GIT_LFS_SKIP_SMUDGE=1`).
   - Materializes additional directories strictly for read-only inspection while keeping `owned_paths` boundary gates in `verify`, `complete`, and `audit` completely unchanged.
4. **Immutable Lockfile-Hash Dependency Snapshots + CoW `reflink` + Shared Caches:**
   - Index immutable dependency snapshots under `<state_dir>/deps/<kind>-<lock_hash>/` (`content/` + `meta.json`) for `node_modules` (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `package.json`) and `.venv` (`uv.lock`, `poetry.lock`, `requirements.txt`, `pyproject.toml`).
   - Tasks that do **not** own manifests/lockfiles symlink to the immutable snapshot matching their lockfile hash (falling back to root symlinking when no snapshot exists yet and `snapshot_deps` is not enabled, preserving 100% backwards compatibility).
   - Tasks that **do** own manifests/lockfiles never share a symlink; they receive an isolated directory cloned via Copy-on-Write `reflink` (`cp -a --reflink=auto` on Linux, `cp -cR` on macOS, falling back to `shutil.copytree`) plus shared package-manager caches (`NPM_CONFIG_CACHE`, `UV_CACHE_DIR`, `CARGO_TARGET_DIR`, `GOMODCACHE`) under `<state_dir>/caches/`.
   - Expose `agent-harness deps gc [--dry-run] [--json]` delegating to `gc_dep_snapshots()` to remove snapshots referenced by neither an active Git worktree nor the current `HEAD` lockfile.

## Consequences

### Positive
- **Zero user configuration burden:** One adaptive engine handles both tiny libraries and multi-GB LFS monorepos automatically, adapting as repositories grow.
- **Safe parallel dependency upgrades:** Active workers pinned to lockfile hash `AAA` remain completely insulated while a dependency upgrade merges `BBB` onto `main` and new workers start on `BBB`.
- **Strict boundary integrity:** On-demand `worktree include` unblocks cross-package reading in sparse monorepos without widening write permissions.
- **Zero external dependencies:** Relies solely on Git (`worktree`, `sparse-checkout`, `ls-tree`), Python stdlib, and optional OS `cp` CoW `reflink` with graceful fallback.

### Negative / Trade-offs
- **Disk usage on non-CoW filesystems:** On filesystems without `reflink` support (such as `ext4`), creating snapshots or isolating dependency-mutating worktrees falls back to standard recursive copies until `deps gc` reclaims obsolete hashes.
- **Extra read step in sparse monorepos:** Workers in sparse mode that need an undeclared sibling directory must invoke `agent-harness worktree include <ID> <path>` before reading files from that directory.

## References

- [Large Repositories, Adaptive Sparse-Worktrees & Dependency Snapshots](../guides/large-repositories.md)
- [ADR 0001: Zero-DB Git-Native State](./0001-zero-db-git-native-state.md)
- [ADR 0003: Stealth and Untracked Storage Profiles](./0003-stealth-and-untracked-storage-profiles.md)
- [CLI Reference](../reference/cli-reference.md)
