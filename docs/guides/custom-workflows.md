# Custom, Mutable Workflows & Live Flowcharts

`agent-harness` models project lifecycles with **declarative, versioned workflows** (`workflow.json` v2) and an **optional Level 1 work-item engine** (`WorkItemStore`). Instead of hardcoding a rigid SDLC, teams and solo practitioners can start from a bundled preset, evolve stages over time without breaking in-flight work, track non-software or hybrid deliverables (`file://`, `mcp://`, `url://`), enforce scope boundaries, and compile live Mermaid flowcharts directly from workflow state.

> **Architectural rationale:** See [ADR 0002: Declarative Mutable Workflows & Versioned Evolution](../adr/0002-declarative-mutable-workflows.md).

---

## 1. Two-Level Optional Architecture

`agent-harness` separates **Level 1 (Workflow & Stage Lifecycle)** from **Level 2 (Parallel Task Execution)** so you never pay orchestration overhead for trivial tasks while still supporting full product and research lifecycles:

```mermaid
flowchart TD
    REQ["User Request"] --> CHOICE{"Needs multi-stage gating<br/>or non-code deliverables?"}
    CHOICE -->|"No (direct coding task)"| L2ONLY["Level 2 Only: add-task -> claim -> verify -> complete -> merge"]
    CHOICE -->|"Yes (feature, bugfix, research)"| L1["Level 1 WorkItem: item start (--workflow or --auto)"]

    L1 --> GUIDE1["agent-harness guide I01"]
    GUIDE1 --> STAGES["Stage Gates (artifacts, approvals, commands)"]
    STAGES -->|"Planning stage"| LINK["Decompose into Level 2 Tasks (docs/tasks/T*.md)"]
    LINK --> WAVE["Parallel Wave Execution (next -> claim -> verify -> complete -> merge)"]
    WAVE -->|"tasks_registered_and_valid / all_tasks_delivered"| DONE["item advance -> done"]
```

- **Level 1 is completely optional:** Repositories using `minimal` or direct `agent-harness add-task` can skip `item` commands altogether.
- **Unified AI entry point (`guide`):** Running `agent-harness guide <ID>` automatically resolves either a Level 1 `WorkItem` (`I01`) or a Level 2 `Task` (`T01`), returning the current objective, required artifacts, active gates, `scope_guard` checklist, and exact next command without requiring the user or agent to memorize workflow names.

---

## 2. Bundled Workflow Presets

Four validated v2 presets ship in `src/agent_harness/data/workflow_presets/` and can be inspected or instantiated via `agent-harness workflow list` and `agent-harness workflow add`:

| Preset | `applies_to` Tags | Stages | Default Verification / Delivery | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **`minimal`** | `minimal`, `chore`, `small-task`, `quick` | `plan` -> `implement` -> `deliver` | `local` / `local-merge` | Straightforward engineering chores and small tasks. |
| **`dev-standard`** | `bugfix`, `hotfix`, `refactor`, `maintenance`, `dev` | `triage` -> `plan_tasks` -> `implement` -> `verify_local` -> `deliver_pr` | `local` / `pull-request` | Standard bugfixes and maintenance with `scope_guard` protection (`promote_to: product-full`). |
| **`product-full`** | `feature`, `product`, `redesign`, `epic`, `greenfield` | `requirements` -> `architecture` -> `prototype` _(optional)_ -> `human_approval` -> `plan_tasks` -> `implement` -> `verify` -> `deliver` | `hybrid` / `pull-request` | Full product features requiring design artifacts, human sign-off, and hybrid local + CI verification. |
| **`hybrid-research`** | `research`, `thesis`, `paper`, `experiment`, `benchmark`, `hybrid` | `hypothesis` -> `experiment` -> `benchmark` -> `writeup` -> `advisor_review` | `local` / `branch-only` | Non-software or hybrid research (e.g., thesis / TCC synchronizing LaTeX chapters, MCP-connected manuscripts, code experiments, and benchmarks). |

### Hybrid Research & Thesis Example (`hybrid-research`)

Because `agent-harness` treats artifacts as location-agnostic URIs (`file://`, `mcp://`, `url://`), `hybrid-research` coordinates written chapters and executable experiments in a single reproducible pipeline:

1. **`hypothesis`** (`orchestrator`, `L3`): Requires both `file://{{docs_dir}}/chapters/{{id}}-outline.md` (`artifact_exists`) and `mcp://overleaf/project/thesis/outline-{{id}}` (`artifact_attested`).
2. **`experiment`** (`worker`, `isolated_worktree`, `L3`): Implements experimental code and datasets under `file://experiments/{{id}}/**` (`artifact_modified`).
3. **`benchmark`** (`worker`, `automated`, `L2`): Runs `python3 scripts/run_benchmark.py --id {{id}}`, checks `file://results/{{id}}/metrics.json`, and requires a valid `receipt_valid` signature (`on_reject: experiment`).
4. **`writeup`** (`orchestrator`, `L3`): Verifies `file://{{docs_dir}}/chapters/{{id}}.tex` was modified (`artifact_modified`) and `mcp://overleaf/project/thesis/chapter-{{id}}` is attested (`artifact_attested`, `on_reject: benchmark`).
5. **`advisor_review`** (`human`): Enforces `human_approval` with `mode: "cli_only"` and `branch-only` delivery (`on_reject: writeup`).

```bash
# Register the hybrid-research preset as "thesis"
agent-harness workflow add thesis --preset hybrid-research

# Start a chapter + experiment work item
agent-harness item start --workflow thesis --id CH03 --title "Chapter 3: Sparse Worktree Benchmarks"

# Advance once outline is created and remote Overleaf MCP artifact is attested
agent-harness item advance CH03 --attest "mcp://overleaf/project/thesis/outline-CH03=Approved outline v2 in Overleaf"
```

---

## 3. Location-Agnostic Artifacts & Template Variables

Workflow `required_artifacts` and gate URIs accept three URI schemes parsed by `src/agent_harness/core/artifacts.py`:

| Scheme | Example | Gate Evaluation Mechanism |
| :--- | :--- | :--- |
| **`file://`** | `file://{{docs_dir}}/architecture/{{id}}.md` | Segment-accurate glob matching via `core.glob_match`. `artifact_exists` checks presence; `artifact_modified` compares against SHA-256 baseline snapshots (captured when entering the stage) or `git status` / `git diff`. |
| **`mcp://`** | `mcp://overleaf/project/thesis/chapter-{{id}}` | Zero external dependencies: requires a structured `ArtifactAttestation` (`uri`, `attested_at`, `actor`, and non-empty `summary` or `version`) recorded via `item advance --attest <uri>=<summary>`. Optional `require_human_approval: true` adds a human check. |
| **`url://`** | `url://https://www.figma.com/file/abc123` | Validates an `http://` or `https://` target and requires either a recorded attestation or explicit human approval carrying the clickable URL. |

*(Bare relative paths such as `docs/plan.md` are normalized to `file://docs/plan.md` automatically.)*

### Supported Template Placeholders

All artifact URIs and `command` gates interpolate logical layout variables so workflows remain portable across [storage profiles](./storage-and-stealth-mode.md):

- `{{repo_root}}` — Canonical repository root
- `{{harness_home}}` — Resolved harness home (`.harness` or XDG data directory)
- `{{docs_dir}}` — Logical docs directory
- `{{tasks_dir}}` — Logical tasks directory
- `{{id}}` / `{{item_id}}` — Active `WorkItem` identifier (e.g., `I01`, `CH03`)

---

## 4. Stage Gates & Configurable Human Approval

Each stage in `workflow.json` v2 can combine one or more objective gates:

- **Artifact gates:** `plan_exists`, `artifact_exists`, `artifact_modified`, `artifact_attested`
- **Task & Delivery gates:** `tasks_registered_and_valid`, `receipt_valid`, `all_tasks_delivered`, `ci_passed`, `pr_merged`
- **Command gate:** `command` (runs a shell command in `repo_root` and requires exit code `0`)
- **Human approval gate:** `human_approval` (enforces explicit sign-off before advancing)

### `chat_or_cli` vs. `cli_only` Approval Enforcement

```mermaid
flowchart LR
    APPR["agent-harness item approve I01 --via <cli|chat>"] --> CHECK{"Effective approval mode<br/>(config.json or gate.mode)"}
    CHECK -->|"chat_or_cli"| OK1["Accepts --via chat or --via cli"]
    CHECK -->|"cli_only and --via cli"| OK2["Accepts terminal CLI approval"]
    CHECK -->|"cli_only and --via chat"| ERR["REJECTED (exit 2: ApprovalModeError)"]
```

- **`chat_or_cli`** (default): An agent can record conversational approval (`--via chat`) after the user confirms in chat, or the user can approve directly from a terminal (`--via cli`).
- **`cli_only`**: Strictly rejects `--via chat` with exit code `2` (`ApprovalModeError`). Use `cli_only` in `config.json` (`human_approval.mode`) or on high-risk gates (production deploys, `advisor_review`, security sign-offs). Project-level `cli_only` in `config.json` always dominates stage-level `chat_or_cli`.

---

## 5. Scope Guard & Dynamic Reclassification (`bugfix -> feature`)

Lightweight workflows like `dev-standard` (tagged `bugfix`) protect against silent scope creep using a `scope_guard` block:

```json
"scope_guard": {
  "description": "Contained fix without breaking public API contracts or UX flow overhaul.",
  "forbid_categories": ["breaking_api_change", "ux_flow_change", "new_schema_entity"],
  "watched_paths": ["openapi.yaml", "schema/**", "migrations/**", "src/api/public/**"],
  "promote_to": "product-full",
  "policy": "recommend_or_announce"
}
```

When `evaluate_scope_guard()` detects a forbidden category or a touched `watched_paths` glob — or when the orchestrator realizes mid-flight that a bugfix requires architectural design — run `item reclassify`:

```mermaid
sequenceDiagram
    participant Agent as Orchestrator / Agent
    participant Store as WorkItemStore
    participant Item as WorkItem (I01)

    Note over Item: Workflow: dev-standard (stage: triage done, plan_tasks active)
    Agent->>Store: item reclassify I01 --to product-full --reason "Requires breaking API + schema migration"
    Store->>Item: Preserve completed_stages, history, attestations, approvals, task_ids
    Store->>Item: Insert missing earlier stages (requirements, architecture, prototype, human_approval)
    Store-->>Agent: Reclassified! current_stage -> requirements (earliest incomplete stage)
```

```bash
agent-harness item reclassify I01 --to product-full --reason "Fix requires new DB schema entity and API v2 endpoint"
agent-harness guide I01
```

Reclassification is **non-destructive**: all previously completed stages, `attestations`, `approvals`, `task_ids`, and `history` remain intact, and the item resumes at the earliest incomplete stage of the target workflow.

---

## 6. Mutable Versioned Workflows (`v1 -> v2`) & Migration Policies

Workflows evolve over time via `agent-harness workflow edit`. Every edit validates the DAG (no unknown `next`/`on_reject` targets, no forward cycles, all stages reachable from entry), automatically increments `version` (`v1 -> v2`), and writes an **immutable snapshot** to `<harness_home>/workflows/history/<id>.v<N>.json`:

```bash
# Add an optional security review stage before delivery (auto-bumps v1 -> v2)
agent-harness workflow edit dev-standard \
  --add-stage security_review \
  --name "Security Review" \
  --actor worker \
  --capability L4 \
  --before deliver_pr \
  --optional \
  --gate "command:python3 scripts/security_scan.py"
```

### Grandfathering vs. Migration (`workflow migrate`)

When `workflow edit` bumps `v1 -> v2` while active work items are still running on `v1`, `agent-harness` offers two explicit strategies:

| Policy | Command | Behavior for Active `v1` Items |
| :--- | :--- | :--- |
| **Strategy A: `grandfather`** _(default)_ | `agent-harness workflow migrate dev-standard --to-version 2 --policy grandfather` | Active items stay bound to immutable snapshot `history/dev-standard.v1.json` and finish cleanly without disruption. New items start on `v2`. |
| **Strategy B: `migrate`** | `agent-harness workflow migrate dev-standard --to-version 2 --policy migrate [--map old=new] [--include-earlier skip\|run]` | Active items move to `v2`. New stages *after* `current_stage` enter as `pending`. New stages *before* `current_stage` are marked `grandfathered_skipped` (`--include-earlier skip`, default) or executed retroactively (`--include-earlier run`). Removed/renamed current stages require `--map old=new`. |

---

## 7. Live Mermaid Flowcharts & `WORKFLOW.md`

Compile any workflow (static or overlaid with a live `WorkItem`) into GitHub/VS Code-compatible Mermaid `flowchart TD` or a complete `WORKFLOW.md` document:

```bash
# Print raw Mermaid flowchart for a workflow
agent-harness workflow diagram product-full

# Overlay live work-item statuses (:::done, :::active, :::blocked, :::skipped, :::pending)
agent-harness workflow diagram --item I01 --live

# Generate a full WORKFLOW.md with metadata, flowchart, stage table, and scope guard summary
agent-harness workflow diagram product-full --markdown --out docs/WORKFLOW.md
```

Live diagrams attach deterministic CSS classes (`done` green, `active` amber, `blocked` red, `skipped` indigo dashed, `pending` gray) so teams and AI agents can inspect workflow bottlenecks at a glance:

```mermaid
flowchart TD
    S_requirements["1. Requirements Specification (orchestrator · L3)<br/>Artifacts: file://docs/requirements/I01.md<br/>Gates: artifact_modified"]:::done
    S_architecture["2. Architecture & Design (orchestrator · L4)<br/>Artifacts: file://docs/architecture/I01.md<br/>Gates: artifact_exists"]:::done
    S_prototype["3. Prototype [optional] (worker · L3)<br/>Gates: artifact_exists"]:::skipped
    S_human_approval["4. Human Scope & Design Approval (human)<br/>Gates: human_approval (chat_or_cli)"]:::active
    S_plan_tasks["5. Plan Parallel Tasks (orchestrator · L3)<br/>Gates: tasks_registered_and_valid"]:::pending
    S_done(["Done"]):::pending

    S_requirements --> S_architecture
    S_architecture -->|"pass"| S_prototype
    S_prototype -->|"pass / skip"| S_human_approval
    S_human_approval -->|"approved"| S_plan_tasks
    S_human_approval -.->|"reject"| S_requirements
    S_plan_tasks --> S_done

    classDef done fill:#d1fae5,stroke:#059669,color:#065f46
    classDef active fill:#fef3c7,stroke:#d97706,color:#92400e
    classDef skipped fill:#e0e7ff,stroke:#6366f1,color:#3730a3,stroke-dasharray: 4 2
    classDef pending fill:#f3f4f6,stroke:#6b7280,color:#374151
```

---

## 8. Read-Only Workflow Insights (`workflow insights`)

`agent-harness workflow insights` analyzes local `<state_dir>/events.jsonl` logs and `<state_dir>/items/*.json` records **strictly read-only** (`"mutated": false`) to surface three empirical patterns once they meet `--min-occurrences` (default `3`):

1. **`skipped_stage`**: An optional stage repeatedly skipped across items (ignoring `grandfathered_skipped` migration markers), suggesting removal via `workflow edit --remove-stage`.
2. **`recurring_reclassification`**: Repeated workflow transitions (e.g., `dev-standard -> product-full` frequently touching `src/api/**`), suggesting tighter `scope_guard` / `applies_to` rules or a dedicated intermediate workflow.
3. **`emerging_pattern`**: Repeated manual/unassigned tasks sharing common directory clusters (computed via maximal closed frequent cluster sets), suggesting a new workflow via `workflow add`.

```bash
agent-harness workflow insights --min-occurrences 3
agent-harness workflow insights --json
```

`workflow insights` **never** mutates workflows automatically — humans or orchestrators explicitly review suggestions and apply changes via `workflow edit` or `workflow add`.

---

## See Also

- [Greenfield vs. Brownfield Two-Phase Setup](./setup-greenfield-brownfield.md)
- [Storage Profiles & Stealth Mode](./storage-and-stealth-mode.md)
- [ADR 0002: Declarative Mutable Workflows](../adr/0002-declarative-mutable-workflows.md)
- [CLI Reference](../reference/cli-reference.md)
- [Configuration & Artifact Schemas](../reference/schemas.md)
