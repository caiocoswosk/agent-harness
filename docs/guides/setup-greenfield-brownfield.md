# Greenfield vs. Brownfield Setup & Adoption Ladder

`agent-harness` adapts to your repository instead of forcing a one-size-fits-all template. Whether you are starting a brand-new **greenfield** repo or onboarding onto a decade-old **brownfield** codebase with existing CI, Husky/pre-commit hooks, and tracked `AGENTS.md` files, setup runs in **two explicit phases**: read-only inspection first, followed by co-created configuration and a live Mermaid preview.

> **Related guides:** [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md) | [Custom, Mutable Workflows](./custom-workflows.md) | [Large Repositories](./large-repositories.md)

---

## 1. Two-Phase Setup Flow (`inspect` -> `setup`)

Running `agent-harness setup` never guesses blindly and never hides delivery or verification defaults:

```mermaid
flowchart TD
    START["agent-harness setup"] --> P1["Phase 1: Read-Only Inspection (inspect_repository)"]
    P1 --> AGE{"Repo Age Profile?"}
    AGE -->|"Greenfield (&lt;10 commits and &lt;50 files)"| REC_G["Recommend: in-repo-tracked + strict"]
    AGE -->|"Brownfield (existing CI / hooks / tracked AGENTS.md)"| REC_B["Recommend: in-repo-untracked + advisory/scoped + respect_existing_hooks"]

    REC_G --> P2["Phase 2: Co-Creation (Interactive Prompts or Explicit Flags)"]
    REC_B --> P2

    P2 --> CHOICES["Select Profile, Workflow Preset, Enforcement,<br/>Approval Mode, Delivery Strategy, Verification Mode"]
    CHOICES --> BOOT["Bootstrap Layout + Chain Hooks + Register Workflow"]
    BOOT --> PREVIEW["Compile Mermaid Preview & Write WORKFLOW.md<br/>(docs/WORKFLOW.md or harness_home/WORKFLOW.md in stealth)"]
```

### Phase 1: Read-Only Inspection (`agent-harness inspect`)

You can run Phase 1 standalone at any time with **zero disk mutations**:

```bash
agent-harness inspect
agent-harness inspect --json
```

`inspect_repository()` (`src/agent_harness/core/inspect_repo.py`) scans:

1. **Git history & age profile:** `greenfield` vs. `brownfield` (`BROWNFIELD_COMMIT_THRESHOLD = 10` commits, or `>= 1` commit with `>= 50` tracked files).
2. **Technology stacks, manifests & lockfiles:** Python, Node, Go, Rust, Java, Ruby, .NET.
3. **CI providers & workflows:** GitHub Actions (`.github/workflows/*.yml`), GitLab CI, Jenkins, CircleCI, Azure Pipelines.
4. **Existing Git hook managers:** `core.hooksPath`, Husky (`.husky/`), `pre-commit` (`.pre-commit-config.yaml`), Lefthook (`lefthook.yml`), Overcommit (`.overcommit.yml`), and `.git/hooks/pre-commit`.
5. **Agent instruction files & tracked status:** `AGENTS.md`, `CLAUDE.md`, `CLAUDE.local.md`, `.claude/`, `.agents/`, `.cursorrules`, `.github/copilot-instructions.md` — noting whether each is Git-tracked.
6. **Repository scale & Git LFS:** Tracked file count and `.gitattributes` `filter=lfs` rules (flagging `recommend_sparse_worktree` at `>= 2000` files or LFS presence during inspection, while the runtime isolation engine dynamically activates sparse worktrees at `>= 5000` files, `>= 250 MB`, or LFS).

### Phase 2: Co-Creation, Explicit Choices & Mermaid Preview

In interactive terminals, `agent-harness setup` presents the inspection recommendations and lets you confirm or customize every dimension. In CI or scripted environments, pass `--non-interactive` with explicit flags:

```bash
# Greenfield team repo: tracked layout, strict governance, product-full workflow
agent-harness setup \
  --profile in-repo-tracked \
  --preset product-full \
  --enforcement strict \
  --approval-mode chat_or_cli \
  --delivery pull-request \
  --verification hybrid \
  --non-interactive

# Brownfield repo: zero-footprint stealth, advisory start, local verification
agent-harness setup \
  --profile in-repo-untracked \
  --preset dev-standard \
  --enforcement advisory \
  --approval-mode cli_only \
  --delivery branch-only \
  --verification local \
  --non-interactive
```

When `setup` finishes:
- It persists your choices in `<harness_home>/config.json` (and `governance.json`).
- It registers the selected workflow preset (`minimal`, `dev-standard`, `product-full`, or `hybrid-research`) with your chosen `delivery` and `verification` configuration.
- It writes `WORKFLOW.md` to `<docs_dir>/WORKFLOW.md` (tracked profiles) or `<harness_home>/WORKFLOW.md` (stealth profiles, keeping `git status` clean) and prints the compiled Mermaid preview plus explicit notices for any defaulted `delivery` or `verification` setting.
- Re-running with `--reconfigure` evolves the active workflow version (`v1 -> v2`) and regenerates `WORKFLOW.md`.

---

## 2. Greenfield vs. Brownfield Profiles & Adoption Ladder

Teams adopting `agent-harness` on an existing repository rarely want strict merge blocking on day one. `agent-harness` provides a **3-tier Governance Enforcement Ladder** paired with the [5 Storage Profiles](./storage-and-stealth-mode.md):

```mermaid
flowchart LR
    A["1. advisory<br/>(Observe & Warn)"] -->|"Team comfortable"| B["2. scoped<br/>(Enforce guarded_paths & new modules)"]
    B -->|"Full team rollout"| C["3. strict<br/>(Hard gate on guarded paths & trailers)"]
```

| Mode | `guard-commit` Behavior | `audit` Behavior | Recommended Scenario |
| :--- | :--- | :--- | :--- |
| **`advisory`** | Logs warnings on direct guarded commits but exits `0` (does not block). | Reports unmapped commits as advisory warnings and exits `0`. | **Brownfield onboarding** alongside existing CI/hooks so teams observe coverage before enforcing gates. |
| **`scoped`** | Blocks direct commits on the protected branch only for `guarded_paths` globs (e.g., newly adopted `src/payments/**` modules). | Enforces task mapping and receipts on `guarded_paths` since `audit_since` (exits `1` on violations). | **Incremental brownfield adoption**, migrating module by module without disrupting legacy directories. |
| **`strict`** | Hard-blocks any unmapped guarded commit on the protected branch (exit `1`). | Fails (`exit 1`) on any unmapped commit, missing receipt, or dirty checkout. | **Greenfield projects** and mature team-adopted repositories. |

### Recommended Starting Matrix

| Repository Context | Recommended `--profile` | Recommended `--enforcement` | Why |
| :--- | :--- | :--- | :--- |
| **Greenfield** (new repo) | `in-repo-tracked` | `strict` | Full team visibility in `.harness/`, `docs/tasks/`, and `.githooks/` from commit 1. |
| **Brownfield + existing CI / hooks** | `in-repo-untracked` or `external-home` | `advisory` | Zero footprint in `git status` and `.gitignore`; existing team hooks and `AGENTS.md` remain untouched. |
| **Brownfield + tracked `AGENTS.md` / `CLAUDE.md`** | `in-repo-untracked` or `external-home` | `advisory` -> `scoped` | Avoids modifying team-owned instruction files; global `SessionStart` hooks inject harness rules additively. |
| **Graduating from solo stealth to team-wide** | `storage migrate --to in-repo-tracked` | `scoped` -> `strict` | Atomically promotes `.harness/` and `docs/` with SHA-256 verification and `audit_since` baseline tagging. |

---

## 3. Git Hook Coexistence (Husky, `pre-commit`, Lefthook)

Brownfield repositories frequently manage Git hooks with Husky, `pre-commit`, Lefthook, Overcommit, or custom `.git/hooks/pre-commit` scripts. By default (`respect_existing_hooks=True`, CLI flag `--respect-existing-hooks`), `agent-harness` **never clobbers** existing hooks:

| Detected Hook Setup | Non-Stealth Behavior (`respect_existing_hooks=True`) | Stealth Profile Behavior (`in-repo-untracked`, `external-home`) |
| :--- | :--- | :--- |
| **Husky (`.husky/pre-commit`)** | Idempotently appends a managed `agent-harness guard-commit` block inside `.husky/pre-commit` (`husky_chained`). | Never modifies tracked `.husky/pre-commit`; preserves `core.hooksPath` and prints a manual chaining hint if desired. |
| **Husky (`.husky/` without `pre-commit`)** | Preserves `core.hooksPath` without overwriting and emits a chaining instruction. | Preserves `core.hooksPath` with zero repo edits. |
| **`pre-commit` / Lefthook / Overcommit** (with unset `core.hooksPath`) | Chains inside `<git-common-dir>/hooks/pre-commit` without setting `core.hooksPath=.githooks`. | Chains inside `<git-common-dir>/hooks/pre-commit` without touching `.gitignore` or `core.hooksPath`. |
| **Pre-existing `.git/hooks/pre-commit`** | Backs up original script to `pre-commit.pre-harness` and chains it before `agent-harness guard-commit`. | Same safe backup (`pre-commit.pre-harness`) + chained execution in `<git-common-dir>/hooks/pre-commit`. |
| **Custom `core.hooksPath` (non-`.githooks`)** | Preserves `core.hooksPath` and instructs how to chain `guard-commit` (unless `--overwrite-hooks` is explicitly passed). | Always preserves `core.hooksPath` (never overwrites). |
| **Clean repo (no external hooks)** | Sets `git config core.hooksPath .githooks` (for tracked profiles). | Installs directly into `<git-common-dir>/hooks/pre-commit`. |

> **Tip:** To force `.githooks` over existing hook managers in a tracked repository, pass `--overwrite-hooks` to `agent-harness bootstrap`.

---

## 4. Explicit Delivery & Verification Composition

`setup` never silently chooses hidden defaults for how work is verified or delivered. Instead, it composes explicit selections from your flags (or interactive prompts), inspection signals, and the chosen workflow preset:

- **Delivery Strategy (`--delivery`):**
  - `local-merge`: Merges verified task branches into the protected branch via `--no-ff` (`merge_owner: "harness"`). Typical for solo repos or `minimal`.
  - `pull-request`: Delivers via pull request (`merge_owner: "human"`). Recommended automatically when CI providers (`.github/workflows/`, `.gitlab-ci.yml`, etc.) are detected and the preset specifies it.
  - `branch-only`: Leaves verified work on `task/<ID>` branches for manual review/integration (used by `hybrid-research`).
- **Verification Mode (`--verification`):**
  - `local`: Runs `verify_commands` locally in the isolated worktree and writes a signed HMAC receipt.
  - `ci`: Relies on remote CI workflow verification bound to the exact commit SHA.
  - `hybrid`: Runs local verification first and combines it with CI verification (`product-full` default).

Whenever `delivery` or `verification` comes from a preset or inspection recommendation rather than `--delivery` / `--verification`, `setup` prints an explicit notice showing the active value and the exact `--reconfigure` command to change it.

---

## 5. Verifying Setup Health (`doctor` & `storage status`)

After running `setup`, verify your environment with read-only diagnostics:

```bash
# Check active layout, profile, trailers, lease sync, and git cleanliness
agent-harness storage status

# Run full live diagnostics (hooks, stealth leaks, permissions, worktrees, gh/glab)
agent-harness doctor
```

If you start in `in-repo-untracked` or `external-home` during evaluation and later decide to adopt `agent-harness` team-wide, graduate cleanly with:

```bash
agent-harness storage migrate --to in-repo-tracked --dry-run
agent-harness storage migrate --to in-repo-tracked
```

---

## See Also

- [Custom, Mutable Workflows & Live Flowcharts](./custom-workflows.md)
- [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md)
- [ADR 0002: Declarative Mutable Workflows](../adr/0002-declarative-mutable-workflows.md)
- [ADR 0003: Stealth and Untracked Storage Profiles](../adr/0003-stealth-and-untracked-storage-profiles.md)
- [CLI Reference](../reference/cli-reference.md)
