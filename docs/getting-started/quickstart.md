# 5-Minute Quickstart

Go from an unconfigured Git repository to your first verified, audited task merge in five minutes.

> **Prerequisites:** Python **3.10+**, Git, and `agent-harness` installed (`uv tool install`, `pipx install`, or `pip install`).

---

## Step 1 — Inspect Your Repository (Read-Only)

Before changing any file, inspect your repository's detected stacks, CI workflows, existing Git hooks, agent docs, and recommended profile:

```bash
cd /path/to/your-project
agent-harness inspect
```

Add `--json` for structured output. `inspect` performs zero disk mutations.

---

## Step 2 — Bootstrap Governance & Storage

Initialize `agent-harness` for your team repository (default `in-repo-tracked` profile):

```bash
agent-harness bootstrap --preset auto --runtimes all --commit
```

What this scaffolds:
- `.harness/config.json` (v2 storage & governance settings) and `.harness/governance.json` (protected branch, `guarded_paths`, `audit_since`).
- `.githooks/pre-commit` (or safely chains existing hooks when `--respect-existing-hooks` is active, which is the default).
- `AGENTS.md`, `CLAUDE.md`, `.claude/`, `.agents/`, and `.github/workflows/harness-governance.yml`.
- `docs/tasks/` and `docs/plans/`.
- With `--commit`, commits the baseline once and tags `harness-baseline` so `audit` starts clean.

> Want zero files tracked in Git? Pass `--profile in-repo-untracked` or `--profile external-home` (without `--commit`). See [Storage Profiles & Stealth Mode](../guides/storage-and-stealth-mode.md).

---

## Step 3 — Run Live Diagnostics (`doctor`)

Verify your runtime detection, storage footprint, hook syntax, worktrees, and optional `gh`/`glab` tooling:

```bash
agent-harness doctor
```

A healthy repository exits `0` with `✅` checks across all categories.

---

## Step 4 — Register a Task (`add-task`)

Every change to a guarded path begins with an explicit task definition containing disjoint `owned_paths`, objective `verify_commands`, and `dod` criteria:

```bash
agent-harness add-task \
  --title "Add healthcheck endpoint" \
  --plan-doc docs/plans/healthcheck.md \
  --owned "src/health/**" \
  --verify "python3 -m unittest discover -s tests" \
  --dod "GET /health returns 200 JSON"
```

This creates `docs/tasks/T01.md` (with deterministic YAML frontmatter) and ensures `docs/plans/healthcheck.md` exists.

---

## Step 5 — Compute the Next Ready Wave (`next`)

Ask the orchestrator which tasks are ready to run in parallel without ownership or exclusive-resource conflicts:

```bash
agent-harness next --runtime claude_code --json
```

`next` checks dependency status (`merged`/`done`), evaluates capability requirements (`L1`–`L5`), and outputs conflict-free task candidates.

---

## Step 6 — Claim & Isolate (`claim`)

A worker claims the task inside an isolated Git worktree (`.worktrees/T01` on branch `task/T01`):

```bash
agent-harness claim T01 --agent worker-t01-att1 --runtime claude_code
```

Inside `.worktrees/T01`, implement the changes strictly within `owned_paths`, then commit your work on `task/T01`:

```bash
cd .worktrees/T01
# edit files in src/health/...
git add src/health/
git commit -m "feat(health): add /health endpoint"
```

> During longer edits or test runs, send periodic heartbeats (`agent-harness heartbeat T01 --agent worker-t01-att1 --note "implementing"`) so the lease TTL does not expire.

---

## Step 7 — Objective Verification (`verify`)

Run the task's `verify_commands` inside the locked worktree and mint a tree-bound HMAC-SHA256 receipt:

```bash
agent-harness verify T01 --agent worker-t01-att1
```

`verify` checks that:
1. Execution occurs inside the assigned worktree.
2. Both committed (`merge-base..HEAD`) and uncommitted changes stay strictly within `owned_paths`.
3. Every command in `verify_commands` exits `0`.

If all checks pass, it signs a receipt bound to the exact `head_sha` and `tree_sha` using the secret in `<git-common-dir>/harness/secret`.

---

## Step 8 — Hard-Gated Completion (`complete`)

Transition the task to `done` (requiring a valid, up-to-date passing receipt):

```bash
agent-harness complete T01 --agent worker-t01-att1 --summary "Added /health endpoint and unit tests"
```

Any subsequent commit or file modification invalidates the receipt and causes `complete` (or `merge`) to exit `3`.

---

## Step 9 — Atomic Merge & Audit (`merge` + `audit`)

Return to the orchestrator checkout on the protected branch and perform a single-commit `--no-ff` merge with cryptographic trailers, then verify branch integrity:

```bash
cd /path/to/your-project
agent-harness merge T01
agent-harness audit
```

`merge` folds `docs/tasks/T01.md` (`status: merged`, `merge_commit: <sha>`) into the merge commit and attaches `Harness-Task`, `Harness-Capability`, `Harness-Verified-Tree`, and `Harness-Receipt-HMAC` (or records them to `refs/notes/agent-harness` / `ledger.jsonl` in non-commit trailer modes).

`audit` inspects the protected branch history since `audit_since` in a single Git pass and exits `0` when every guarded commit maps cleanly to a verified task or explicit exemption.

---

## Next Steps

- Understand the architecture and diagrams in [How It Works](./how-it-works.md).
- Dive into ownership, capability gates, and enforcement modes in [Core Concepts](./concepts.md).
- Learn zero-footprint adoption in [Storage Profiles & Stealth Mode](../guides/storage-and-stealth-mode.md).
