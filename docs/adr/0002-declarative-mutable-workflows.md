# ADR 0002: Declarative Mutable Workflows & Versioned Evolution

- **Status:** Accepted
- **Date:** 2026-12-06
- **Scope:** Phase B (`V2-05`–`V2-08`)

---

## Context

In v1, `agent-harness` modeled work solely as Level 2 coding tasks (`docs/tasks/<ID>.md`) moving through `claim -> verify -> complete -> merge`. Real-world engineering and non-software projects expose four limitations with a single flat task pipeline:

1. **Diverse lifecycles:** A bugfix needs triage, regression tests, and a PR; a greenfield product feature needs requirements, architecture, an optional prototype, and human sign-off; a thesis or research study needs synchronized LaTeX/MCP manuscripts alongside reproducible code experiments and advisor review. Hardcoding one rigid SDLC forces teams to fight the tool or bypass it.
2. **Workflows evolve mid-flight:** Teams continually refine their processes — adding a security scan stage, toggling a prototype stage to optional, or changing verification/delivery strategies — while existing initiatives are already midway through an older workflow version.
3. **Mid-flight scope expansion:** Work initially triaged as a contained `bugfix` frequently uncovers breaking API or database schema requirements that belong in a full `feature` lifecycle.
4. **Artifacts outside local Git paths:** Design prototypes (`url://`), Overleaf/Notion/Docs manuscripts (`mcp://`), and local markdown/LaTeX files (`file://`) all participate in stage gates, yet `agent-harness` must preserve its zero-external-dependency invariant (`dependencies = []`).

---

## Decision

Introduce a **declarative, versioned workflow engine** (`src/agent_harness/core/workflows.py`), **location-agnostic artifact verifier** (`src/agent_harness/core/artifacts.py`), **Mermaid compiler** (`src/agent_harness/core/workflow_diagram.py`), and **read-only insights analyzer** (`src/agent_harness/core/workflow_insights.py`):

1. **Two-Level Optional Workflow Architecture:**
   - **Level 1 (`WorkItemStore`, `<state_dir>/items/<ITEM_ID>.json`):** Optional stage-gated lifecycle tracking (`start`, `advance`, `approve`, `reject`, `reclassify`) bound to a `WorkflowDefinition`.
   - **Level 2 (`MarkdownBoardProvider`, `<tasks_dir>/<ID>.md`):** Parallel worktree task DAGs (`claim`, `verify`, `complete`, `merge`/`deliver`).
   - Simple projects or chores can use Level 2 directly (`add-task`) or the 3-stage `minimal` preset without Level 1 overhead. `agent-harness guide <ID>` unifies both levels into a single dynamic AI brief.

2. **Immutable Version Snapshots on Workflow Mutation (`v1 -> v2`):**
   - Active definitions live at `<harness_home>/workflows/<id>.json` (`schema_version: 2`).
   - Every `workflow edit` validates the forward `next` DAG (no cycles, no unknown `next`/`on_reject` targets, all stages reachable), increments `version` (`vN -> vN+1`), and preserves an immutable snapshot at `<harness_home>/workflows/history/<id>.v<N>.json`. Attempting to overwrite an existing historical version with different content is rejected.

3. **Explicit Grandfathering vs. Migration Policies (`workflow migrate`):**
   - **Strategy A — `grandfather` (default):** In-flight `WorkItem` records remain pinned to their birth `workflow_version` snapshot (`history/<id>.v<N>.json`) and complete deterministically without surprise gates.
   - **Strategy B — `migrate`:** Active items explicitly transition to `target_version`:
     - Newly added stages *after* `current_stage` enter as `pending`.
     - Newly added stages *before* `current_stage` are marked `grandfathered_skipped` (`--include-earlier skip`, default) or run retroactively (`--include-earlier run`).
     - Removed or renamed active stages require an explicit `--map old_stage=new_stage` mapping (rejected with `WorkflowValidationError` otherwise).

4. **Scope Guards & Non-Destructive Reclassification (`reclassify_item`):**
   - Workflows may declare a `scope_guard` (`forbid_categories`, `watched_paths` via segment-accurate `core.glob_match`, `promote_to`, `policy`).
   - When scope expands (e.g., `dev-standard` / `bugfix` -> `product-full` / `feature`), `item reclassify` switches the item to the target workflow, preserves all `completed_stages`, `history`, `attestations`, `approvals`, and linked `task_ids`, and routes `current_stage` to the earliest incomplete stage of the target workflow so missed earlier gates (such as `requirements` or `architecture`) are executed cleanly.

5. **Location-Agnostic Artifacts & Configurable Human Approval:**
   - `parse_artifact_ref` / `verify_artifact_gate` support `file://` (glob matching, SHA-256 baseline diffing, git status/diff), `mcp://` (zero-dep structured `ArtifactAttestation` with `uri`, `attested_at`, `actor`, `summary`/`version`), and `url://` (attestation or human approval with clickable URL), with logical template interpolation (`{{repo_root}}`, `{{harness_home}}`, `{{docs_dir}}`, `{{tasks_dir}}`, `{{id}}`, `{{item_id}}`).
   - `human_approval.mode` supports `chat_or_cli` (default) and `cli_only` (strictly rejecting `--via chat` with exit `2` / `ApprovalModeError`, with project-level `cli_only` dominating stage-level settings).

6. **Live Mermaid Compilation & Read-Only Insights:**
   - `compile_mermaid` and `render_workflow_markdown` compile any `WorkflowDefinition` into GitHub/VS Code-safe Mermaid `flowchart TD` and `WORKFLOW.md` (with optional `--live` status classes `done`, `active`, `blocked`, `skipped`, `pending`).
   - `analyze_workflow_insights` inspects `events.jsonl` and `items/` **strictly read-only** (`mutated: false`) to surface `skipped_stage`, `recurring_reclassification`, and `emerging_pattern` suggestions without ever silently mutating workflows.

---

## Consequences

### Positive
- **Domain adaptability:** One engine supports lean tasks (`minimal`), guarded engineering (`dev-standard`), full gated product delivery (`product-full`), and hybrid research/thesis pipelines (`hybrid-research`).
- **Safe continuous evolution:** Teams can evolve `workflow.json` at any time without breaking active work items thanks to immutable `history/*.v<N>.json` snapshots and explicit `grandfather`/`migrate` semantics.
- **Zero external dependencies:** `mcp://` attestation and `url://` confirmation work with pure Python stdlib and JSON state, requiring no network SDKs or MCP client libraries inside `agent-harness`.
- **Single-source-of-truth diagrams:** `WORKFLOW.md` and `--live` Mermaid diagrams are compiled directly from `workflow.json`, eliminating diagram drift.

### Negative / Trade-offs
- **Explicit migration mapping for renamed active stages:** Under `policy="migrate"`, renaming or deleting a stage currently occupied by an active item requires an explicit `--map old=new` argument rather than heuristic guessing.
- **Manual attestation for `mcp://` artifacts:** Because `agent-harness` maintains zero runtime MCP dependencies, agents or humans must record external MCP artifact summaries explicitly via `--attest <uri>=<summary>`.

---

## References

- [Custom, Mutable Workflows & Live Flowcharts](../guides/custom-workflows.md)
- [Greenfield vs. Brownfield Setup & Adoption Ladder](../guides/setup-greenfield-brownfield.md)
- [ADR 0001: Zero-DB Git-Native State](./0001-zero-db-git-native-state.md)
- [ADR 0003: Stealth and Untracked Storage Profiles](./0003-stealth-and-untracked-storage-profiles.md)
- [CLI Reference](../reference/cli-reference.md)
- [Configuration & Artifact Schemas](../reference/schemas.md)
