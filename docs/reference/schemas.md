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
| `status` | string | `"pending"` \| `"reserved"` \| `"in_progress"` \| `"verified"` \| `"merged"` \| `"done"` \| `"failed"` \| `"blocked"`. |
| `depends_on` | list[str] | Upstream task IDs that must reach `merged` or `done` first. |
| `owned_paths` | list[str] | Glob patterns writable by the worker. |
| `readonly_paths` | list[str] | Context files readable but never writable by the worker. |
| `exclusive_resources` | list[str] | Serialization tags (e.g., `"db-local"`). |
| `verify_commands` | list[str] | Objective shell commands executed inside the locked worktree by `verify`. |
| `dod` | list[str] | Objective Definition-of-Done checklist items. |
| `request` | string | Verbatim user request for traceability. |
| `plan_doc` | string | Path to the associated design/plan Markdown file. |
| `merge_commit` | string \| null | Commit SHA written by `merge` when transitioning to `merged`. |
| `max_iterations` | integer | Maximum worker iterations before anti-stall stop (exit `4`). |
| `timeout_sec` | integer | Hard lease deadline in seconds. |
| `heartbeat_ttl_sec` | integer | Lease renewal TTL window in seconds. |
| `metadata` | mapping | Optional extension metadata (e.g., `isolation`, `max_attempts`). |
