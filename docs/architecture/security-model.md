# Security Model & Threat Analysis

`agent-harness` assumes that AI coding agents are **helpful but fallible and untrusted with respect to self-attestation**: an agent may hallucinate test output, edit files outside its assignment, switch models mid-session, forget to commit changes, or accidentally push harness metadata into a client repository.

Every critical guarantee is therefore enforced **deterministically outside the LLM** using Git primitives, filesystem isolation, and HMAC-SHA256 cryptography.

---

## Threat Model & Mitigations

| Threat | Attack / Failure Vector | Deterministic Control |
| :--- | :--- | :--- |
| **1. "Trust me, tests pass" fabrication** | Agent claims verification succeeded in prose without executing tests, or edits code after tests pass. | `verify` runs `verify_commands` itself and emits an HMAC-SHA256 `VerificationReceipt` bound to both `head_sha` and `tree_sha`. `complete` and `deliver` reject missing, forged, or stale receipts (exit `3`). |
| **2. Wrong-directory verification** | Agent runs `verify` from the main checkout (where tests pass) instead of its dirty task worktree. | **Strict CWD Lock:** `verify` refuses to execute unless the effective working directory resolves inside the task's assigned `.worktrees/<ID>` (`CWD_LOCKED`). |
| **3. Ownership boundary escape** | Parallel worker edits files owned by another worker or protected orchestrator files. | Exact AST glob overlap checking (`core/glob_match.py`) at `claim` (exit `2`), plus committed (`merge-base..HEAD`) and uncommitted path validation at `verify`, `complete`, `deliver`, and `audit`. |
| **4. Direct commits bypassing governance** | Agent or developer commits directly to `main` touching `guarded_paths`. | `.githooks/pre-commit` (`guard-commit`) blocks guarded commits locally; `audit` detects any unmapped commit on the protected branch locally and in CI. |
| **5. Stale or mismatched CI proof** | Agent attaches a green CI run from an older commit SHA to a newer unverified commit. | In `ci` / `hybrid` mode, every `CiCheckResult.head_sha` MUST exactly equal the worktree's `head_sha` (`sha_verified: true`), and the entire `ci_evidence` payload is included inside the HMAC-SHA256 receipt signature. |
| **6. Mid-session model downgrade / drift** | Orchestrator dispatches an `L4` task to a `standard:high` session, but the session silently drops to `economy:low`. | Short-lived signed `DispatchGrant` binds `(task_id, required_level, resolved_class, resolved_effort, session_fingerprint, expires_at)`. `claim --grant` recomputes the live session fingerprint and rejects drift (`SESSION_DRIFT_DETECTED`, exit `2`). |
| **7. Secret leakage into commits** | Receipt signing key accidentally staged into a task commit or visible inside a worktree. | `<git-common-dir>/harness/secret` is generated with POSIX mode `0600` inside `.git/`, completely outside any working tree. |
| **8. Stealth footprint leakage** | Personal adoption leaks `.harness/`, `.worktrees/`, modified `AGENTS.md`, or `Harness-*` trailers into a shared repository. | Stealth profiles (`in-repo-untracked`, `external-home`) write exclusions to `.git/info/exclude`, store merge proofs in `external-ledger` or `git-notes`, scrub PR bodies/trailers, and verify zero leaks via `doctor` and conformance `C4`. |
| **9. Cross-repo dirty-branch reads** | Worker reads an uncommitted or wrong-branch contract file from a sibling repository. | `<repo>@<ref>:<path>` always resolves to an exact commit SHA and reads immutable blob contents via `git show <sha>:<path>`, flagging `CROSS_REPO_REF_DRIFT` if the ref advances. |
| **10. Pre-existing hook destruction** | Installing harness pre-commit guards breaks a team's Husky, Lefthook, or pre-commit setup. | `respect_existing_hooks: true` (default) chains existing hooks (`pre-commit.pre-harness` or `.husky/pre-commit`) instead of overwriting `core.hooksPath`. |

---

## Cryptographic Verification Flow

```mermaid
sequenceDiagram
    participant W as Worker (.worktrees/T01)
    participant V as agent-harness verify
    participant CI as CiProvider (Optional)
    participant K as <git-common-dir>/harness/secret (0600)
    participant C as complete / deliver / audit

    W->>V: agent-harness verify T01 --agent worker-1 [--mode hybrid]
    V->>V: 1. Assert CWD is inside .worktrees/T01 (CWD_LOCKED)
    V->>V: 2. Check clean worktree & owned_paths (committed + uncommitted)
    V->>V: 3. Capture exact head_sha & tree_sha
    V->>V: 4. Execute verify_commands locally
    opt mode in (ci, hybrid)
        V->>CI: trigger_or_watch(branch, head_sha, workflows)
        CI-->>V: CiCheckResult[] (verify every run.head_sha == head_sha)
    end
    V->>K: Read 256-bit local HMAC secret
    V->>V: Compute canonical SHA-256 digest + HMAC-SHA256 over payload + ci_evidence
    V-->>W: Write receipts/T01-attempt-1.json (exit 0)

    W->>C: agent-harness complete T01 --agent worker-1
    C->>C: Recompute HMAC + assert current head_sha & tree_sha unchanged
    alt Valid & Unchanged
        C-->>W: Mark task done/verified (exit 0)
    else Tampered, Missing, or Post-Verify Commit
        C-->>W: Reject hard gate (exit 3)
    end
```

---

## Receipt Integrity & Tree Binding

1. **Canonical Digest & HMAC:** `core/security.py` serializes receipt fields deterministically (`sort_keys=True`, compact separators) into a SHA-256 `digest` and computes `hmac.new(secret, canonical_bytes, hashlib.sha256).hexdigest()`.
2. **Dual SHA Binding (`head_sha` + `tree_sha`):** Binding `head_sha` prevents unverified follow-up commits; binding `tree_sha` guarantees that even a rebased or amended commit cannot alter file content without invalidating the receipt.
3. **Backwards-Compatible `ci_evidence`:** When verification runs in `local` mode, `ci_evidence` is omitted so local-only receipt digests remain byte-identical with v1. In `ci` or `hybrid` mode, `ci_evidence` (provider, workflows, per-run conclusions, and `sha_verified`) is covered by the HMAC signature.

---

## Proof Persistence Modes (`storage.trailers`)

Depending on the repository's storage profile, `deliver` / `merge` records verifiable task-to-commit mapping in one of three places:

| Mode | Storage Location | Visible in `git log`? | Typical Profiles |
| :--- | :--- | :---: | :--- |
| `commit` | Git commit trailers (`Harness-Task`, `Harness-Capability`, `Harness-Verified-Tree`, `Harness-Receipt-HMAC`) on the `--no-ff` merge commit | Yes | `in-repo-tracked`, `in-repo-hidden`, `external-docs` |
| `git-notes` | Local Git note ref `refs/notes/harness` attached to the merge commit SHA (never pushed unless explicitly requested) | No (unless `--show-notes=harness`) | `in-repo-untracked`, `external-home` |
| `external-ledger` | Append-only JSONL ledger under `<harness_home>/ledger.jsonl` mapping `commit_sha` → `{task_id, tree_sha, receipt_hmac}` | No | `in-repo-untracked`, `external-home` |

---

## Stateless Audit & Enforcement Ladder

`agent-harness audit` inspects protected branch history in a single pass from `governance.audit_since` to `HEAD`, without needing a running daemon or external database:

1. Checks every commit on `protected_branch` since `audit_since`:
   - Direct non-merge commits touching `guarded_paths` without an explicit `exemptions[]` entry (minimum 7 hex chars + task ID + reason).
   - Merges lacking a valid `Harness-Task` trailer, `git-notes` entry, or `external-ledger` proof (when `require_trailers: true`).
   - Merged task branches that modified files outside their declared `owned_paths`.
2. Checks task board consistency (`done`/`merged` tasks have receipts or merge proofs; plan docs exist).
3. Checks the orchestrator working tree for uncommitted changes to `guarded_paths`.

The **Governance Enforcement Ladder** (`governance.enforcement`) controls how findings affect exit codes:

| Mode | `guard-commit` Behavior | `audit` Exit Code | Use Case |
| :--- | :--- | :---: | :--- |
| `advisory` | Prints warning, allows commit (`0`) | Always `0` (findings reported as warnings) | Brownfield onboarding and gradual evaluation |
| `scoped` | Enforces guarded paths on harness-managed tasks; allows unrelated legacy commits | `1` only for violations on harness-managed tasks/commits | Mixed teams where only some engineers use `agent-harness` |
| `strict` | Blocks any guarded commit on protected branch (`1`) | `1` on any error finding | Full CI-enforced governance (default for new projects) |

> **Emergency Bypass:** In an active production incident, `HARNESS_ALLOW_DIRECT_COMMIT=1` allows `guard-commit` to pass once. The commit MUST be retroactively registered in the same session via `add-task` → `claim --no-worktree` → `verify` → `complete` and recorded in `governance.json` `exemptions[]`.

---

## See Also

- [Architecture Overview](./overview.md)
- [Storage Profiles & Stealth Mode](../guides/storage-and-stealth-mode.md)
- [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md)
- [Troubleshooting Security & Gate Errors](../reference/troubleshooting.md)
