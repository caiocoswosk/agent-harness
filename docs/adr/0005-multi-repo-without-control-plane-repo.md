# ADR 0005: Multi-Repo Workspaces Without an Extra Control-Plane Git Repository

- **Status:** Accepted
- **Date:** 2026-12-08
- **Scope:** Phase E (`V2-14`–`V2-15`)

---

## Context

Real-world software platforms frequently decompose services into independent Git repositories (for example, `payments-service`, `bff-api`, and `web-frontend`) with distinct languages, CI pipelines, branch protections, and harness adoption levels (e.g., one repository tracked and another operating in stealth `in-repo-untracked` or `external-home` mode).

Historically, multi-repo orchestration tools force teams into one of two painful compromises:

1. **Creating an extra "control-plane" Git repository** (or Git submodules / meta-repo) solely to hold orchestration state, plans, and cross-service tasks — adding operational overhead, extra review bureaucracy, and friction in organizations where teams cannot spin up new repositories casually.
2. **Reading sibling repositories via raw relative filesystem paths** (e.g., `../bff-api/src/routes/checkout.ts`), which silently reads whatever stale branch or uncommitted dirty files happen to be checked out on disk, causing nondeterministic agent builds and contract drift.

Additionally, single-repo ownership checks (`owned_paths`) cause false collisions whenever two parallel tasks in *different* repositories touch identical relative paths such as `src/index.ts` or `package.json`.

## Decision

Implement a **zero-extra-Git-repo Multi-Repo Workspace Engine** (`src/agent_harness/core/workspace.py`) wired into the CLI (`src/agent_harness/cli.py`) and Docs-as-Code board (`src/agent_harness/providers/markdown_board.py`), using Python 3.10+ stdlib and Git only:

1. **Dual Workspace Modes (Strict Zero-Extra-Git Invariant):**
   - **Parent-Folder Workspace (`mode: "parent-folder"`):** Stores `<parent_dir>/.harness/workspace.json` inside an ordinary non-Git directory grouping sibling Git repositories. Explicitly rejects initializing inside any existing Git repository (`WORKSPACE_IS_GIT_REPO`).
   - **Virtual Workspace (`mode: "virtual"`):** Stores `<xdg_data>/agent-harness/workspaces/<name>/workspace.json` and indexes it in `<xdg_config>/agent-harness/workspaces.json`, connecting repositories scattered anywhere on disk.
   - Neither mode ever initializes a `.git` directory for the workspace, and `workspace audit` raises an error (`WORKSPACE_ROOT_IS_GIT_REPO`) if one is later created.
2. **Clean Workspace vs. Repository Separation:**
   - The workspace coordinates cross-service docs (`docs_dir`, or external `mcp://`/`url://` artifacts), cross-repo task graphs, versioned refs, and consolidated `workspace status` / `workspace audit`.
   - Every attached repository remains autonomous and retains its own storage profile, stealth rules, hooks, CI workflows, and delivery strategy.
3. **Repo-Scoped Ownership (`(repo, path)`):**
   - Introduce `repo_owned_sets_overlap(repo_a, paths_a, repo_b, paths_b)` and wire it into `validate-plan`, `next` (`compute_ready_wave`), `claim`, and `StateMirroredCoordinator`.
   - Tasks in different repositories never collide even when declaring identical relative paths; tasks in the same repository (including empty/default single-repo tasks) preserve exact glob intersection semantics.
   - Persist optional `repo` and `cross_repo_refs` fields on `TaskSpec` frontmatter only when non-empty so v1 single-repo Markdown files remain byte-compatible.
4. **Strictly Versioned Cross-Repo References (`<repo>@<ref>:<path>`):**
   - Enforce `<repo>@<ref>:<path>` syntax in `add-task --cross-repo-ref`, `validate-plan`, and `ref resolve`, unconditionally rejecting unversioned repo paths and raw filesystem traversals.
   - Resolve exact commit SHAs from verified task receipts (`task/<id>` -> latest passing receipt `head_sha`) or Git branches/tags/SHAs, and read bytes via `git show <sha>:<path>` — completely immune to the checked-out branch or dirty working tree of the target repository.
   - Support optional read-only (`0o444`) snapshot materialization (`--materialize` under `<state_dir>/cross-refs/`), behind-`origin` divergence warnings, and `CROSS_REPO_REF_DRIFT` detection whenever a recorded ref advances.
5. **Coordinated PR Cross-Linking & Topological Merge Order:**
   - Compute deterministic topological merge waves (`build_coordinated_pr_links`) from `depends_on` and inject cross-linked **Related Pull Requests** tables into `deliver --strategy pull-request` PR bodies while honoring stealth mode (`stealth=True` omits all Agent Harness branding and trailers).

## Consequences

### Positive
- **Zero repository sprawl:** Works immediately for both solo stealth adoption and multi-service teams without asking admins for a new Git repo or fighting submodules.
- **Deterministic cross-service contracts:** Reading via `git show <resolved_sha>:<path>` eliminates "works on my checked-out branch" bugs and catches silent upstream contract drift (`CROSS_REPO_REF_DRIFT`).
- **True cross-repo parallelism:** `(repo, path)` ownership allows Backend, BFF, and Frontend workers touching `src/index.ts` or `package.json` to run simultaneously in the same wave.
- **Clear review & deployment order:** Reviewers opening any service PR immediately see all sibling PRs and the exact topological merge order, with zero stealth leaks when stealth mode is active.

### Negative / Trade-offs
- **Local path mapping per workstation:** Because `workspace.json` is intentionally not committed to a central control-plane Git repo, each teammate in a multi-developer team runs `workspace attach` once to bind repo aliases to their local clone directories (while sharing tasks/docs via existing team tools such as GitHub Projects, Linear, Notion, or Confluence).
- **Explicit ref hygiene:** Authors must specify `@<ref>` on every cross-repo reference rather than pointing to raw relative paths on disk, which adds a small amount of explicit syntax in exchange for deterministic builds.

## References

- [Multi-Repo Workspaces Guide](../guides/multi-repo-workspaces.md)
- [ADR 0001: Zero-DB Git-Native State](./0001-zero-db-git-native-state.md)
- [ADR 0003: Stealth and Untracked Storage Profiles](./0003-stealth-and-untracked-storage-profiles.md)
- [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md)
- [CLI Reference](../reference/cli-reference.md)
