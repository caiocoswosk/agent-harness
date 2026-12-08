# Agent Harness v2.0 — Phases B through F Implementation Plan

> **Scope:** Complete remaining v2.0 tasks (`V2-05` through `V2-18`) across Phases B, C, D, E, and F with parallel waves where `owned_paths` and `depends_on` are disjoint.
>
> **Non-Negotiable Invariants:**
> 1. Zero external runtime dependencies (`dependencies = []`, Python 3.10+ stdlib + Git only; `gh`/`glab` optional via subprocess).
> 2. 100% backwards compatibility with all existing tests (178 v1 tests + Phase A tests + new tests).
> 3. All code, tests, docs, schemas, and commit messages in English.
> 4. Every task that modifies CLI subcommands in `src/agent_harness/cli.py` MUST keep `docs/reference/cli-reference.md` and `tests/test_docs_sync.py` passing.
> 5. Zero hardcoded vendor model/selector tables in `src/agent_harness/core/` and `src/agent_harness/data/capabilities.json` after `V2-16`.

---

## Task `V2-05` — Declarative Mutable Workflow Engine & Location-Agnostic Artifacts

- **Phase:** `phase-b` | **Capability:** `L4` | **Depends on:** `V2-03`
- **Owned Paths:** `src/agent_harness/core/artifacts.py`, `src/agent_harness/core/workflows.py`, `src/agent_harness/core/ports.py`, `tests/test_workflows_and_artifacts.py`

### Architectural Requirements
1. **`src/agent_harness/core/ports.py` (extension):**
   - Extend `TaskSpec` with backwards-compatible optional fields (all with safe defaults): `repo: str = ""`, `cross_repo_refs: tuple[str, ...] = ()`, `workflow_id: str = ""`, `pr_url: str = ""`, `pr_number: int | None = None`, `delivery_status: str = ""`.
   - Extend `VerificationReceipt` with optional `ci_evidence: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))` (preserving `to_dict()` / `from_dict()` compatibility — omit `ci_evidence` from serialized dict when empty so legacy receipt digests/HMACs remain identical!).
   - Extend `TaskStatus` with `AWAITING_REVIEW = "awaiting_review"`, `PR_OPEN = "pr_open"`, `DELIVERED = "delivered"` (keeping `is_terminal` / `unlocks_dependents` semantics intact: `MERGED`, `DONE`, `DELIVERED` unlock dependents; `AWAITING_REVIEW` and `PR_OPEN` do NOT unless stacked!).
   - Add runtime-checkable Protocol contracts and frozen value objects:
     - `ArtifactRef(uri, scheme, path_or_target, description="")`
     - `ArtifactAttestation(uri, attested_at, actor, summary="", version="", metadata=...)`
     - `DeliveryResult(strategy, task_id, branch, merged, merge_commit="", pr_number=None, pr_url="", status="", details=...)`
     - `CiCheckResult(provider, run_id, workflow_name, conclusion, head_sha, run_url="", passed=False, details=...)`
     - `DeliveryProvider` Protocol (`deliver(...)`, `sync_status(...)`)
     - `CiProvider` Protocol (`trigger_or_watch(...)`, `get_status(...)`)
     - `RuntimeMenu` / `RuntimeMenuSelector` frozen dataclasses for Phase F handshake.
2. **`src/agent_harness/core/artifacts.py` (new module):**
   - Parse and validate `ArtifactRef` URIs: `file://`, `mcp://`, `url://`.
   - Template variable interpolation using `{{repo_root}}`, `{{harness_home}}`, `{{docs_dir}}`, `{{tasks_dir}}`, `{{id}}`, `{{item_id}}`.
   - Gate evaluators:
     - `file://`: supports glob patterns, checks `artifact_exists` and `artifact_modified` (via SHA-256 baseline or git diff).
     - `mcp://`: zero external deps — verifies structured `ArtifactAttestation` recorded in item state (`uri`, `attested_at`, `actor`, `summary`/`version`) + optional human approval.
     - `url://`: checks recorded confirmation/attestation or human approval with clickable URL.
   - `record_attestation(...)` and `verify_artifact_gate(...)`.
3. **`src/agent_harness/core/workflows.py` (new module):**
   - Canonical `workflow.json` v2 schema (`schema_version: 2`, `workflow_id`, `version`, `description`, `applies_to`, `scope_guard`, `stages`).
   - Frozen models: `WorkflowGate`, `ScopeGuard`, `WorkflowStage`, `WorkflowDefinition`, `WorkItem`, `StageTransitionResult`, `ScopeCheckResult`.
   - `WorkflowStore`: load/save versioned workflows (`<harness_home>/workflows/<id>.json` + immutable version snapshots `<harness_home>/workflows/history/<id>.v<N>.json`), list, show, add, edit (auto-bumping `version`), validate DAG/transitions (reject unknown `next`/`on_reject` targets or invalid structures).
   - Optional Level 1 `WorkItemStore` & engine (`<state_dir>/items/<ITEM_ID>.json`):
     - `start_item(workflow_id, title, *, item_id=None, request="", metadata=None)`
     - `advance_item(item_id, *, actor="orchestrator", approvals=None, attestations=None, modified_paths=None, skip_optional=False, skip_reason="", command_runner=None)` — enforces stage gates (`plan_exists`, `artifact_exists`, `artifact_modified`, `artifact_attested`, `human_approval`, `command`, `tasks_registered_and_valid`, `all_tasks_delivered`).
     - `approve_item(item_id, *, actor="human", mode="chat_or_cli", via="cli", note="")` — enforces `human_approval.mode` (`cli_only` rejects `via="chat"`!).
     - `reject_item(item_id, *, reason="", actor="human")` — transitions to `stage.on_reject` (or stays/records rejection).
     - `check_scope_guard(item_id, *, categories=(), touched_paths=()) -> ScopeCheckResult` — checks `forbid_categories` and `watched_paths` (glob matching via `core.glob_match`) and recommends/triggers `promote_to`.
     - `reclassify_item(item_id, target_workflow_id, *, reason="", actor="orchestrator")` — switches workflow cleanly, preserves completed context/history/artifacts/attestations, and inserts any missing earlier stages from the target workflow!
     - `migrate_items_to_version(workflow_id, target_version, *, policy="grandfather", stage_map=None, include_earlier="skip")` — implements Strategy A (`grandfather`) and Strategy B (`migrate` with `grandfathered_skipped` for earlier stages and explicit `stage_map` for removed/renamed stages).
     - `classify_request(request_text, workflows)` — deterministic lightweight scoring helper matching `applies_to` and descriptions so AI/CLI can suggest the best workflow automatically.
     - `build_stage_guide(item, workflow, layout_vars)` — returns structured contract instructing the AI agent what stage it is in, actor, required artifacts, gates, scope_guard checklist, and exact next command.
4. **`tests/test_workflows_and_artifacts.py`:** comprehensive tests for `file://`, `mcp://` attestation, `url://`, versioned workflow editing, Level 1 item lifecycle (`start`/`advance`/`approve`/`reject`), `cli_only` vs `chat_or_cli` approval enforcement, `scope_guard` + `reclassify` (bugfix -> feature preserving context & inserting missing stages), and `grandfather` vs `migrate` policies.

---

## Task `V2-06` — Mermaid Flowchart Compiler, Workflow Insights & Composable Presets

- **Phase:** `phase-b` | **Capability:** `L3` | **Depends on:** `V2-05`
- **Owned Paths:** `src/agent_harness/core/workflow_diagram.py`, `src/agent_harness/core/workflow_insights.py`, `src/agent_harness/data/workflow_presets/**`, `tests/test_workflow_diagram_and_insights.py`

### Architectural Requirements
1. **`src/agent_harness/core/workflow_diagram.py`:**
   - `compile_mermaid(workflow, *, item=None, live=False) -> str` — compiles any `WorkflowDefinition` into valid GitHub/VS Code Mermaid `flowchart TD` with properly quoted node labels (no unescaped special characters), stage actors, capabilities, required artifacts, gates, `next` edges, and `on_reject` dashed edges.
   - When `live=True` and `item` is provided, styles nodes with `:::done`, `:::active`, `:::blocked`, `:::skipped`, `:::pending` and emits matching `classDef` definitions.
   - `render_workflow_markdown(workflow, *, item=None, live=False) -> str` — generates full `WORKFLOW.md` with embedded Mermaid block, stage table (actor, artifacts, gates, verification, delivery), and scope guard summary.
2. **`src/agent_harness/core/workflow_insights.py`:**
   - `analyze_workflow_insights(events_path, *, items=None, workflows=None, min_occurrences=3) -> dict[str, Any]` — analyzes local `events.jsonl` and work items to surface actionable, data-backed suggestions (never mutating workflows automatically!):
     - Frequently skipped optional stages (`skipped_stage`)
     - Recurring reclassifications (`recurring_reclassification`, e.g., bugfix -> feature in `src/api/**`)
     - Recurring manual task path patterns (`emerging_pattern`, e.g., repeated tasks touching similar path clusters)
   - `render_insights_text(report) -> str`.
3. **`src/agent_harness/data/workflow_presets/` (bundled JSON presets):**
   - `minimal.json` (lean 3-stage task flow)
   - `dev-standard.json` (`bugfix` / `feature` standard dev flow with explicit verification & delivery blocks and `scope_guard`)
   - `product-full.json` (requirements -> architecture -> prototype -> human approval -> plan_tasks -> implement -> verify -> deliver)
   - `hybrid-research.json` (versatile non-software/hybrid workflow, e.g. thesis/TCC synchronizing written chapters + experiments + benchmarks + advisor review, supporting `file://` and `mcp://` artifacts)
   - Loader helpers `list_workflow_presets()` and `load_workflow_preset(name)` in `workflow_diagram.py` or a small helper exported cleanly.
4. **`tests/test_workflow_diagram_and_insights.py`:** tests static and `--live` Mermaid compilation, Markdown rendering, all 4 bundled presets validating cleanly against `WorkflowDefinition`, and all 3 insight detectors.

---

## Task `V2-07` — Wire Workflows, Items, Approvals, Guide & Two-Phase Setup into CLI & Templates

- **Phase:** `phase-b` | **Capability:** `L4` | **Depends on:** `V2-06`, `V2-13`
- **Owned Paths:** `src/agent_harness/cli.py`, `src/agent_harness/templates/**`, `tests/test_harness.py`, `docs/reference/cli-reference.md`

### Architectural Requirements
1. **`src/agent_harness/cli.py`:**
   - Expose new CLI subcommands (and document every one in `docs/reference/cli-reference.md` so `test_docs_sync.py` stays 100% green!):
     - `workflow` subcommands: `list`, `show <id>`, `add <id> [--preset <name> | --from-file <path>]`, `edit <id> [--add-stage ... | --remove-stage ... | --set-delivery ... | --set-verification ... | --from-file <path>]`, `migrate <id> --to-version <N> [--policy grandfather|migrate] [--map old=new]`, `diagram [<id>] [--item <ITEM_ID>] [--live] [--out <path>]`, `insights [--json]`
     - `item` subcommands: `start --title <title> [--workflow <id> | --auto] [--request <text>] [--id <ITEM_ID>]`, `show <ITEM_ID> [--json]`, `list [--json]`, `advance <ITEM_ID> [--skip] [--skip-reason <text>] [--attest <uri>=<summary>]`, `approve <ITEM_ID> [--via cli|chat] [--note <text>]`, `reject <ITEM_ID> --reason <text>`, `reclassify <ITEM_ID> --to <workflow_id> --reason <text>`
     - `guide <ID> [--json]` — works for both a Level 1 WorkItem (`F01`, etc.) and a Level 2 Task (`T01`, etc.), rendering a concise dynamic brief for the AI agent (stage/task instructions, required artifacts, gates, scope guard checklist, and next command) without requiring the user to name a workflow manually.
     - `setup [--profile <storage_profile>] [--preset <workflow_preset>] [--enforcement <advisory|scoped|strict>] [--approval-mode <chat_or_cli|cli_only>] [--delivery <local-merge|pull-request|branch-only>] [--verification <local|ci|hybrid>] [--reconfigure] [--non-interactive] [--json]` — two-phase setup (Phase 1 runs `inspect_repository()`; Phase 2 applies configuration + workflow preset + renders Mermaid preview + writes `WORKFLOW.md` when applicable; never silently assumes delivery/verification without reporting explicit choices).
2. **`src/agent_harness/templates/**`:**
   - Update `AGENTS.md.tmpl`, `CLAUDE.md.tmpl`, and skill templates concisely to mention `guide`, `doctor`, `inspect`, and workflow scope-guard / reclassification discipline while preserving all existing template placeholders and tests.
3. **`tests/test_harness.py`:** add end-to-end CLI tests for `workflow`, `item`, `guide`, `approve` (`chat_or_cli` vs `cli_only`), `reclassify`, and `setup --non-interactive`.

---

## Task `V2-08` — Phase B Living Documentation & ADR 0002

- **Phase:** `phase-b` | **Capability:** `L2` | **Depends on:** `V2-07`
- **Owned Paths:** `docs/guides/custom-workflows.md`, `docs/guides/setup-greenfield-brownfield.md`, `docs/adr/0002-*.md`, `docs/reference/cli-reference.md`, `docs/reference/schemas.md`

### Architectural Requirements
- `docs/guides/custom-workflows.md`: mutable versioned workflows, presets (`minimal`, `dev-standard`, `product-full`, `hybrid-research`/thesis example), location-agnostic artifacts (`file://`, `mcp://` attestation, `url://`), `scope_guard` + `reclassify`, Mermaid `--live` diagrams, and `workflow insights`.
- `docs/guides/setup-greenfield-brownfield.md`: two-phase setup (`inspect` -> co-creation -> Mermaid preview), greenfield vs brownfield adoption ladder (`advisory` -> `scoped` -> `strict`), hook coexistence.
- `docs/adr/0002-declarative-mutable-workflows.md`: ADR 0002 documenting two-level optional workflows, versioned immutability, grandfathering vs migration, and scope guards.
- Enrich `docs/reference/cli-reference.md` and `docs/reference/schemas.md` (with valid JSON for `workflow.json` v2 and `WorkItem`). Keep `test_docs_sync.py` 100% passing.

---

## Task `V2-09` — Hybrid/CI Verification, Delivery Orchestration & GitHub Provider (`gh` CLI)

- **Phase:** `phase-c` | **Capability:** `L4` | **Depends on:** `V2-07`
- **Owned Paths:** `src/agent_harness/core/ci_verify.py`, `src/agent_harness/core/delivery.py`, `src/agent_harness/providers/github_delivery.py`, `src/agent_harness/providers/registry.py`, `tests/test_delivery_and_ci.py`

### Architectural Requirements
1. **`src/agent_harness/providers/registry.py` (extension):**
   - Extend `PluginRegistry` to register and resolve `DeliveryProvider` (`github://`, `plugin://...`) and `CiProvider` (`github://`, `plugin://...`), with helpers `load_delivery_provider(...)` and `load_ci_provider(...)`, keeping 100% backwards compatibility with existing board/coordinator registry methods.
2. **`src/agent_harness/providers/github_delivery.py` (new module):**
   - Implements both `DeliveryProvider` and `CiProvider` via `gh` CLI subprocess (injectable `runner` callable for 100% deterministic mock testing with zero network!).
   - `GitHubDeliveryProvider`: creates/updates PRs (`gh pr create` / `gh pr view`), supports `--base` for stacked PRs (`task/<parent>`), respects `stealth=True` (omitting all `Harness-*` trailers and harness branding from PR bodies!), and queries PR merge/review status (`gh pr view --json state,mergedAt,mergeCommit,url,number,headRefOid`).
   - `GitHubCiProvider`: watches or queries GitHub Actions runs (`gh run list` / `gh run watch` / `gh pr checks`), strictly verifying that the CI run's `headSha` matches the exact local `head_sha`!
3. **`src/agent_harness/core/ci_verify.py` (new module):**
   - Orchestrates verification modes: `local`, `ci`, `hybrid`.
   - `local`: runs local commands (compatible with existing receipt flow).
   - `ci`: ensures clean branch, pushes branch when permitted, checks CI workflow(s) via `CiProvider`, enforces `ci_result.head_sha == local_head_sha` and `conclusion == "success"`, and returns structured `ci_evidence` block for HMAC signing.
   - `hybrid`: runs fast local commands first; ONLY if local passes, invokes CI verification and combines both local results and verified `ci_evidence` for the exact same `head_sha`.
4. **`src/agent_harness/core/delivery.py` (new module):**
   - Orchestrates explicit delivery strategies (`local-merge`, `pull-request`, `branch-only`) — NEVER silently picks a hidden default when a workflow specifies strategy/merge_owner/dependent_policy!
   - Supports `merge_owner` (`human` | `harness` | `auto`), `dependent_policy` (`wait_for_merge` | `stacked_pr`), stealth-clean PR body generation (with DoD checklist, verification summary, optional cross-repo links), and `sync_deliveries(...)` detecting merged PRs to transition `awaiting_review`/`pr_open` -> `merged` and unlock dependents.
5. **`tests/test_delivery_and_ci.py`:** thorough unit/contract tests with mocked subprocesses covering `local`/`ci`/`hybrid` verification, `head_sha` mismatch rejection, `local-merge`/`pull-request`/`stacked-pr`/`branch-only`, stealth PR scrubbing (zero `Harness-` strings!), `sync_deliveries`, and `PluginRegistry` registration + `plugin://` loading.

---

## Task `V2-10` — Integrate Hybrid/CI Verify, Deliver, Sync & CI Receipt Evidence into CLI, Security & Board

- **Phase:** `phase-c` | **Capability:** `L4` | **Depends on:** `V2-09`
- **Owned Paths:** `src/agent_harness/cli.py`, `src/agent_harness/core/security.py`, `src/agent_harness/providers/markdown_board.py`, `tests/test_governance.py`, `docs/reference/cli-reference.md`

### Architectural Requirements
1. **`src/agent_harness/core/security.py`:**
   - Support optional `ci_evidence` block inside `VerificationReceipt` HMAC payload signing and validation (`validate_receipt(..., require_ci=False)` verifies `ci_evidence["head_sha"] == current_head` and `ci_evidence["passed"] is True` when present or required).
2. **`src/agent_harness/providers/markdown_board.py`:**
   - Persist and parse optional v2 frontmatter fields cleanly (only emitted when non-empty/set, keeping existing task Markdown output byte-compatible!): `workflow_id`, `pr_url`, `pr_number`, `delivery_status` (and ready for `repo`, `cross_repo_refs`).
3. **`src/agent_harness/cli.py`:**
   - Extend `verify` with `--mode <local|ci|hybrid>` and `--ci-workflow <name>` (repeatable), signing `ci_evidence` into the HMAC receipt.
   - Add `deliver <ID>` command (`--strategy <local-merge|pull-request|branch-only>`, `--base <branch>`, `--stacked`, `--merge-owner <human|harness|auto>`, `--dry-run`, `--into`, `--trailer`, `--keep-branch`) while keeping `merge` as a 100% backwards-compatible alias for `local-merge`.
   - Add `sync [--json]` command synchronizing open PRs via `DeliveryProvider` -> transitions merged PRs to `merged`, unlocks dependents, and cleans up completed worktrees.
   - Update `compute_ready_wave` / dependency satisfaction so `dependent_policy == "stacked_pr"` can unlock a dependent task once parent is `awaiting_review`/`pr_open`/`verified`, while default `wait_for_merge` keeps requiring `merged`/`done`.
   - Document `deliver` and `sync` (and updated `verify` flags) in `docs/reference/cli-reference.md`.
4. **`tests/test_governance.py`:** add tests for HMAC receipts with `ci_evidence`, `deliver` (`local-merge` alias parity, `pull-request`, `branch-only`, stacked PR), and `sync` unlocking dependents.

---

## Task `V2-11` — Phase C Documentation (`pr-and-ci-verification.md`)

- **Phase:** `phase-c` | **Capability:** `L2` | **Depends on:** `V2-10`
- **Owned Paths:** `docs/guides/pr-and-ci-verification.md`, `docs/reference/cli-reference.md`, `docs/reference/schemas.md`

### Architectural Requirements
- `docs/guides/pr-and-ci-verification.md`: complete guide to PR delivery, stacked PRs, existing repository CI (`local`/`ci`/`hybrid`), stealth PR hygiene, `sync`, and GitHub Reusable Workflow with Mermaid diagrams.
- Update `docs/reference/cli-reference.md` and `docs/reference/schemas.md` (documenting `ci_evidence` receipt schema and delivery config). Keep `test_docs_sync.py` 100% passing.

---

## Task `V2-12` — Single Adaptive Isolation Engine (Dynamic HEAD Metrics, Sparse-Worktree & Lockfile-Hash Dep Snapshots)

- **Phase:** `phase-d` | **Capability:** `L4` | **Depends on:** `V2-03`
- **Owned Paths:** `src/agent_harness/core/runner.py`, `tests/test_runner_and_worktree.py`, `tests/test_runner_e2e.py`

### Architectural Requirements
1. **`src/agent_harness/core/runner.py`:**
   - **Dynamic per-HEAD measurement (`measure_repo_metrics`):** cached by `HEAD` SHA in `<state_dir>/repo-metrics.json` (tracked file count via `git ls-tree -r --name-only HEAD`, estimated repo size, Git LFS detection via `.gitattributes` `filter=lfs`). Supports manual override (`full` | `sparse`) via `.harness/local.json` (`worktree_mode`).
   - **Automatic `sparse-worktree`:** when metrics exceed threshold (default `>= 5000` files or `>= 250 MB` or LFS present, configurable via params/local.json), provisions worktree with `git worktree add --no-checkout` + `GIT_LFS_SKIP_SMUDGE=1` + `git sparse-checkout init --cone` / `set` covering `owned_paths` base dirs, `readonly_paths` base dirs, and root manifests!
   - **On-demand read-only expansion (`expand_worktree_readonly(worktree, path)`):** runs `git sparse-checkout add` to materialize extra directories read-only in a sparse worktree without loosening `owned_paths` enforcement!
   - **Lockfile-hash immutable dependency snapshots + CoW `reflink`:**
     - Computes lockfile hash (`package-lock.json` / `pnpm-lock.yaml` / `yarn.lock` -> `node_modules`; `uv.lock` / `poetry.lock` / `requirements.txt` -> `.venv`).
     - Stores immutable snapshots under `<state_dir>/deps/<kind>-<hash>/` with a `meta.json` record.
     - When task does NOT own manifests/lockfiles: symlinks or mounts the immutable lockfile-hash snapshot (falling back cleanly to existing root symlink if snapshot not created yet, preserving 100% backwards compatibility with existing `test_runner_and_worktree.py`!).
     - When task DOES own manifests/lockfiles: attempts CoW `reflink` copy (`cp --reflink=auto` / platform-safe probe, never corrupting shared snapshot!) or isolates worktree dependency directory with shared package-manager caches (`NPM_CONFIG_CACHE`, `UV_CACHE_DIR`, `CARGO_TARGET_DIR`, `GOMODCACHE`).
     - **`gc_dep_snapshots(repo_root, *, state_dir=None, dry_run=False)`:** removes unused lockfile-hash snapshots not referenced by any active worktree or current HEAD lockfile.
2. **`tests/test_runner_and_worktree.py` & `tests/test_runner_e2e.py`:** keep all existing tests passing and add thorough tests for HEAD-SHA metric caching, automatic sparse-worktree activation (via low threshold / LFS fixture), `expand_worktree_readonly`, lockfile-hash immutable snapshots protecting parallel workers when another task mutates `package.json`, and `gc_dep_snapshots`.

---

## Task `V2-13` — Wire `worktree include` & `deps gc` into CLI + Phase D Docs & ADR 0004

- **Phase:** `phase-d` | **Capability:** `L3` | **Depends on:** `V2-12`
- **Owned Paths:** `src/agent_harness/cli.py`, `docs/guides/large-repositories.md`, `docs/adr/0004-*.md`, `docs/reference/cli-reference.md`

### Architectural Requirements
1. **`src/agent_harness/cli.py`:**
   - Expose `worktree include <task_id> <path> [--json]` calling `runner.expand_worktree_readonly(...)`.
   - Expose `deps gc [--dry-run] [--json]` calling `runner.gc_dep_snapshots(...)`.
   - Wire adaptive sparse-worktree provisioning into `cmd_claim` worktree creation cleanly while preserving all existing worktree behavior on small repos.
2. **Docs:**
   - `docs/guides/large-repositories.md`: adaptive sparse-worktree engine, dynamic HEAD SHA metrics, LFS skip, `worktree include`, CoW reflink + lockfile-hash snapshots, and `deps gc` (with Mermaid diagrams).
   - `docs/adr/0004-adaptive-sparse-worktree-and-dep-snapshots.md`: ADR 0004.
   - Update `docs/reference/cli-reference.md` with `worktree include` and `deps gc`. Ensure `test_docs_sync.py` passes 100%.

---

## Task `V2-14` — Multi-Repo Workspace Engine (Without Extra Git Control-Plane Repo)

- **Phase:** `phase-e` | **Capability:** `L4` | **Depends on:** `V2-10`, `V2-13`
- **Owned Paths:** `src/agent_harness/core/workspace.py`, `tests/test_workspace_multirepo.py`

### Architectural Requirements
1. **`src/agent_harness/core/workspace.py` (new module):**
   - Workspace model supporting BOTH modes with ZERO extra Git repo:
     - **Parent-folder workspace:** `<parent_dir>/.harness/workspace.json` (parent dir is NOT a Git repo, contains sibling Git repos).
     - **Virtual workspace:** `<xdg_data>/agent-harness/workspaces/<name>/workspace.json` pointing to repos scattered across the filesystem, registered in `<xdg_config>/agent-harness/workspaces.json`.
   - `WorkspaceRepo`, `WorkspaceConfig`, `CrossRepoRef`, `ResolvedCrossRepoRef`, `DriftFinding`.
   - `create_workspace(...)`, `attach_repo(...)`, `load_workspace(...)`, `workspace_status(...)`, `workspace_audit(...)`.
   - **Repo-scoped ownership:** `repo_owned_sets_overlap(repo_a, paths_a, repo_b, paths_b)` — identical paths in different repos NEVER collide!
   - **Strictly versioned cross-repo references (`<repo>@<ref>:<path>`):**
     - `parse_cross_repo_ref(raw) -> CrossRepoRef`
     - `resolve_cross_repo_ref(workspace, ref, *, state_dir=None, materialize=False, receipt_lookup=None) -> ResolvedCrossRepoRef`: resolves exact commit SHA (from git branch/tag/SHA or verified task receipt `head_sha`), reads file via `git show <sha>:<path>` immune to checked-out working tree branch, optionally materializes read-only snapshot under `<state_dir>/cross-refs/`, and checks whether local branch is behind `origin/<ref>` when remote exists.
     - `detect_cross_repo_drift(workspace, recorded_refs) -> list[DriftFinding]` returning `CROSS_REPO_REF_DRIFT` when `<repo>@<ref>` has moved to a newer SHA since resolution!
   - **Coordinated PR cross-linking:** `build_coordinated_pr_links(tasks_with_prs, *, stealth=False)` generating markdown cross-links and topological merge order across repos!
2. **`tests/test_workspace_multirepo.py`:** tests parent-folder & virtual workspaces (asserting ZERO `.git` created in workspace root), `(repo, path)` ownership non-collision, `<repo>@<ref>:<path>` reading via `git show` even while target repo has a different branch checked out, `CROSS_REPO_REF_DRIFT` detection, coordinated PR links + merge order, and `workspace_status` / `workspace_audit`.

---

## Task `V2-15` — Wire Multi-Repo Workspace & Cross-Repo Refs into CLI, Board & Phase E Docs

- **Phase:** `phase-e` | **Capability:** `L4` | **Depends on:** `V2-14`
- **Owned Paths:** `src/agent_harness/cli.py`, `src/agent_harness/providers/markdown_board.py`, `docs/guides/multi-repo-workspaces.md`, `docs/adr/0005-*.md`, `docs/reference/cli-reference.md`, `tests/test_workspace_multirepo.py`

### Architectural Requirements
1. **`src/agent_harness/providers/markdown_board.py`:** serialize/deserialize `repo` and `cross_repo_refs` cleanly on `TaskSpec` frontmatter (omitted when empty for full backwards compatibility).
2. **`src/agent_harness/cli.py`:**
   - Expose `workspace` subcommands: `create <name> [--dir <path> | --virtual] [--repo <alias>=<path>]`, `attach <alias> <path> [--workspace <name|path>]`, `status [--workspace <name|path>] [--json]`, `audit [--workspace <name|path>] [--json]`.
   - Expose `ref resolve <repo@ref:path> [--workspace <name|path>] [--materialize] [--json]`.
   - Support `--repo <alias>` and `--cross-repo-ref <repo@ref:path>` in `add-task`, repo-scoped ownership checks in `validate-plan` / `next` / `claim`, and cross-repo PR linking in `deliver`.
3. **Docs & Tests:**
   - `docs/guides/multi-repo-workspaces.md` (with Mermaid diagrams) and `docs/adr/0005-multi-repo-without-control-plane-repo.md`.
   - Update `docs/reference/cli-reference.md` and add CLI tests to `tests/test_workspace_multirepo.py`. Ensure `test_docs_sync.py` passes 100%.

---

## Task `V2-16` — 100% Agnostic Capability Routing (Runtime Capability Handshake, Budget Profiles & Empirical Telemetry)

- **Phase:** `phase-f` | **Capability:** `L4` | **Depends on:** `V2-07`
- **Owned Paths:** `src/agent_harness/core/capability.py`, `src/agent_harness/data/capabilities.json`, `tests/test_capability_gate.py`

### Architectural Requirements
1. **Remove ALL hardcoded vendor model/selector tables:**
   - Remove `DEFAULT_RUNTIME_SELECTORS` vendor entries (`haiku`, `sonnet`, `opus`, `flash_lite`, `flash`, `pro`) from `src/agent_harness/core/capability.py`!
   - Remove commercial vendor model names (`haiku`, `sonnet`, `opus`, `claude`, `gemini`, `gpt`, `flash`, etc.) from `src/agent_harness/data/capabilities.json`! Replace with strictly timeless abstract concepts: `economy` / `standard` / `frontier`, `L1`–`L5`, `low`/`medium`/`high`, generic structural size/tier heuristics (`mini`, `lite`, `small`, `fast`, `nano`, `tiny`, `large`, `ultra`, `max`), and `budget_profiles` (`budget`, `balanced`, `quality`).
   - Verify automated agnosticism grep: ZERO commercial vendor names (`haiku`, `sonnet`, `opus`, `claude`, `gemini`, `gpt`, `flash_lite`, `anthropic`, `openai`, `google`) in `src/agent_harness/core/capability.py` and `src/agent_harness/data/capabilities.json`!
2. **Runtime Capability Handshake (`runtime-menu.json`):**
   - `RuntimeMenu` & `register_runtime_menu(state_dir, runtime, menu_dict)` / `load_runtime_menu(state_dir, runtime)` saving ephemeral per-runtime menu cache (`<state_dir>/runtime-menu-<runtime>.json` or `<state_dir>/runtime-menu.json`).
   - Menu schema (`schema_version: 1`, `runtime`, `registered_at`, `session_model`, `session_class`, `session_effort`, `can_override_effort`, `selectors: [{name, model_class, fixed_effort, can_override_effort, is_inherit}]`).
   - Resolution priority: (1) explicit registered `RuntimeMenu`, (2) extensible `SessionIntrospector` registry (default introspectors reading env vars / transcript path without hardcoded vendor SKU tables), (3) optional user `.harness/local.json` overrides, (4) universal `inherit`-only fallback (with `handshake_recommended=True` signal when no menu is registered!).
3. **Budget profiles (`budget` | `balanced` | `quality`):**
   - `budget`: tightens cost ceilings, forbids `frontier` without `--allow-overcost`.
   - `balanced`: default 2D mapping (`L1-L2` -> `economy`, `L3-L4` -> `standard`, `L5` -> `frontier`).
   - `quality`: unlocks `standard:high` / `frontier` starting from `L3`/`L4`.
4. **Empirical model telemetry (`analyze_model_insights(events_path)`):**
   - Computes per-model / per-selector success & failure rates across `L1`–`L5` from `events.jsonl` and proposes reclassification when a selector registered as `standard` repeatedly fails at `L3` and only passes after escalation.
5. **Backwards compatibility & `tests/test_capability_gate.py`:**
   - Keep exported helper names (`build_session_envelope`, `default_selector_for_level`, `default_selectors_for_runtime`, `CapabilityRouter`, `load_capability_config`, etc.) working cleanly so `cli.py` and all non-capability tests stay 100% green!
   - Update `tests/test_capability_gate.py` with comprehensive tests for Runtime Capability Handshake, budget profiles, `SessionIntrospector`, empirical model insights, AND an automated vendor-agnosticism grep test asserting zero hardcoded vendor names in `core/capability.py` and `data/capabilities.json`!

---

## Task `V2-17` — Conformance Suite (C1–C6), Contract Tests & Blind Agent E2E

- **Phase:** `phase-f` | **Capability:** `L4` | **Depends on:** `V2-15`, `V2-16`
- **Owned Paths:** `src/agent_harness/core/conformance.py`, `tests/test_runtime_contracts.py`, `tests/test_conformance_framework.py`

### Architectural Requirements
1. **`src/agent_harness/core/conformance.py` (new module):**
   - Standardized scenarios **`C1`–`C6`**:
     - `C1`: Full workflow + Orchestrator/Worker discipline
     - `C2`: Auto-classification + Scope reclassification (`bugfix` -> `feature`)
     - `C3`: Parallel wave (2 disjoint workers, zero overlap, 2 valid HMAC receipts)
     - `C4`: Stealth / untracked mode (`in-repo-untracked` / `external-home`) with existing tracked `AGENTS.md` and 0 git status/diff leaks
     - `C5`: Multi-repo versioned workspace (`api-repo` + `front-repo`, `<repo>@<ref>:<path>`, zero extra Git repo)
     - `C6`: Real model x effort routing + anti-token-waste (`L1` economy, `L4` standard:high/frontier, retry escalation, zero overcost)
   - `init_sandbox(scenario_id, target_dir=None)` — creates disposable sandbox repo(s) in temp dir and returns scenario prompt + metadata.
   - `grade_sandbox(sandbox_dir, *, scenario_id=None, runtime="generic", telemetry_paths=None)` — 100% objective evaluator checking `events.jsonl`, HMAC receipts, `git status`, `git log`, `audit`, worktree boundaries, and real runtime telemetry.
   - Pluggable `RuntimeTelemetryInspector` (inspecting transcript JSONL, subagent logs, runner JSON logs, and `DispatchGrant` vs `events.jsonl` drift without hardcoding commercial vendor model lists).
   - `run_conformance(runtime, scenarios, *, driver_cmd=None, dry_run=False)` and `render_parity_report(results) -> str` producing `conformance-report.md` Markdown parity table.
2. **`tests/test_runtime_contracts.py` (Layer 1 — `$0` CI Contract Tests + Blind Agent E2E):**
   - Hook contract tests for Antigravity (`session-start` stdin JSON -> `injectSteps[].systemMessage.systemMessage`) and Claude Code (`claude-session-start`, `claude-subagent-stop`) across `in-repo-tracked`, `in-repo-untracked`, and `external-home` profiles including pre-existing tracked `AGENTS.md`!
   - Blind Agent E2E simulator interacting ONLY via CLI stdout/stderr (`hook session-start`, `next`, `guide`, `dispatch-prompt`, `claim`, `verify`, `complete`, `merge`, `audit`), testing both happy paths and adversarial cases: direct commit on `main` blocked, out-of-bounds edit rejected, `bugfix -> feature` reclassify, `COST_CEILING_EXCEEDED` (exit `2`), `CAPABILITY_INSUFFICIENT` (exit `2`), and escalation on retry.
3. **`tests/test_conformance_framework.py`:** tests `init_sandbox` + `grade_sandbox` for all 6 scenarios `C1`–`C6`, `RuntimeTelemetryInspector`, and `conformance-report.md` parity matrix generation.

---

## Task `V2-18` — Wire `session register-menu` & `conformance` into CLI, Final Docs, PROTOCOL & v2.0.0 Release Metadata

- **Phase:** `phase-f` | **Capability:** `L3` | **Depends on:** `V2-17`
- **Owned Paths:** `src/agent_harness/cli.py`, `src/agent_harness/data/PROTOCOL.md`, `docs/PROTOCOL.md`, `docs/README.md`, `docs/architecture/**`, `docs/guides/runtimes/**`, `docs/reference/cli-reference.md`, `docs/reference/schemas.md`, `docs/reference/troubleshooting.md`, `README.md`, `pyproject.toml`, `src/agent_harness/__init__.py`

### Architectural Requirements
1. **`src/agent_harness/cli.py`:**
   - Expose `session` subcommands: `session register-menu --runtime <name> (--file <path> | --json-data <json> | --selector <name:class[:effort]> ...)` and `session show-menu [--runtime <name>] [--json]` and `session model-insights [--json]`.
   - Wire registered `RuntimeMenu` and project `budget_profile` from `config.json` into `next`, `dispatch-prompt`, and `claim`!
   - Expose `conformance` subcommands: `conformance init-sandbox <C1..C6> [--dir <path>] [--json]`, `conformance grade <sandbox_dir> [--scenario <C1..C6>] [--runtime <name>] [--telemetry <path>] [--json]`, `conformance run --runtime <name> [--scenarios C1,C2,...] [--driver-cmd <cmd>] [--out <path>]`, `conformance report [--results <dir>] [--out <path>]`.
2. **Version bump to `2.0.0`:**
   - Update `pyproject.toml` (`version = "2.0.0"`, `dependencies = []`) and `src/agent_harness/__init__.py` (`__version__ = "2.0.0"`).
3. **Final Documentation Suite (100% English, Mermaid diagrams, zero broken links):**
   - Update `src/agent_harness/data/PROTOCOL.md` and `docs/PROTOCOL.md` (kept byte-identical!) with v2 protocol rules (storage profiles, workflows/guide, Runtime Capability Handshake, deliver/sync, multi-repo refs).
   - Complete `docs/architecture/overview.md`, `docs/architecture/security-model.md`, `docs/architecture/capability-routing.md`, `docs/architecture/provider-plugins.md`, `docs/architecture/conformance-testing.md`.
   - Complete `docs/guides/runtimes/claude-code.md`, `docs/guides/runtimes/antigravity.md`, `docs/guides/runtimes/headless-and-custom.md`.
   - Complete `docs/reference/troubleshooting.md`, update `docs/reference/cli-reference.md`, `docs/reference/schemas.md` (including `runtime-menu.json` and `workspace.json`), `docs/README.md` (linking ALL completed guides, architecture docs, runtime guides, references, and ADRs 0001–0005), and `README.md`.
   - Ensure `tests/test_docs_sync.py` and the full test suite pass 100%!

## Task `V2-19` — Update GitHub repository owner URLs to caiocoswosk/agent-harness

- **Kind:** `chore` · **Effort:** `low`
- **Request:** "Replace <OWNER>/agent-harness and my-org/agent-harness placeholders with caiocoswosk/agent-harness in README, docs, bootstrap default, and pyproject URLs"
- **Owned Paths:** `README.md`, `docs/guides/pr-and-ci-verification.md`, `src/agent_harness/bootstrap.py`, `pyproject.toml`
- **Verification:** `PYTHONPATH="$(pwd)/src" python3 -m unittest tests/test_docs_sync.py tests/test_bootstrap_and_standalone.py -v`
- **Definition of Done:**
  - README.md install URLs use https://github.com/caiocoswosk/agent-harness.git
  - docs/guides/pr-and-ci-verification.md reusable workflow examples use caiocoswosk/agent-harness
  - src/agent_harness/bootstrap.py defaults GITHUB_REPO to caiocoswosk/agent-harness and pyproject.toml lists [project.urls]
