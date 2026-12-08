# Pull Request Delivery & Hybrid/CI Verification

`agent-harness` v2 decouples **local task verification**, **external CI verification**, and **branch delivery** so teams can keep fast local feedback loops while enforcing strict cryptographic proof, stacked pull request ordering, remote PR synchronization, and zero-leak stealth hygiene.

---

## 1. Explicit Delivery Strategies (Zero Silent Defaults)

Unlike tools that silently merge locally or silently open PRs without telling you, `agent-harness` requires an **explicit delivery strategy** resolved by `resolve_delivery_policy()` (`src/agent_harness/core/delivery.py`) in strict precedence order:

```text
CLI flags (--strategy, --merge-owner, --dependent-policy, --base, --draft, --push/--no-push)
  > Active workflow stage `delivery` block (workflow.json)
  > Project config `delivery` block (<harness_home>/config.json)
```

If no `strategy` is specified in any of those three layers, `deliver` refuses to guess and fails immediately with `DeliveryError("STRATEGY_REQUIRED")` (exit code `2`).

```mermaid
flowchart TD
    CMD["agent-harness deliver <ID>"] --> RES["resolve_delivery_policy()"]
    RES -->|"No strategy configured"| ERR["Exit 2: STRATEGY_REQUIRED"]
    RES -->|"local-merge (or merge alias)"| LM["Atomic git merge --no-ff into base_branch"]
    RES -->|"branch-only"| BO["Push task/<id> branch -> status: delivered"]
    RES -->|"pull-request"| PRBASE["resolve_delivery_base_branch()"]

    PRBASE -->|"wait_for_merge"| BASE_MAIN["--base main (or configured base_branch)"]
    PRBASE -->|"stacked_pr + 1 unmerged parent"| BASE_STK["--base task/<parent> + Stack Base section"]

    BASE_MAIN --> PROV["DeliveryProvider.deliver()"]
    BASE_STK --> PROV

    PROV -->|"merge_owner: human"| WAIT["PR opened -> awaiting_review / pr_open"]
    PROV -->|"merge_owner: harness"| IMM["gh pr merge immediately -> merged"]
    PROV -->|"merge_owner: auto"| AUTO["gh pr merge --auto -> awaiting_review"]
```

### Delivery Strategies

| Strategy | Behavior | Resulting Task Status |
| :--- | :--- | :--- |
| **`local-merge`** | Atomic `git merge --no-ff` into `--into` / `base_branch` (alias: `agent-harness merge <ID>`). Writes `merge_commit` into `<ID>.md` and trailers per `storage.trailers`. | `merged` |
| **`pull-request`** | Pushes `task/<id>` (unless `--no-push` or `push: false`), renders a clean PR body, resolves stacked base branch if applicable, and creates or updates a PR via `DeliveryProvider`. | `awaiting_review` (or `pr_open` if `--draft`, or `merged` if `merge_owner: harness`) |
| **`branch-only`** | Pushes `task/<id>` to `remote` (when `push: true`) without opening a PR or merging into `main`. Useful for review-by-branch or research handoffs. | `delivered` |

### Merge Ownership (`merge_owner`)

For `pull-request` deliveries, `merge_owner` explicitly declares who is authorized to press the merge button:

- **`human`** (default for PRs): Opens or updates the PR and leaves it in `awaiting_review` (or `pr_open` when `--draft` is set). A human reviews and merges remotely; `agent-harness sync` reconciles state afterward.
- **`harness`**: Immediately executes `gh pr merge <ref> --<merge_method>` after creating/updating the PR, refreshes PR status, transitions the task to `merged`, and cleans up the task worktree.
- **`auto`**: Enables GitHub auto-merge (`gh pr merge <ref> --auto --<merge_method>`) so GitHub merges automatically once branch protection and required CI checks pass.

> **Pre-delivery Hard Gate:** Regardless of strategy, `cmd_deliver` validates that the task is in a deliverable status (`done` or `verified`, plus `awaiting_review`/`pr_open` for updating an existing PR), its worktree has no uncommitted changes, its HMAC verification receipt matches the branch's exact `tree_sha` and `head_sha` ancestry, `ci_evidence` (if present) passes validation, and all committed paths stay within `owned_paths`.

---

## 2. Stacked PRs vs. `wait_for_merge`

When task `T02` depends on `T01` (`depends_on: [T01]`), `dependent_policy` controls **both** when `T02` unlocks in `next` / `claim` and which base branch `T02`'s PR targets.

### Precedence for `dependent_policy`

1. CLI flag (`--dependent-policy` or `--stacked` on `deliver`)
2. Task frontmatter / metadata (`dependent_policy`)
3. Active workflow stage `delivery.dependent_policy`
4. Project `config.json` `delivery.dependent_policy`
5. Default: `"wait_for_merge"`

```mermaid
flowchart LR
    T1["Parent T01<br/>(branch: task/t01)"] -->|"wait_for_merge (default)"| W["T02 blocked until T01 is<br/>merged / delivered / done"]
    T1 -->|"stacked_pr"| S["T02 unlocks once T01 is<br/>verified / pr_open / awaiting_review"]
    S --> PR2["deliver T02 --strategy pull-request --stacked"]
    PR2 -->|"1 unmerged parent"| BASE["PR targets --base task/t01"]
    PR2 -->|"Multiple unmerged parents<br/>without --base"| ERR["Exit 1: AMBIGUOUS_STACK_BASE"]
```

### Policy Comparison

- **`wait_for_merge`** (default): `T02` stays blocked until `T01` reaches `merged` or `delivered` (or `done` with merge record / `--no-worktree`). `T02`'s PR targets `main` (or configured `base_branch`).
- **`stacked_pr`**: `T02` unlocks in `compute_ready_wave()` as soon as `T01` reaches `verified`, `pr_open`, `awaiting_review`, `done`, `merged`, or `delivered`. When you run `agent-harness deliver T02 --strategy pull-request --stacked` (or when `dependent_policy: "stacked_pr"` is configured):
  - `resolve_delivery_base_branch()` checks `T02.depends_on`.
  - If exactly **one** parent is unmerged, `T02` targets `task/<parent>` as `--base` and adds a `## Stack Base` section to the PR description.
  - If **multiple** parents are unmerged, `AMBIGUOUS_STACK_BASE` is raised unless you pass an explicit `--base <branch>`.
  - An explicit `--base <branch>` always overrides automatic parent-branch resolution.

---

## 3. Verification Modes (`local`, `ci`, `hybrid`) & `ci_evidence`

`verify_task_with_mode()` (`src/agent_harness/core/ci_verify.py`) supports three verification modes, configurable via CLI (`verify --mode`), workflow stage `verification` block, or `config.json` `verification` block:

| Mode | Execution Behavior | Clean Worktree Required? | Receipt `ci_evidence` |
| :--- | :--- | :--- | :--- |
| **`local`** | Runs `verify_commands` inside the locked worktree. | Checked via `owned_paths` boundary validation | Omitted (`{}`), preserving byte-compatible legacy HMACs. |
| **`ci`** | Queries/watches external CI workflow runs via `CiProvider` (optionally pushing first with `--push`). | Yes (`DIRTY_WORKTREE` exits `3` if uncommitted files exist) | Populated and HMAC-signed. |
| **`hybrid`** | Runs `verify_commands` locally **first**; only if all local commands pass does it verify clean worktree and invoke `CiProvider`. | Yes before CI phase (`DIRTY_WORKTREE` exits `3`) | Populated (or marked `skipped: true` if local failed) and HMAC-signed. |

```mermaid
flowchart TD
    V["agent-harness verify T01 --agent worker-1 --mode hybrid --push"] --> LOC["Run local verify_commands<br/>inside locked worktree"]
    LOC -->|"Any local command fails"| ABORT["Abort before pushing or polling CI<br/>(ci_evidence.skipped = true, exit 1)"]
    LOC -->|"All local commands pass"| CLEAN{"Worktree clean?"}
    CLEAN -->|"Dirty"| DIRTY["Exit 3: DIRTY_WORKTREE"]
    CLEAN -->|"Clean"| PUSH["Push task/t01 if --push or verification.push"]
    PUSH --> SHA["Read exact local head_sha & tree_sha"]
    SHA --> CI["CiProvider.trigger_or_watch(branch, head_sha, workflows)"]
    CI --> CHECK{"Every run matches<br/>head_sha == local head_sha<br/>and conclusion == success?"}
    CHECK -->|"Mismatch or failure"| FAIL["Write failing receipt (exit 1)<br/>HEAD_SHA_MISMATCH / CI_CHECK_FAILED"]
    CHECK -->|"All match & pass"| SIGN["Embed ci_evidence + sign HMAC-SHA256 receipt"]
```

### Exact `head_sha` Binding & Anti-Forgery

`build_ci_evidence()` and `validate_ci_evidence()` enforce strict cryptographic and commit-level binding:

1. **Exact `head_sha` check:** Every `CiCheckResult` returned by `CiProvider` must have `check.head_sha == local_head_sha`. Runs from stale commits on the same branch are rejected with `HEAD_SHA_MISMATCH` (or `CI_RUN_HEAD_SHA_MISMATCH`).
2. **Requested workflow completeness:** Every workflow specified via `--ci-workflow <name>` (or `verification.ci_workflows`) must have a matching passing run (`MISSING_CI_WORKFLOW` otherwise).
3. **HMAC-SHA256 inclusion:** `ci_evidence` is serialized inside the receipt JSON (`<state_dir>/receipts/<ID>-attempt-<N>.json`) and covered by the receipt `digest` and `hmac` / `hmac_sha256` signature (`<git-common-dir>/harness/secret`). Any manual edit to `ci_evidence` invalidates the HMAC and is rejected with exit code `3` by `complete` and `deliver`.

> **Legacy Compatibility:** When running in `local` mode (`ci_evidence` empty), `VerificationReceipt.to_dict()` omits `ci_evidence` completely so legacy receipt digests and HMACs remain identical. See [`VerificationReceipt` Schema](../reference/schemas.md#9-verificationreceipt-with-ci_evidence).

---

## 4. Remote PR Sync (`agent-harness sync`)

When pull requests are opened with `merge_owner: human` or `merge_owner: auto`, the local repository does not automatically know when a reviewer merges a PR on GitHub. `agent-harness sync` (`sync_deliveries()` in `src/agent_harness/core/delivery.py`) reconciles remote PR status with local board and lease state:

```mermaid
sequenceDiagram
    participant Dev as Developer / Orchestrator
    participant CLI as agent-harness sync
    participant GH as GitHubDeliveryProvider (gh pr view)
    participant Local as Board & Worktrees

    Dev->>CLI: agent-harness sync --json
    CLI->>GH: sync_status() for tasks in awaiting_review / pr_open
    GH-->>CLI: state=MERGED, mergeCommit=abc123, number=42
    CLI->>Local: Update state.json & <ID>.md (status: merged, merge_commit: abc123)
    CLI->>Local: Append TASK_MERGED event to events.jsonl
    CLI->>Local: Remove .worktrees/<ID> + git worktree prune
    CLI->>Local: Recompute unlocked_dependents & ready_wave
    CLI-->>Dev: JSON report (merged_tasks, unlocked_dependents, cleaned_worktrees, ready_wave)
```

For PRs that remain open (`pr_open`, `awaiting_review`, or `closed` without merge), `sync` updates `delivery_status` on the task board/state and logs `TASK_DELIVERY_SYNCED` without prematurely unlocking `wait_for_merge` dependents.

---

## 5. Stealth PR Hygiene

When a repository uses a stealth storage profile (`in-repo-untracked` or `external-home`) or sets `storage.trailers` to anything other than `"commit"` (`git-notes` or `external-ledger`), `cmd_deliver` automatically activates `stealth=True`. See [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md).

In `stealth=True` mode, `render_pr_body()` and `GitHubDeliveryProvider` guarantee zero harness footprint on GitHub:

- **No `Harness-*` trailers:** The `---` footer containing `Harness-Task`, `Harness-Capability`, `Harness-Verified-Tree`, `Harness-Receipt-HMAC`, and any custom `--trailer` values is completely omitted from PR bodies (and from `local-merge` commit messages).
- **Clean PR titles:** The task ID prefix (`T01: `) is omitted from default PR titles, and `scrub_stealth_title()` strips any residual `[agent-harness]` or `Harness-*` prefixes.
- **Defense-in-depth body scrubbing:** `scrub_stealth_text()` strips any `Harness-*:` lines, `<!-- agent-harness ... -->` HTML comments, branding lines (`Generated by agent-harness...`), and `agent-harness` tokens from custom PR bodies while preserving clean engineering sections:
  - `## Summary`
  - `## Stack Base` (for stacked PRs)
  - `## Definition of Done` (checked DoD items)
  - `## Verification` (commands + CI run status links)
  - `## Related Pull Requests` (optional cross-repo PR links)

---

## 6. GitHub Reusable Workflow Setup (`.github/workflows/governance.yml`)

`agent-harness` ships both a reusable workflow definition (`.github/workflows/governance.yml` in this repository) and bootstrap templates (`src/agent_harness/templates/github/`).

### Reusable Workflow Contract (`.github/workflows/governance.yml`)

The reusable workflow exposes `on: workflow_call` with:

- `harness-repo` _(required string)_: GitHub `OWNER/REPO` hosting `agent-harness`.
- `harness-ref` _(string, default `"v1"`)_: Git tag, branch, or commit SHA to install.
- `protected-branch` _(string, default `"main"`)_: Protected branch audited by `agent-harness audit`.
- `python-version` _(string, default `"3.12"`)_: Python version used in CI.
- `check-hooks` _(boolean, default `true`)_: Runs `sh -n .githooks/pre-commit` when present.

Inside the job, CI checks out full history (`fetch-depth: 0`), ensures the local `protected-branch` ref matches `origin/<protected-branch>` (so stateless `audit` works reliably in detached PR checkouts), and executes:

1. `agent-harness validate-plan`
2. `agent-harness audit`
3. `sh -n .githooks/pre-commit` (when `check-hooks: true`)

### Generating Downstream Workflows with `bootstrap`

```bash
# Generate .github/workflows/harness-governance.yml calling the reusable workflow:
agent-harness bootstrap --github-repo caiocoswosk/agent-harness --harness-ref v2.0.0

# Or generate a standalone inline workflow (when --github-repo is omitted):
agent-harness bootstrap
```

Generated caller workflow example (`.github/workflows/harness-governance.yml`):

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
    uses: caiocoswosk/agent-harness/.github/workflows/governance.yml@v2.0.0
    with:
      protected-branch: main
      harness-repo: caiocoswosk/agent-harness
      harness-ref: v2.0.0
```

*(Pass `--no-ci` to `agent-harness bootstrap` in stealth or local-only repositories to skip generating `.github/workflows/harness-governance.yml`.)*

---

## 7. Pluggable `DeliveryProvider` & `CiProvider` (`github://` and `plugin://`)

Core delivery and CI orchestration depend only on two `@runtime_checkable` Protocols in `src/agent_harness/core/ports.py`, resolved by `PluginRegistry` (`src/agent_harness/providers/registry.py`):

- **`DeliveryProvider`**:
  - `deliver(task, *, branch, base_branch="main", title="", body="", strategy="pull-request", merge_owner="human", stealth=False, dry_run=False, metadata=None) -> DeliveryResult`
  - `sync_status(task, *, branch="", pr_number=None, pr_url="") -> DeliveryResult`
- **`CiProvider`**:
  - `trigger_or_watch(*, branch, head_sha, workflows=(), timeout_sec=600, poll_interval_sec=10) -> list[CiCheckResult]`
  - `get_status(*, branch, head_sha, workflows=()) -> list[CiCheckResult]`

### URI Resolution Precedence

1. Explicit CLI flag: `--delivery-provider <uri>` / `--ci-provider <uri>`
2. Environment variables: `HARNESS_DELIVERY` / `HARNESS_CI`
3. `<harness_home>/local.json`: `providers.delivery` / `providers.ci` (or top-level `delivery_uri` / `ci_uri`)
4. Built-in default: `github://` (`GitHubDeliveryProvider` and `GitHubCiProvider`, backed by the `gh` CLI subprocess)

### URI Examples

```bash
# Built-in GitHub provider targeting an explicit owner/repo and remote
agent-harness deliver T01 --strategy pull-request --delivery-provider "github://my-org/my-repo?remote=upstream"

# Built-in GitHub Actions CI provider
agent-harness verify T01 --agent worker-1 --mode hybrid --ci-workflow ci.yml --ci-provider "github://my-org/my-repo"

# Custom Python plugin implementing DeliveryProvider / CiProvider (e.g., GitLab, Forgejo, Buildkite)
export HARNESS_DELIVERY="plugin://my_org.harness_plugins:GitLabDeliveryProvider/group/project?token_env=GITLAB_TOKEN"
export HARNESS_CI="plugin://my_org.harness_plugins:BuildkiteCiProvider/my-org/my-pipeline"
```

---

## Related Documentation

- [CLI Reference (`verify`, `deliver`, `sync`, `merge`)](../reference/cli-reference.md#delivery-merge-governance--runtime-hook-commands)
- [Schemas (`VerificationReceipt` with `ci_evidence`, `delivery` / `verification` config)](../reference/schemas.md#9-verificationreceipt-with-ci_evidence)
- [Custom, Mutable Workflows & Live Flowcharts](./custom-workflows.md)
- [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md)
