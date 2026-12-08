# Configuration & Artifact Schemas

Canonical schemas for all `agent-harness` v2 configuration files, registries, and Markdown task definitions.

> Every JSON example on this page is strictly valid JSON (validated automatically by `tests/test_docs_sync.py`).

---

## 1. `config.json` (Schema v2)

Stored at `<harness_home>/config.json` (`.harness/config.json` for in-repo and `external-docs` profiles, or `$XDG_DATA_HOME/agent-harness/projects/<slug>/config.json` for `external-home`).

```json
{
  "schema_version": 2,
  "project_name": "my-app",
  "storage": {
    "profile": "in-repo-untracked",
    "harness_home": ".harness",
    "docs_dir": ".harness/docs",
    "tasks_dir": ".harness/tasks",
    "worktrees_dir": ".worktrees",
    "trailers": "external-ledger",
    "lease_sync": "local-only"
  },
  "governance": {
    "protected_branch": "main",
    "enforcement": "scoped",
    "audit_since": "harness-baseline",
    "guarded_paths": [
      "src/**",
      "tests/**"
    ],
    "respect_existing_hooks": true
  },
  "budget_profile": "balanced",
  "human_approval": {
    "mode": "chat_or_cli"
  },
  "default_workflow": "feature"
}
```

### Key Fields

- `schema_version`: Integer (`2`).
- `storage.profile`: `"in-repo-tracked"` | `"in-repo-hidden"` | `"in-repo-untracked"` | `"external-docs"` | `"external-home"`.
- `storage.trailers`: `"commit"` | `"git-notes"` | `"external-ledger"`.
- `storage.lease_sync`: `"remote"` | `"local-only"`.
- `governance.enforcement`: `"advisory"` | `"scoped"` | `"strict"`.
- `governance.respect_existing_hooks`: Boolean; when `true`, pre-existing Git hooks are chained (`pre-commit.pre-harness`) rather than overwritten.
- `delivery` / `verification` _(optional)_: Explicit project-level delivery and verification defaults (see [Section 10](#10-delivery--verification-configuration)).

---

## 2. `governance.json`

Stored at `<harness_home>/governance.json`. Controls branch protection, guarded path patterns, enforcement mode, `audit_since`, and retroactive exemptions.

```json
{
  "protected_branch": "main",
  "enforcement": "strict",
  "audit_since": "harness-baseline",
  "guarded_paths": [
    "src/**",
    "tests/**",
    "scripts/**",
    "pyproject.toml",
    ".harness/governance.json",
    ".harness/capabilities.json",
    ".githooks/**",
    "AGENTS.md",
    "CLAUDE.md",
    ".agents/**",
    ".claude/**",
    ".github/**",
    ".gitignore"
  ],
  "orchestrator_paths": [
    "docs/plans/**",
    "docs/tasks/**",
    ".harness/local.json"
  ],
  "exemptions": [
    {
      "commit": "abc1234",
      "task": "T01",
      "reason": "Retroactively registered emergency hotfix"
    }
  ],
  "require_trailers": true
}
```

### Key Fields

- `protected_branch`: Branch audited by `audit` and guarded by `guard-commit` (e.g., `"main"`).
- `enforcement`: `"advisory"` | `"scoped"` | `"strict"` (defaults to `"strict"` if omitted).
- `audit_since`: Git ref, tag, or commit SHA marking the governance baseline (`null` audits from repository root).
- `guarded_paths`: Glob patterns requiring a task flow.
- `orchestrator_paths`: Paths writable by the orchestrator outside worker tasks.
- `exemptions[]`: Objects with `commit` (minimum 7 hex characters), `task`, and `reason`.
- `require_trailers`: Boolean requiring `Harness-Task` / ledger / notes mapping on merged commits.

---

## 3. `local.json` (Machine-Local Overrides)

Optional, gitignored file at `<harness_home>/local.json` (or `.harness/local.json`, or overridden via `HARNESS_LOCAL_CONFIG`). Used for personal provider URIs, capability overrides, and headless runner profiles.

```json
{
  "providers": {
    "board": "markdown://docs/tasks",
    "coordinator": "git://origin"
  },
  "capability": {
    "top_tier_class": "frontier",
    "model_overrides": {
      "my-local-model*": "standard"
    },
    "selector_overrides": {
      "claude_code": {
        "custom_fast": {
          "model_class": "economy",
          "fixed_effort": "low",
          "can_override_effort": false
        }
      }
    },
    "cost_ceilings": {
      "L1": 3.0,
      "L2": 5.0
    },
    "grant_ttl_sec": 120
  },
  "runtime_adapters": {
    "claude_code": {
      "low": "haiku",
      "medium": "sonnet",
      "high": "opus"
    }
  },
  "runner": {
    "default_profile": "codex",
    "profiles": {
      "codex": {
        "cmd": ["codex", "exec"],
        "runtime": "codex"
      }
    }
  }
}
```

---

## 4. `capabilities.json` (2D Capability Matrix & Escalation)

Bundled in `src/agent_harness/data/capabilities.json` (or overridden at `.harness/capabilities.json`). Maps vendor-neutral semantic levels (`L1`–`L5`) to `(model_class, reasoning_effort)` pairs and defines the 3-stage escalation ladder.

```json
{
  "schema_version": 2,
  "classes": [
    "economy",
    "standard",
    "frontier"
  ],
  "efforts": [
    "low",
    "medium",
    "high"
  ],
  "legacy_aliases": {
    "trivial": "L1",
    "low": "L2",
    "medium": "L3",
    "high": "L4",
    "critical": "L5"
  },
  "levels": {
    "L1": {
      "rank": 1,
      "profile": "Trivial / Mechanical",
      "preferred_pairs": ["economy:low", "standard:low"],
      "cost_ceiling": 3.0,
      "allow_top_tier_standard": false
    },
    "L3": {
      "rank": 3,
      "profile": "Standard Engineering",
      "preferred_pairs": ["standard:medium"],
      "cost_ceiling": 8.0,
      "allow_top_tier_standard": false
    },
    "L5": {
      "rank": 5,
      "profile": "Critical / Final Retry",
      "preferred_pairs": ["frontier:high", "standard:high"],
      "cost_ceiling": 25.0,
      "allow_top_tier_standard": true
    }
  },
  "matrix": {
    "economy:low": { "max_level": "L1", "cost_weight": 1.0 },
    "economy:high": { "max_level": "L2", "cost_weight": 2.0 },
    "standard:medium": { "max_level": "L3", "cost_weight": 5.0 },
    "standard:high": { "max_level": "L4", "cost_weight": 8.0 },
    "frontier:medium": { "max_level": "L4", "cost_weight": 15.0 },
    "frontier:high": { "max_level": "L5", "cost_weight": 25.0 }
  },
  "grant": {
    "default_ttl_sec": 120,
    "max_ttl_sec": 600
  }
}
```

---

## 5. XDG `projects.json` (Project Registry)

Stored at `$XDG_CONFIG_HOME/agent-harness/projects.json` (default: `~/.config/agent-harness/projects.json`). Enables `ProjectResolver` and global `SessionStart` hooks to locate stealth and external-home workspaces without in-repo config files.

```json
{
  "schema_version": 1,
  "projects": [
    {
      "project_name": "company-app",
      "repo_root": "/home/engineer/projects/company-app",
      "remote_fingerprint": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
      "profile": "external-home",
      "harness_home": "/home/engineer/.local/share/agent-harness/projects/company-app",
      "config_path": "/home/engineer/.local/share/agent-harness/projects/company-app/config.json",
      "registered_at": "2026-12-04T18:00:00Z",
      "updated_at": "2026-12-04T18:05:00Z"
    }
  ]
}
```

---

## 6. Markdown Task Frontmatter (`<tasks_dir>/<ID>.md`)

Managed by `MarkdownBoardProvider` (`src/agent_harness/providers/markdown_board.py`). Each task file combines deterministic YAML frontmatter with a Markdown plan body.

```markdown
---
id: T01
title: "Add healthcheck endpoint"
phase: phase-1
kind: feature
capability: L2
status: pending
depends_on: []
owned_paths:
  - "src/health/**"
  - "tests/test_health.py"
readonly_paths:
  - src/app.py
exclusive_resources: []
verify_commands:
  - "python3 -m unittest tests/test_health.py -v"
dod:
  - "GET /health returns 200 JSON"
request: "Add a /health endpoint returning service readiness"
plan_doc: docs/plans/healthcheck.md
merge_commit: null
max_iterations: 10
timeout_sec: 900
heartbeat_ttl_sec: 240
metadata:
  isolation: auto
---

# T01 — Add healthcheck endpoint

## Plan Reference

- `docs/plans/healthcheck.md`

## Definition of Done

- [ ] GET /health returns 200 JSON
```

### Task Frontmatter Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `id` | string | Unique task identifier (matches `^[A-Za-z0-9][A-Za-z0-9._-]*$`). |
| `title` | string | Short imperative summary. |
| `phase` | string | Logical phase or milestone grouping. |
| `kind` | string | `"feature"` \| `"fix"` \| `"hotfix"` \| `"ops"` \| `"chore"`. |
| `capability` | string | `"L1"` \| `"L2"` \| `"L3"` \| `"L4"` \| `"L5"`. |
| `status` | string | `"pending"` \| `"reserved"` \| `"in_progress"` \| `"verified"` \| `"awaiting_review"` \| `"pr_open"` \| `"merged"` \| `"delivered"` \| `"done"` \| `"failed"` \| `"blocked"`. |
| `depends_on` | list[str] | Upstream task IDs that must reach `merged` or `done` (or `awaiting_review`/`pr_open`/`verified` under `stacked_pr`) first. |
| `owned_paths` | list[str] | Glob patterns writable by the worker. |
| `readonly_paths` | list[str] | Context files readable but never writable by the worker. |
| `exclusive_resources` | list[str] | Serialization tags (e.g., `"db-local"`). |
| `verify_commands` | list[str] | Objective shell commands executed inside the locked worktree by `verify`. |
| `dod` | list[str] | Objective Definition-of-Done checklist items. |
| `request` | string | Verbatim user request for traceability. |
| `plan_doc` | string | Path to the associated design/plan Markdown file. |
| `merge_commit` | string \| null | Commit SHA written by `merge` or `sync` when transitioning to `merged`. |
| `max_iterations` | integer | Maximum worker iterations before anti-stall stop (exit `4`). |
| `timeout_sec` | integer | Hard lease deadline in seconds. |
| `heartbeat_ttl_sec` | integer | Lease renewal TTL window in seconds. |
| `metadata` | mapping | Optional extension metadata (e.g., `isolation`, `max_attempts`, `dependent_policy`). |
| `workflow_id` | string | Optional bound workflow ID (emitted in v2 frontmatter only when non-empty). |
| `pr_url` | string | Optional Pull Request URL recorded by `deliver` / `sync` (emitted only when non-empty). |
| `pr_number` | integer \| null | Optional Pull Request number recorded by `deliver` / `sync` (emitted only when set). |
| `delivery_status` | string | Optional delivery lifecycle status (`pr_open`, `awaiting_review`, `merged`, `delivered`, `closed`). |
| `repo` | string | Optional workspace repo alias for multi-repo tasks (emitted only when non-empty). |
| `cross_repo_refs` | list[str] | Optional `<repo>@<ref>:<path>` references (emitted only when non-empty). |

---

## 7. `workflow.json` (Schema v2)

Stored at `<harness_home>/workflows/<workflow_id>.json`, with immutable historical snapshots at `<harness_home>/workflows/history/<workflow_id>.v<N>.json`. Validated by `WorkflowDefinition.from_dict()` and `validate_workflow()` (`src/agent_harness/core/workflows.py`).

```json
{
  "schema_version": 2,
  "workflow_id": "product-feature",
  "version": 2,
  "description": "Gated feature lifecycle combining local docs, MCP design specs, isolated task execution, and PR delivery.",
  "applies_to": [
    "feature",
    "product",
    "redesign"
  ],
  "scope_guard": {
    "description": "Warn when touching public API or billing boundaries.",
    "forbid_categories": [
      "breaking_api_change",
      "new_schema_entity"
    ],
    "watched_paths": [
      "openapi.yaml",
      "migrations/**"
    ],
    "promote_to": "architecture-review",
    "policy": "recommend_or_announce"
  },
  "stages": [
    {
      "id": "requirements",
      "name": "Requirements & Design",
      "actor": "orchestrator",
      "mode": "interactive",
      "capability": "L3",
      "description": "Capture acceptance criteria in local docs and attest external design doc.",
      "required_artifacts": [
        "file://{{docs_dir}}/requirements/{{id}}.md",
        "mcp://notion/specs/{{id}}"
      ],
      "gates": [
        {
          "type": "artifact_modified",
          "uri": "file://{{docs_dir}}/requirements/{{id}}.md"
        },
        {
          "type": "artifact_attested",
          "uri": "mcp://notion/specs/{{id}}"
        }
      ],
      "next": "prototype"
    },
    {
      "id": "prototype",
      "name": "Interactive Prototype",
      "actor": "worker",
      "mode": "isolated_worktree",
      "capability": "L3",
      "required_artifacts": [
        "url://https://www.figma.com/file/{{id}}"
      ],
      "gates": [
        {
          "type": "artifact_exists",
          "uri": "url://https://www.figma.com/file/{{id}}",
          "require_human_approval": true
        }
      ],
      "optional": true,
      "skippable": true,
      "on_reject": "requirements",
      "next": "human_approval"
    },
    {
      "id": "human_approval",
      "name": "Human Sign-Off",
      "actor": "human",
      "gates": [
        {
          "type": "human_approval",
          "mode": "cli_only",
          "prompt": "Approve requirements and prototype before task decomposition?"
        }
      ],
      "on_reject": "requirements",
      "next": "plan_tasks"
    },
    {
      "id": "plan_tasks",
      "name": "Plan Parallel Tasks",
      "actor": "orchestrator",
      "capability": "L3",
      "gates": [
        {
          "type": "tasks_registered_and_valid"
        }
      ],
      "next": "verify"
    },
    {
      "id": "verify",
      "name": "Hybrid Verification",
      "actor": "ci",
      "mode": "automated",
      "gates": [
        {
          "type": "receipt_valid"
        },
        {
          "type": "ci_passed"
        }
      ],
      "verification": {
        "mode": "hybrid",
        "local_commands": [
          "python3 -m unittest discover -s tests"
        ],
        "ci_workflows": [
          "ci.yml"
        ]
      },
      "on_reject": "plan_tasks",
      "next": "deliver"
    },
    {
      "id": "deliver",
      "name": "Pull-Request Delivery",
      "actor": "orchestrator",
      "mode": "automated",
      "gates": [
        {
          "type": "all_tasks_delivered"
        },
        {
          "type": "pr_merged"
        }
      ],
      "delivery": {
        "strategy": "pull-request",
        "merge_owner": "human",
        "dependent_policy": "wait_for_merge"
      },
      "next": "done"
    }
  ]
}
```

### `workflow.json` Key Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | integer | Workflow schema version (`2`). |
| `workflow_id` | string | Unique workflow identifier (`^[a-zA-Z0-9][a-zA-Z0-9._-]*$`). |
| `version` | integer | Monotonically incremented workflow version (`>= 1`). Auto-bumped by `workflow edit`. |
| `description` | string | Human- and classifier-readable summary of the workflow. |
| `applies_to` | list[str] | Intent keywords used by `classify_request()` (`item start --auto`). |
| `scope_guard` | object \| null | Optional boundary policy (`description`, `forbid_categories`, `watched_paths`, `promote_to`, `policy`). |
| `stages[]` | list[object] | Ordered DAG stages (`id`, `name`, `actor`, `mode`, `capability`, `required_artifacts`, `gates`, `verification`, `delivery`, `optional`, `skippable`, `next`, `on_reject`). |

- **Valid `actor` values:** `"orchestrator"` \| `"worker"` \| `"human"` \| `"ci"`.
- **Valid `mode` values:** `"interactive"` \| `"isolated_worktree"` \| `"readonly"` \| `"automated"`.
- **Valid `gates[].type` values:** `"plan_exists"`, `"artifact_exists"`, `"artifact_modified"`, `"artifact_attested"`, `"human_approval"`, `"command"`, `"tasks_registered_and_valid"`, `"all_tasks_delivered"`, `"receipt_valid"`, `"ci_passed"`, `"pr_merged"`.

---

## 8. `WorkItem` (`<state_dir>/items/<ITEM_ID>.json`)

Optional Level 1 state record managed by `WorkItemStore` (`src/agent_harness/core/workflows.py`).

```json
{
  "schema_version": 1,
  "item_id": "I01",
  "title": "Add OAuth2 device login flow",
  "workflow_id": "product-feature",
  "workflow_version": 2,
  "current_stage": "human_approval",
  "status": "active",
  "request": "Support OAuth2 device login flow with CLI approval",
  "created_at": "2026-12-06T10:00:00Z",
  "updated_at": "2026-12-06T10:25:00Z",
  "stage_statuses": {
    "requirements": "done",
    "prototype": "skipped",
    "human_approval": "active",
    "plan_tasks": "pending",
    "verify": "pending",
    "deliver": "pending"
  },
  "completed_stages": [
    "requirements"
  ],
  "skipped_stages": {
    "prototype": "Backend-only flow; no UI mockup needed"
  },
  "attestations": [
    {
      "uri": "mcp://notion/specs/I01",
      "attested_at": "2026-12-06T10:12:00Z",
      "actor": "orchestrator",
      "summary": "Reviewed OAuth2 device spec v2",
      "version": "2"
    }
  ],
  "approvals": {
    "human_approval": {
      "actor": "human",
      "via": "cli",
      "mode": "cli_only",
      "approved_at": "2026-12-06T10:25:00Z",
      "note": "Approved scope and API contract"
    }
  },
  "baseline_hashes": {
    "/repo/docs/requirements/I01.md": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  },
  "history": [
    {
      "event": "started",
      "at": "2026-12-06T10:00:00Z",
      "actor": "orchestrator",
      "workflow_id": "product-feature",
      "workflow_version": 2,
      "stage": "requirements"
    },
    {
      "event": "advanced",
      "at": "2026-12-06T10:15:00Z",
      "actor": "orchestrator",
      "from_stage": "requirements",
      "to_stage": "prototype"
    },
    {
      "event": "skipped",
      "at": "2026-12-06T10:18:00Z",
      "actor": "orchestrator",
      "from_stage": "prototype",
      "to_stage": "human_approval",
      "reason": "Backend-only flow; no UI mockup needed"
    }
  ],
  "task_ids": [
    "T01",
    "T02"
  ],
  "metadata": {
    "classification": {
      "workflow_id": "product-feature",
      "confidence": "high",
      "score": 8.4,
      "matched_signals": [
        "applies_to:feature"
      ]
    }
  }
}
```

### `WorkItem` Key Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | integer | Work-item schema version (`1`). |
| `item_id` | string | Unique work-item ID (default `I01`, `I02`, ... or custom `--id`). |
| `workflow_id` / `workflow_version` | string / int | Bound workflow ID and exact immutable snapshot version (`history/<id>.v<N>.json`). |
| `current_stage` | string | Active stage ID, or `"done"` upon completion. |
| `status` | string | `"active"` \| `"blocked"` \| `"completed"`. |
| `stage_statuses` | mapping | Per-stage status (`"pending"`, `"active"`, `"done"`, `"blocked"`, `"skipped"`, `"grandfathered_skipped"`). |
| `completed_stages` | list[str] | Ordered list of completed stage IDs (preserved across `reclassify` and `migrate`). |
| `skipped_stages` | mapping | `{stage_id: reason}` for skipped optional stages and `grandfathered_skipped` migrations. |
| `attestations[]` | list[object] | Recorded `ArtifactAttestation` entries (`uri`, `attested_at`, `actor`, `summary`, `version`, optional `metadata`). |
| `approvals` | mapping | `{stage_id: {actor, via, mode, approved_at, note}}` human approval records. |
| `baseline_hashes` | mapping | `{resolved_path: sha256_hex}` snapshots captured at stage entry for `artifact_modified` checks. |
| `history[]` | list[object] | Append-only audit log (`started`, `attested`, `approved`, `rejected`, `skipped`, `advanced`, `reclassified`, `migrated`). |
| `task_ids` | list[str] | Linked Level 2 task IDs (`docs/tasks/<ID>.md`). |

---

## 9. `VerificationReceipt` (with `ci_evidence`)

Stored at `<state_dir>/receipts/<TASK_ID>-attempt-<N>.json` by `agent-harness verify`, and modeled in `src/agent_harness/core/ports.py` (`VerificationReceipt`) and `src/agent_harness/core/security.py` (`build_receipt()`, `validate_receipt()`). When verification runs in `local` mode, `ci_evidence` is omitted from serialized receipts so legacy local-only receipt digests and HMACs remain byte-identical. In `ci` or `hybrid` mode, `ci_evidence` is embedded inside the receipt and covered by the HMAC-SHA256 signature.

```json
{
  "task_id": "T01",
  "agent_id": "worker-1",
  "attempt": 1,
  "verified_at": "2026-12-07T18:30:00Z",
  "head_sha": "7f3c9a12b4e50192837465abcdef1234567890ab",
  "tree_sha": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
  "verification_mode": "hybrid",
  "commands": [
    "python3 -m unittest tests/test_health.py -v"
  ],
  "results": [
    {
      "command": "python3 -m unittest tests/test_health.py -v",
      "exit_code": 0,
      "duration_ms": 245,
      "stdout_tail": "OK\n",
      "stderr_tail": ""
    }
  ],
  "exit_codes": [
    0
  ],
  "passed": true,
  "worktree_path": "/repo/.worktrees/T01",
  "summary": "Hybrid verification passed (1 local, 1 CI run(s)) for 7f3c9a12b4e5.",
  "ci_evidence": {
    "mode": "hybrid",
    "provider": "github_actions",
    "branch": "task/t01",
    "head_sha": "7f3c9a12b4e50192837465abcdef1234567890ab",
    "sha_verified": true,
    "passed": true,
    "workflows": [
      "ci.yml"
    ],
    "runs": [
      {
        "provider": "github_actions",
        "run_id": "123456789",
        "workflow_name": "ci.yml",
        "conclusion": "success",
        "head_sha": "7f3c9a12b4e50192837465abcdef1234567890ab",
        "run_url": "https://github.com/my-org/my-app/actions/runs/123456789",
        "passed": true
      }
    ],
    "errors": []
  },
  "digest": "9d8e7f6a5b4c3d2e1f0a9b8c7d6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c9d8e",
  "hmac_sha256": "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f809"
}
```

### `VerificationReceipt` & `ci_evidence` Key Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `task_id` / `agent_id` / `attempt` | string / string / int | Task, worker agent, and attempt number bound to the receipt. |
| `head_sha` / `tree_sha` | string | Exact Git commit and tree SHAs verified in the task worktree (checked by `complete` and `deliver`). |
| `verification_mode` | string | `"local"` \| `"ci"` \| `"hybrid"` (written by CLI `verify` in `ci`/`hybrid` modes). |
| `commands` / `exit_codes` / `results` | list | Local `verify_commands` executed and their exit codes / structured output tails. |
| `passed` | boolean | `true` only when local commands (if required), `owned_paths` boundary checks, and `ci_evidence` (if present) all pass. |
| `ci_evidence` | object | Optional CI proof block (`mode`, `provider`, `branch`, `head_sha`, `sha_verified`, `passed`, `workflows[]`, `runs[]`, `errors[]`; may include `skipped: true, reason: "local_verification_failed"` in `hybrid` mode if local checks fail). Omitted when empty. |
| `ci_evidence.runs[]` | list[object] | Individual `CiCheckResult` entries (`provider`, `run_id`, `workflow_name`, `conclusion`, `head_sha`, `run_url`, `passed`). Every `head_sha` must match `receipt.head_sha`. |
| `digest` / `hmac` / `hmac_sha256` | string | Canonical SHA-256 digest and HMAC-SHA256 signature computed with `<git-common-dir>/harness/secret`. (`VerificationReceipt.to_dict()` uses `hmac_sha256`; CLI receipts write `hmac`.) |

---

## 10. Delivery & Verification Configuration

Used inside `<harness_home>/config.json` (project defaults) and individual stages of `<harness_home>/workflows/<id>.json` (per-stage overrides). Resolved by `resolve_delivery_policy()` (`src/agent_harness/core/delivery.py`) and `resolve_verification_config()` (`src/agent_harness/core/ci_verify.py`). See [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md).

```json
{
  "verification": {
    "mode": "hybrid",
    "local_commands": [
      "python3 -m unittest discover -s tests"
    ],
    "ci_workflows": [
      "ci.yml",
      "harness-governance.yml"
    ],
    "push": true
  },
  "delivery": {
    "strategy": "pull-request",
    "merge_owner": "human",
    "dependent_policy": "stacked_pr",
    "base_branch": "main",
    "remote": "origin",
    "stealth": false,
    "draft": false,
    "push": true
  }
}
```

### Delivery & Verification Config Key Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `verification.mode` | string | `"local"` (default) \| `"ci"` \| `"hybrid"`. |
| `verification.local_commands` | list[str] | Optional local verification commands overriding `task.verify_commands` (alias: `commands`). |
| `verification.ci_workflows` | list[str] | Required CI workflow names or filenames in `ci`/`hybrid` mode (alias: `workflows`). |
| `verification.push` | boolean | Whether `verify --mode ci|hybrid` pushes the task branch before checking CI (default: `false`). |
| `delivery.strategy` | string | Required explicit strategy: `"local-merge"` \| `"pull-request"` \| `"branch-only"`. Never silently inferred if omitted everywhere. |
| `delivery.merge_owner` | string | `"human"` (default for PRs) \| `"harness"` \| `"auto"`. |
| `delivery.dependent_policy` | string | `"wait_for_merge"` (default) \| `"stacked_pr"`. |
| `delivery.base_branch` | string | Target branch for merges or root PRs (default: `"main"` or `governance.protected_branch`). |
| `delivery.remote` | string | Git remote name for pushes (default: `"origin"`). |
| `delivery.stealth` | boolean | Omit `Harness-*` trailers and branding from PRs and merge commits (auto-enabled in stealth profiles). |
| `delivery.draft` | boolean | Open PRs in draft state (`pr_open`) when `strategy == "pull-request"`. |
| `delivery.push` | boolean | Push task branch before `pull-request` or `branch-only` delivery (default: `true`, or `false` under `local-only` lease sync). |

---

## 11. `runtime-menu.json` (Runtime Capability Handshake)

Ephemeral session capability menu persisted by `agent-harness session register-menu` at `<state_dir>/runtime-menu-<runtime>.json` (or `<state_dir>/runtime-menu.json`) and modeled by `RuntimeMenu` / `RuntimeMenuSelector` (`src/agent_harness/core/ports.py`, `src/agent_harness/core/capability.py`). Never tracked in Git.

```json
{
  "schema_version": 1,
  "runtime": "claude_code",
  "registered_at": "2026-12-08T01:00:00Z",
  "session_model": "balanced-coder-v2",
  "session_class": "standard",
  "session_effort": "medium",
  "can_override_effort": true,
  "selectors": [
    {
      "name": "fast",
      "model_class": "economy",
      "fixed_effort": "low"
    },
    {
      "name": "balanced",
      "model_class": "standard",
      "can_override_effort": true
    },
    {
      "name": "deep",
      "model_class": "frontier",
      "fixed_effort": "high"
    },
    {
      "name": "inherit",
      "can_override_effort": true,
      "is_inherit": true
    }
  ]
}
```

### `runtime-menu.json` Key Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | integer | Runtime menu schema version (`1`). |
| `runtime` | string | Normalized runtime identifier (e.g., `"claude_code"`, `"antigravity"`, `"codex"`, `"generic"`). |
| `registered_at` | string | UTC ISO-8601 timestamp when the handshake menu was registered. |
| `session_model` | string | Active parent session model identifier (optional; free-form, zero hardcoded vendor names). |
| `session_class` | string | Active parent session model class (`"economy"` \| `"standard"` \| `"frontier"` \| `""`). |
| `session_effort` | string | Active parent session reasoning effort (`"low"` \| `"medium"` \| `"high"` \| `""`). |
| `can_override_effort` | boolean | Whether the host runtime supports overriding reasoning effort per subagent dispatch. |
| `selectors[]` | list[object] | Available subagent selectors (`name`, optional `model_class`, optional `fixed_effort`, optional `can_override_effort`, optional `is_inherit`). |

---

## 12. `workspace.json` (Multi-Repo Workspace Configuration)

Persisted by `agent-harness workspace create` / `workspace attach` either at `<parent_dir>/.harness/workspace.json` (`mode: "parent-folder"`, where `<parent_dir>` MUST NOT be a Git repository) or at `$XDG_DATA_HOME/agent-harness/workspaces/<name>/workspace.json` (`mode: "virtual"`, indexed in `$XDG_CONFIG_HOME/agent-harness/workspaces.json`). Modeled by `WorkspaceConfig` / `WorkspaceRepo` (`src/agent_harness/core/workspace.py`).

```json
{
  "schema_version": 1,
  "name": "commerce-platform",
  "mode": "parent-folder",
  "workspace_root": "/home/engineer/workspaces/commerce-platform",
  "config_path": "/home/engineer/workspaces/commerce-platform/.harness/workspace.json",
  "docs_dir": "/home/engineer/workspaces/commerce-platform/docs",
  "repos": {
    "api-repo": {
      "alias": "api-repo",
      "path": "/home/engineer/workspaces/commerce-platform/api-repo",
      "default_branch": "main",
      "storage_profile": "in-repo-tracked",
      "remote_url": "git@github.com:acme/api-repo.git"
    },
    "front-repo": {
      "alias": "front-repo",
      "path": "/home/engineer/workspaces/commerce-platform/front-repo",
      "default_branch": "main",
      "storage_profile": "in-repo-untracked",
      "remote_url": "git@github.com:acme/front-repo.git"
    }
  },
  "created_at": "2026-12-08T01:00:00Z",
  "updated_at": "2026-12-08T01:05:00Z"
}
```

### `workspace.json` Key Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | integer | Workspace schema version (`1`). |
| `name` | string | Workspace display name. |
| `mode` | string | `"parent-folder"` (sibling repos under a non-Git parent directory) or `"virtual"` (scattered repos under XDG data/config dirs). |
| `workspace_root` | string | Absolute path to the parent directory (or virtual workspace directory). Must NEVER contain a `.git` repo. |
| `config_path` | string | Absolute path to this `workspace.json` file. |
| `docs_dir` | string | Shared documentation directory for cross-repo plans and architecture specs. |
| `repos` | mapping | Map of repository alias (`^[A-Za-z0-9][A-Za-z0-9._-]*$`) to `{alias, path, default_branch, storage_profile, remote_url?, metadata?}`. |
| `created_at` / `updated_at` | string | UTC ISO-8601 timestamps for workspace creation and last modification. |
