# Multi-Repo Workspaces (Without an Extra Git Repository)

When a single product feature spans multiple independent repositories — for example, a Go `payments-service`, a Node `bff-api`, and a React `web-frontend` — `agent-harness` coordinates planning, cross-repo contracts, parallel task execution, and linked pull requests **without ever creating an extra control-plane Git repository**.

Instead, a **Workspace** is a lightweight local or virtual configuration (`workspace.json`) connecting existing Git repositories on your machine. Each attached repository remains 100% independent and preserves its own stack, CI pipeline, verification mode, delivery strategy, and storage/stealth profile.

> **Architectural rationale:** See [ADR 0005: Multi-Repo Workspaces Without an Extra Control-Plane Git Repository](../adr/0005-multi-repo-without-control-plane-repo.md).

---

## 1. Two Workspace Modes (Zero Extra Git Repo)

`agent-harness` supports two workspace layouts backed by the exact same engine (`src/agent_harness/core/workspace.py`). Neither mode ever runs `git init` in the workspace root; in fact, `workspace create` rejects any parent folder that is already inside a Git repository (`WORKSPACE_IS_GIT_REPO`), and `workspace audit` flags any `.git` found at the workspace root.

```mermaid
flowchart TD
    subgraph MODE1["Mode 1: Parent-Folder Workspace (Not a Git Repo)"]
        PF["~/Projects/my-platform/"]
        PF_CFG["~/Projects/my-platform/.harness/workspace.json"]
        PF_DOCS["~/Projects/my-platform/.harness/docs/"]
        R1["payments-service/ (Git Repo 1)"]
        R2["bff-api/ (Git Repo 2)"]
        R3["web-frontend/ (Git Repo 3)"]
        PF --- PF_CFG
        PF --- PF_DOCS
        PF --- R1
        PF --- R2
        PF --- R3
    end

    subgraph MODE2["Mode 2: Virtual Workspace (Scattered Repos)"]
        XDG_REG["XDG_CONFIG_HOME/agent-harness/workspaces.json"]
        XDG_WS["XDG_DATA_HOME/agent-harness/workspaces/checkout/workspace.json"]
        S1["~/work/payments-service (Git Repo 1)"]
        S2["~/src/bff-api (Git Repo 2)"]
        S3["~/front/web-frontend (Git Repo 3)"]
        XDG_REG --> XDG_WS
        XDG_WS -.-> S1
        XDG_WS -.-> S2
        XDG_WS -.-> S3
    end
```

### Mode 1: Parent-Folder Workspace (`--dir`)

Best when your service repositories already live as sibling folders under a common non-Git parent directory (easy to open together in one editor or agent session):

```bash
# Create a parent-folder workspace (writes ~/Projects/my-platform/.harness/workspace.json)
agent-harness workspace create my-platform \
  --dir ~/Projects/my-platform \
  --repo payments-service=~/Projects/my-platform/payments-service \
  --repo bff-api=~/Projects/my-platform/bff-api

# Attach another sibling repository later
agent-harness workspace attach web-frontend ~/Projects/my-platform/web-frontend \
  --workspace ~/Projects/my-platform
```

### Mode 2: Virtual Workspace (`--virtual`)

Best when your repositories are scattered across unrelated paths on disk and you do not want to move directories:

```bash
# Create a virtual workspace under $XDG_DATA_HOME/agent-harness/workspaces/checkout-platform/
# and index it in $XDG_CONFIG_HOME/agent-harness/workspaces.json
agent-harness workspace create checkout-platform \
  --virtual \
  --repo payments-service=~/work/payments-service \
  --repo bff-api=~/src/bff-api

# Attach a third scattered repo by workspace name
agent-harness workspace attach web-frontend ~/front/web-frontend \
  --workspace checkout-platform
```

### Automatic Discovery & Per-Repo Independence

Running `workspace status`, `workspace audit`, or `ref resolve` from inside the parent folder, any attached repository, any nested subdirectory, or even an external linked Git worktree automatically discovers the active workspace (or you can pass `--workspace <name|path>` explicitly).

```bash
agent-harness workspace status
agent-harness workspace audit --json
```

Each repository keeps its own independent configuration:

- **Workspace owns:** cross-service workflows, shared architecture/contract docs (`docs_dir` or online via MCP/Notion/Confluence/Figma), cross-repo task dependencies (`depends_on`), versioned cross-repo refs (`cross_repo_refs`), coordinated PR cross-links, and consolidated status/audit.
- **Each Repo owns:** its own language/toolchain, `guarded_paths`, storage profile (`in-repo-tracked`, `in-repo-untracked`, or `external-home`), verification mode (`local`, `ci`, or `hybrid`), and delivery strategy (`local-merge`, `pull-request`, or `branch-only`).

---

## 2. Repo-Scoped Ownership: `(repo, path)`

In single-repo projects, two parallel tasks touching `src/index.ts` collide and are serialized. In multi-repo projects, `bff-api` and `web-frontend` both routinely have `src/index.ts`, `package.json`, or `src/routes/**`.

`agent-harness` scopes ownership conflict detection to `(repo, path)` via `repo_owned_sets_overlap()` across `validate-plan`, `next`, `claim`, and `add-task`:

- **Different repos (`repo="bff-api"` vs. `repo="web-frontend"`):** Identical paths (`src/index.ts`, `src/**`) **never** collide — both tasks validate cleanly, enter the same parallel wave in `next`, and can be claimed concurrently.
- **Same repo (`repo="bff-api"` vs. `repo="bff-api"`, or both empty):** Uses exact glob intersection (`owned_sets_overlap`), preserving 100% single-repo safety.

```bash
# Register two parallel tasks touching identical paths in different repos (zero false collision!)
agent-harness add-task \
  --id T01 \
  --title "Expose Pix endpoint in BFF" \
  --plan-doc docs/plans/pix-checkout.md \
  --repo bff-api \
  --owned "src/index.ts" \
  --owned "src/routes/checkout.ts" \
  --cross-repo-ref "payments-service@main:openapi.yaml" \
  --verify "npm test" \
  --dod "Pix endpoint matches payments-service OpenAPI contract"

agent-harness add-task \
  --id T02 \
  --title "Render Pix option in checkout UI" \
  --plan-doc docs/plans/pix-checkout.md \
  --repo web-frontend \
  --owned "src/index.ts" \
  --owned "src/components/Checkout.tsx" \
  --cross-repo-ref "bff-api@task/t01:src/routes/checkout.ts" \
  --verify "npm test" \
  --dod "Checkout screen renders Pix option from BFF contract"
```

When serialized to `<tasks_dir>/<ID>.md`, `repo` and `cross_repo_refs` appear in YAML frontmatter only when non-empty, keeping single-repo task files byte-compatible with v1.

---

## 3. Strictly Versioned Cross-Repo References (`<repo>@<ref>:<path>`)

A classic multi-repo failure mode is telling a frontend worker to read `../bff-api/src/routes/checkout.ts` directly from disk: `bff-api` might currently have an unrelated WIP branch checked out, dirty uncommitted files, a stale local `main` behind `origin/main`, or an unmerged task branch (`task/t01`).

`agent-harness` unconditionally rejects unversioned cross-repo paths (such as `bff-api:src/index.ts` or `../bff-api/src/index.ts`) and enforces the strict `<repo>@<ref>:<path>` syntax:

| Reference Example | Resolution Source | Use Case |
| :--- | :--- | :--- |
| `payments-service@main:openapi.yaml` | Local `main` commit SHA (with behind-`origin/main` warning if lagging) | Consume stable default-branch contract |
| `bff-api@task/t01:src/routes/checkout.ts` | Latest passing verification receipt `head_sha` for `T01` (falls back to Git branch `task/t01`) | Consume an unmerged upstream task's exact verified contract |
| `payments-service@v2.4.0:openapi.yaml` | Git tag `v2.4.0` commit SHA | Pin to a specific service release |
| `bff-api@a1b2c3d4:src/types.ts` | Exact commit SHA | Pin to an immutable commit |

### Resolving & Materializing Read-Only Snapshots

```bash
# Resolve and inspect exact committed content via `git show <sha>:<path>`
# (completely immune to whatever branch or dirty edits exist in bff-api's working tree)
agent-harness ref resolve "bff-api@main:src/routes/checkout.ts" --json

# Also materialize a read-only (0444) snapshot under <state_dir>/cross-refs/
agent-harness ref resolve "bff-api@task/t01:src/routes/checkout.ts" --materialize --json
```

### Drift Detection (`CROSS_REPO_REF_DRIFT`)

Every resolved reference records its exact `resolved_sha` and `content_sha256`. If the upstream ref advances (for example, `bff-api@task/t01` receives a new verified attempt or `payments-service@main` merges a breaking schema update) after downstream work started, `detect_cross_repo_drift()` / `workspace_audit()` emits a structured `CROSS_REPO_REF_DRIFT` error finding with both `recorded_sha` and `current_sha` so the Orchestrator knows downstream workers must re-sync.

---

## 4. End-to-End Cross-Repo Flow & Coordinated PR Cross-Links

```mermaid
flowchart TD
    subgraph WS["Workspace (Zero Extra Git Repo)"]
        PLAN["1. Orchestrator inspects payments + bff + web and defines API contract"]
        SPLIT["2. Register repo-scoped tasks (T01 payments, T02 bff, T03 web)"]
        PLAN --> SPLIT
    end

    subgraph EXEC["Isolated Execution per Repository"]
        T01["T01 in payments-service (repo=payments-service) -> verify -> PR #101"]
        T02["T02 in bff-api (repo=bff-api, depends_on=T01) -> ref resolve -> verify -> PR #54"]
        T03["T03 in web-frontend (repo=web-frontend, depends_on=T02) -> ref resolve -> verify -> PR #88"]
    end

    subgraph DELIVER["Coordinated PR Delivery & Merge Order"]
        LINKS["deliver injects Related Pull Requests table and topological merge order (stealth-safe)"]
        SYNC["workspace status & workspace audit track cleanliness and drift"]
    end

    SPLIT --> T01
    SPLIT --> T02
    SPLIT --> T03
    T01 --> T02 --> T03
    T01 --> LINKS
    T02 --> LINKS
    T03 --> LINKS
    LINKS --> SYNC
```

### Contract-First Parallelism vs. Strict Dependencies

- **Parallel (Contract-First):** Once the API contract is agreed, `T01`, `T02`, and `T03` have distinct `repo` values and no blocking `depends_on` edges — all three run concurrently in their own worktrees.
- **Sequential (Strict Dependency):** When `T02` must wait for `T01` (for example, a published package or verified endpoint contract), declare `--depends-on T01` (optionally paired with `--cross-repo-ref "payments-service@task/t01:openapi.yaml"`).

### Automatic PR Cross-Links & Topological Merge Order

When `agent-harness deliver <ID> --strategy pull-request` delivers a task belonging to a multi-repo or sibling-PR group, `cmd_deliver` calls `build_coordinated_pr_links()` using Kahn's topological sort over `depends_on` and injects a **Related Pull Requests** section into the PR body:

- Shows the exact **recommended merge order** grouped into parallel waves (e.g., `` `payments-service` (#101) -> `bff-api` (#54) + `analytics-service` (#19) -> `web-frontend` (#88) ``).
- Marks the current PR with `**(this PR)**` and links every sibling PR.
- **Respects stealth mode:** When the active repository uses a stealth storage profile (`in-repo-untracked`, `external-home`) or non-commit trailers, all Agent Harness branding and `Harness-*` metadata are omitted from both the PR body and the coordinated PR table.

---

## 5. Solo vs. Team Setups (Still Zero Extra Git Repo)

| Setup | Where `workspace.json`, Tasks & Docs Live | Repo Footprint |
| :--- | :--- | :--- |
| **Solo developer (or stealth company adoption)** | 100% local in `<parent>/.harness/` (parent-folder) or `~/.local/share/agent-harness/workspaces/<name>/` (virtual). Docs live locally in `docs_dir` (or Obsidian/external dir). | **Zero** commits or untracked noise in company repos (pair with `in-repo-untracked` or `external-home` per repo). |
| **Team collaboration across services** | Shared task board points to the team's existing cross-repo tracker (GitHub Projects/Issues, Linear, Jira via board provider / MCP) and shared docs live in Notion, Confluence, or Figma (`mcp://` / `url://` artifacts). Each developer only maps local clone paths via `workspace attach`. | **Zero** extra control-plane Git repo; each service keeps its own native PR/CI flow. |

---

## Related Documentation

- [ADR 0005: Multi-Repo Workspaces Without an Extra Control-Plane Git Repository](../adr/0005-multi-repo-without-control-plane-repo.md)
- [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md)
- [PR Delivery & Hybrid/CI Verification](./pr-and-ci-verification.md)
- [Custom, Mutable Workflows](./custom-workflows.md)
- [CLI Reference](../reference/cli-reference.md)
- [Configuration & Artifact Schemas](../reference/schemas.md)
