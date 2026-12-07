# Large Repositories, Adaptive Sparse-Worktrees & Dependency Snapshots

`agent-harness` ships a **single adaptive worktree isolation engine** (`src/agent_harness/core/runner.py`) that scales seamlessly from a 30-file library to a 10 GB monorepo with Git LFS — with **zero technical setup choices** required from the user.

Every code task still runs in an isolated Git worktree sharing `.git/objects` without duplicating Git history. Instead of freezing a static isolation strategy at setup time, the engine measures the repository dynamically on each `claim` (or headless `run-task` / `run-wave`), automatically switching to `sparse-worktree` mode whenever the repository grows beyond thresholds or introduces Git LFS.

> **Architectural rationale:** See [ADR 0004: Adaptive Sparse-Worktree Engine & Lockfile-Hash Dependency Snapshots](../adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md).

---

## 1. How the Single Adaptive Isolation Engine Works

```mermaid
flowchart TD
    CLAIM["agent-harness claim ID"] --> MEASURE["Measure HEAD metrics (cached in state_dir/repo-metrics.json)"]

    MEASURE -->|"Small repo below thresholds and no LFS"| FULL["Full Git Worktree (fast full checkout)"]
    MEASURE -->|"Large repo above thresholds or Git LFS detected"| SPARSE["Automatic Sparse-Worktree (--no-checkout + GIT_LFS_SKIP_SMUDGE=1 + cone checkout)"]

    FULL --> DEPS{"Does owned_paths touch manifests or lockfiles?"}
    SPARSE --> DEPS

    DEPS -->|"No (most tasks)"| SNAP["Mount immutable lockfile-hash snapshot (or root symlink fallback)"]
    DEPS -->|"Yes (mutates dependencies)"| ISO["Isolated worktree dependency dir (CoW reflink clone or isolated install + shared caches)"]
```

### Dynamic `HEAD` SHA Metrics (`<state_dir>/repo-metrics.json`)

Whenever `provision_worktree()` runs (during `claim`, `run-task`, or `run-wave`), `measure_repo_metrics()` inspects the current `HEAD` commit:

1. **Tracked file count** via `git ls-tree -r -l -z HEAD` (default threshold: `>= 5000` tracked files).
2. **Estimated blob size** summed across tracked objects at `HEAD` (default threshold: `>= 250 MB`).
3. **Git LFS presence** by scanning `.gitattributes` files for `filter=lfs` rules.

The raw metrics are cached in `<state_dir>/repo-metrics.json` keyed by `head_sha`:

- **Repeated claims on the same `HEAD`:** Instant cache hit — no Git tree rescan needed, while thresholds and local overrides are still evaluated dynamically.
- **Repository grows over time:** If a repository starts with 200 files (full checkout) and months later grows past 5,000 files or adds Git LFS assets outside the harness, the next `claim` observes a new `HEAD` SHA, refreshes `repo-metrics.json` in milliseconds, and **automatically switches to `sparse-worktree`** without requiring reconfiguration.

### Automatic `sparse-worktree` Provisioning

When `recommended_mode == "sparse"` (and the task does not own `**`, unless explicitly forced to `sparse`), `provision_worktree()` runs:

1. `git worktree add --no-checkout` with `GIT_LFS_SKIP_SMUDGE=1` so Git never downloads multi-GB LFS blobs during checkout.
2. `git sparse-checkout init --cone` inside the new worktree.
3. `git sparse-checkout set -- <cone_dirs>` computed by `compute_sparse_cone_dirs()` covering:
   - Base directories for all `owned_paths`
   - Base directories for all `readonly_paths`
   - Root files (automatically included by Git's `--cone` mode, such as `package.json`, `pyproject.toml`, `tsconfig.json`, `Makefile`, and lockfiles)
4. `git checkout -q HEAD` with `GIT_LFS_SKIP_SMUDGE=1`.

The primary checkout remains completely full and untouched, and unrelated sibling packages or heavy asset directories are never materialized inside the worker's worktree.

---

## 2. Manual Overrides in `.harness/local.json`

While automatic detection (`"auto"`) is recommended for almost every repository, developers can override worktree behavior locally per workstation in `.harness/local.json` (or `<harness_home>/local.json` in [stealth profiles](./storage-and-stealth-mode.md)):

```json
{
  "worktree_mode": "auto",
  "sparse_file_threshold": 5000,
  "sparse_size_mb_threshold": 250,
  "snapshot_deps": true
}
```

Nested configuration under `"worktree"` is also supported:

```json
{
  "worktree": {
    "mode": "sparse",
    "file_threshold": 2000,
    "size_mb_threshold": 150,
    "snapshot_deps": true
  }
}
```

| Key | Allowed Values | Default | Effect |
| :--- | :--- | :--- | :--- |
| `worktree_mode` (`worktree.mode`) | `"auto"`, `"full"`, `"sparse"` | `"auto"` | Force full checkout, force sparse checkout, or decide dynamically from `HEAD` metrics. |
| `sparse_file_threshold` (`worktree.file_threshold`) | Positive integer | `5000` | Tracked file count at or above which `auto` mode enables `sparse-worktree`. |
| `sparse_size_mb_threshold` (`worktree.size_mb_threshold`) | Positive number (MB) | `250.0` | Estimated tracked blob size (MB) at or above which `auto` mode enables `sparse-worktree`. |
| `snapshot_deps` (`worktree.snapshot_deps`) | `true` \| `false` | `false` | Auto-build immutable lockfile-hash snapshots on `claim` when root `node_modules` or `.venv` exists. Existing snapshots under `<state_dir>/deps/` are always used automatically. |

---

## 3. On-Demand Read-Only Expansion (`worktree include`)

In a sparse worktree, a worker may discover mid-task that it needs to **read** shared types, schemas, or reference code outside its initial `owned_paths` and `readonly_paths` (for example, `packages/shared/`).

Use `agent-harness worktree include`:

```bash
# Materialize packages/shared read-only inside task T01's active sparse worktree
agent-harness worktree include T01 packages/shared

# Machine-readable JSON output (also accepts a file path and includes its parent cone dir)
agent-harness worktree include T01 packages/shared/types.ts --json
```

### Safety Guarantees

- **Strict `owned_paths` preservation:** `worktree include` only runs `git sparse-checkout add -- <dir>` with `GIT_LFS_SKIP_SMUDGE=1`. It **never** adds the included path to `owned_paths`. Any edit or commit to the newly materialized directory is still rejected by `verify`, `complete`, and `audit`.
- **Path validation:** Rejects empty paths, absolute paths (`/etc/passwd`), and parent traversals (`../outside`).
- **Full-worktree no-op:** If the task's worktree is already a full checkout, `worktree include` succeeds cleanly and reports `"already_full": true`.

---

## 4. Safe Parallel Dependency Mutation (Lockfile-Hash Snapshots & CoW `reflink`)

The trickiest concurrency edge case in parallel agent execution occurs when **Worker A** modifies `package.json` / `package-lock.json` (or `pyproject.toml` / `uv.lock`) while **Worker B** and **Worker C** are running tests in parallel — and then Worker A merges into `main`.

If Worker B and Worker C pointed directly at `<main>/node_modules` and `npm install` ran on `main` right after Worker A merged, Worker B and Worker C's dependencies would mutate underneath their running test suites.

`agent-harness` prevents this with **three layers of protection**:

```mermaid
flowchart LR
    subgraph STORE["Immutable Snapshots (state_dir/deps/)"]
        D_AAA["node_modules-AAA (immutable)"]
        D_BBB["node_modules-BBB (created after T01 merges)"]
    end

    subgraph WORKERS["Parallel Execution Wave"]
        WA["Worker A (T01: owns package.json) - own worktree node_modules via CoW reflink or isolated install"]
        WB["Worker B (T02: src/auth/**) - symlink to node_modules-AAA"]
        WC["Worker C (T03: src/ui/**) - symlink to node_modules-AAA"]
    end

    WB --> D_AAA
    WC --> D_AAA
    WA -.->|"After T01 merges, new tasks (T04) use BBB while B and C finish safely on AAA"| D_BBB
```

### Layer 1: Immutable Lockfile-Hash Snapshots (`<state_dir>/deps/`)

- `compute_lockfile_hash()` computes a deterministic 16-character SHA-256 digest over lockfiles and manifests:
  - **Node (`node_modules`):** `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `package.json`
  - **Python (`.venv`):** `uv.lock`, `poetry.lock`, `requirements.txt`, `pyproject.toml`
- `create_dep_snapshot()` stages and atomically commits an immutable snapshot at `<state_dir>/deps/<kind>-<hash>/` containing:
  - `content/` — immutable snapshot directory (cloned via CoW `reflink` when supported)
  - `meta.json` — metadata (`schema_version`, `kind`, `lock_hash`, `lockfiles`, `head_sha`, `created_at`, `clone_mode`, `immutable: true`)
- Workers whose `owned_paths` do **not** overlap dependency sentinels symlink `<worktree>/<kind>` directly to `<state_dir>/deps/<kind>-<hash>/content` (`"snapshot_symlink"`), using zero extra disk space and staying 100% insulated even after `main` merges a newer lockfile.
- If no snapshot has been created yet and `snapshot_deps` is disabled, unowned tasks fall back cleanly to symlinking `<repo_root>/<kind>` (`"root_symlink"`), maintaining 100% backwards compatibility with lightweight projects.

### Layer 2: CoW `reflink` Isolation for Dependency-Mutating Tasks

When a task's `owned_paths` overlaps any dependency sentinel (`package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `node_modules`, `pyproject.toml`, `uv.lock`, `poetry.lock`, `requirements.txt`, `.venv`):

1. The harness **never** symlinks a shared dependency directory into that worktree.
2. If an immutable snapshot exists, `clone_dep_dir()` clones it into `<worktree>/<kind>` using Copy-on-Write `reflink`:
   - Linux (Btrfs / XFS / compatible filesystems): `cp -a --reflink=auto` (`"cow_reflink"`)
   - macOS (APFS): `cp -cR` (`"cow_reflink"`)
   - Non-CoW filesystems (e.g., `ext4`): automatic fallback to `shutil.copytree(..., symlinks=True)` (`"isolated_copy"`)
3. Mutations performed by the worker (`npm install`, `uv sync`, etc.) write only to the worker's own worktree directory — never corrupting the immutable snapshot, the main checkout, or any sibling worker.
4. Because `owned_paths` overlap detection blocks two tasks that both own `package.json` or `pyproject.toml` from entering the same parallel wave, concurrent dependency upgrades are serialized automatically.

### Layer 3: Shared Package-Manager Caches

Every provisioned worktree receives shared cache environment paths under `<state_dir>/caches/` via `shared_cache_env()` (preserving any values already set in the host environment):

| Environment Variable | Default Path | Ecosystem |
| :--- | :--- | :--- |
| `NPM_CONFIG_CACHE` | `<state_dir>/caches/npm` | Node / npm |
| `UV_CACHE_DIR` | `<state_dir>/caches/uv` | Python / uv |
| `CARGO_TARGET_DIR` | `<state_dir>/caches/cargo-target` | Rust / Cargo |
| `GOMODCACHE` | `<state_dir>/caches/gomod` | Go modules |

In headless `run-task` / `run-wave` runs, these variables are automatically injected into the runner subprocess environment. In native subagent workflows, `claim` reports them under `worktree.cache_env`.

---

## 5. Garbage-Collecting Old Snapshots (`deps gc`)

Over time, lockfile upgrades leave older snapshots under `<state_dir>/deps/`. Run `agent-harness deps gc` to reclaim disk space safely:

```bash
# Preview which snapshots would be removed without deleting anything
agent-harness deps gc --dry-run

# Delete unused snapshots and print freed bytes
agent-harness deps gc

# Machine-readable JSON output
agent-harness deps gc --json
```

### Retention Rules

`gc_dep_snapshots()` **never** deletes a snapshot that is still needed. A snapshot is retained if **either** condition holds:

1. **`active_worktree`:** Any active Git worktree listed by `git worktree list --porcelain` has a `node_modules` or `.venv` symlink pointing into that snapshot.
2. **`current_head`:** The snapshot hash matches the lockfile hash at the repository's current `HEAD` commit (falling back to the working tree when no lockfile is committed yet).

Only snapshots referenced by neither condition are removed.

---

## Related Documentation

- [ADR 0004: Adaptive Sparse-Worktree Engine & Lockfile-Hash Dependency Snapshots](../adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md)
- [ADR 0001: Zero-DB Git-Native State](../adr/0001-zero-db-git-native-state.md)
- [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md)
- [CLI Reference](../reference/cli-reference.md)
- [Configuration & Artifact Schemas](../reference/schemas.md)
