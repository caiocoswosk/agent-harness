# Core Concepts

This guide explains the foundational invariants that `agent-harness` enforces across every runtime and repository.

---

## 1. Orchestrator vs. Worker Separation

`agent-harness` enforces a strict split of duties:

| Concern | Orchestrator | Worker |
| :--- | :--- | :--- |
| **Checkout** | Primary checkout (protected branch, e.g., `main`) | Isolated worktree `.worktrees/<ID>` (branch `task/<id>`) |
| **Writable Paths** | `orchestrator_paths` (`docs/plans/**`, `docs/tasks/**`, `.harness/local.json`) | Strictly the task's `owned_paths` |
| **Core Actions** | `add-task`, `validate-plan`, `next`, `dispatch-prompt`, `reap-stale`, `merge`, `audit` | `claim`, `heartbeat`, `verify`, `complete`, `fail` |
| **Merging** | Runs `agent-harness merge <ID>` (`--no-ff`) | Never merges |

Because the Orchestrator never edits guarded paths directly and Workers never touch files outside their task's `owned_paths`, concurrent agents cannot silently clobber each other's changes.

---

## 2. Conflict-Free Parallel Waves

`agent-harness next` computes a **Wave** of tasks that can run simultaneously without contention:

1. **Dependency satisfaction:** every task in `depends_on` must already be `merged` (or `done`), not merely `verified`.
2. **Disjoint `owned_paths`:** `core/glob_match.py` compares glob patterns algebraically (`owned_sets_overlap`). Two tasks whose globs could match a common file (e.g., `src/**` and `src/api/*.py`) are never placed in the same wave.
3. **Disjoint `exclusive_resources`:** tasks sharing tags such as `db-local` or `port-8080` are serialized across waves.
4. **Capability compatibility:** tasks exceeding the live session's capability ceiling or floor are withheld (`blocked_by_capability`) unless an eligible selector or `--allow-overcost` is used.

---

## 3. Exact Glob Ownership & Boundary Gates

Every task declares:
- `owned_paths`: files/globs the worker may create, edit, or delete.
- `readonly_paths`: context files the worker may inspect but must never modify.

Ownership is verified at **five checkpoints**:
1. `claim` rejects overlapping active leases.
2. `verify` inspects both committed changes (`git diff --name-only <merge-base>..HEAD`) and uncommitted working-tree changes (`git status --porcelain -uall`). Any out-of-bounds modification fails verification.
3. `complete` re-validates ownership and receipt integrity.
4. `merge` re-checks ownership on `task/<id>` before creating the `--no-ff` merge commit.
5. `audit` validates merged commits on the protected branch against task `owned_paths`.

---

## 4. Leases, Heartbeats & Loop Detection

Claims create a time-bounded lease managed by the `LeaseCoordinator` (`git://origin` by default, or `local-only` in stealth profiles):

- **`expires_at` (`heartbeat_ttl_sec`, default 240s):** Workers send keepalive heartbeats (`heartbeat <ID> --agent <AGENT>`) every 60–90 seconds.
- **`--iteration`:** Passed when completing a concrete edit/test attempt to increment the iteration counter toward `max_iterations` (default `10`).
- **Loop detection (`--error-sig`):** Repeated identical error signatures trigger exit code `4` so a stuck worker stops cleanly instead of burning tokens.
- **`reap-stale`:** Reclaims expired leases and advances tasks along the 3-stage escalation ladder (`direct` → `diagnostic` → `surgical_containment`).

---

## 5. Cryptographic HMAC Receipts

Prose claims ("all tests pass") are never accepted. `verify` runs every command in `verify_commands` inside the locked worktree CWD and mints a receipt at `<state_dir>/receipts/<ID>.json`:

- Signed with **HMAC-SHA256** using a `0600` secret stored in `<git-common-dir>/harness/secret` (outside all task worktrees).
- Bound to both **`head_sha`** and **`tree_sha`**.
- `complete` and `merge` reject any receipt if `HEAD` or the Git tree changed after `verify`, if `passed` is false, or if the HMAC signature does not verify.

---

## 6. 2D Capability Gate (`L1`–`L5`)

Tasks declare semantic complexity (`L1`–`L5`) rather than vendor model names:

- **2D Matrix:** Evaluates `(model_class, reasoning_effort)` where `model_class ∈ {economy, standard, frontier}` and `reasoning_effort ∈ {low, medium, high}`.
- **Hard Floor & Cost Ceiling:** Underpowered sessions are blocked (`exit 2`, `CAPABILITY_INSUFFICIENT`); over-ceiling sessions on `L1`–`L3` tasks require a cheaper selector or `--allow-overcost`.
- **Signed `DispatchGrant`:** `dispatch-prompt` and `next` issue short-lived grants validated at `claim` to detect model drift.

---

## 7. Storage Profiles & Enforcement Ladder

`agent-harness` decouples **where artifacts live** from **how strictly governance blocks commits**:

### Five Storage Profiles

| Profile | Tracked in Git? | Location of Harness Files | Default Trailers & Lease Sync |
| :--- | :--- | :--- | :--- |
| `in-repo-tracked` | Yes | `.harness/`, `docs/`, `docs/tasks/` | `commit` / `remote` |
| `in-repo-hidden` | Yes | `.harness/` (`.harness/docs`, `.harness/tasks`) | `commit` / `remote` |
| `in-repo-untracked` | **No** (`.git/info/exclude`) | `.harness/`, `.worktrees/` (local only) | `external-ledger` / `local-only` |
| `external-docs` | Config only | `.harness/config.json` in repo; docs/tasks external | `commit` / `remote` |
| `external-home` | **No** (zero files in repo) | `$XDG_DATA_HOME/agent-harness/projects/<slug>` | `external-ledger` / `local-only` |

See [Storage Profiles & Stealth Mode](../guides/storage-and-stealth-mode.md) for details.

### Three-Stage Enforcement Ladder

```mermaid
flowchart LR
    ADV["advisory<br/>Warn + log event<br/>exit 0"] -->|"Adopt new modules"| SCP["scoped<br/>Block only guarded_paths<br/>exit 1 on violations"]
    SCP -->|"Full team rollout"| STR["strict<br/>Full branch + trailer audit<br/>exit 1 on violations"]
```

- **`advisory`:** `guard-commit` and `audit` print clear warnings and log events (`DIRECT_COMMIT_ADVISORY`, `AUDIT_ADVISORY`) while returning exit `0`. Ideal for onboarding brownfield teams without blocking commits.
- **`scoped`:** Enforces blocking strictly on configured `guarded_paths` (e.g., newly built modules such as `src/v2/**`), leaving legacy directories untouched.
- **`strict`:** Default full governance blocking direct commits to `guarded_paths` on the protected branch and failing `audit` on unmapped work.
