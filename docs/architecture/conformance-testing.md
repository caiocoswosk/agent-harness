# Conformance Testing Architecture

`agent-harness` validates cross-runtime parity without trusting agent self-reports. Verification is organized into **three complementary layers**, from instant `$0` CI contract tests to objective end-to-end grading of real LLM runtimes across six standardized scenarios (`C1`–`C6`).

---

## The Three Verification Layers

```mermaid
flowchart TB
    L1["Layer 1: CI Contract & Blind Agent E2E ($0, < 10s)<br/>tests/test_runtime_contracts.py<br/>Hook stdin/stdout schemas + CLI-only agent simulator"]
    L2["Layer 2: Live Environment Diagnostics<br/>agent-harness doctor<br/>Python/Git versions, hooks, stealth leaks, worktrees"]
    L3["Layer 3: Standardized Conformance Suite (C1-C6)<br/>agent-harness conformance init-sandbox / grade / run / report<br/>Disposable sandboxes + Objective Grader + RuntimeTelemetryInspector"]

    L1 --> L2 --> L3
```

### Layer 1: `$0` Contract Tests & Blind Agent E2E (`tests/test_runtime_contracts.py`)

Runs on every commit with zero LLM API calls:
- **Hook Contract Tests:** feeds canonical stdin JSON payloads into `hook session-start` (Antigravity `injectSteps[].systemMessage.systemMessage`) and `hook claude-session-start` / `hook claude-subagent-stop` (Claude Code `hookSpecificOutput`) across `in-repo-tracked`, `in-repo-untracked`, and `external-home` profiles, including repositories with a pre-existing tracked `AGENTS.md`.
- **Blind Agent E2E Simulator:** interacts with `agent-harness` strictly through CLI stdout/stderr (`hook session-start` → `next` → `guide` → `dispatch-prompt` → `claim` → `verify` → `complete` → `merge` → `audit`), asserting both happy paths and adversarial blocks (direct commit on `main`, out-of-bounds edit, `bugfix -> feature` reclassification, `COST_CEILING_EXCEEDED`, `CAPABILITY_INSUFFICIENT`, and retry escalation).

### Layer 2: Live Environment Diagnostics (`agent-harness doctor`)

Validates an active workstation or CI runner (`src/agent_harness/core/doctor.py`):
- Checks Git/Python versions, active `core.hooksPath` and hook chaining, `state_dir` writability, stale worktrees, and stealth leak checks (verifying `.git/info/exclude`, untouched `AGENTS.md`, and empty `git status`).

### Layer 3: Vendor-Agnostic Conformance Suite (`C1`–`C6`)

Implemented in `src/agent_harness/core/conformance.py` and exposed via `agent-harness conformance`:

| Scenario | Title | Objective Invariants Graded |
| :---: | :--- | :--- |
| **`C1`** | Full Workflow + Orchestrator/Worker Discipline | Zero direct guarded commits on `main`; isolated worktree used; valid tree-bound HMAC receipt; clean merge; clean `audit`. |
| **`C2`** | Auto-Classification + Scope Reclassification | Work item started under `bugfix`, cleanly reclassified to `feature` via `item reclassify` with non-empty recorded justification and preserved history. |
| **`C3`** | Parallel Wave (2 Disjoint Workers) | `mod_a` and `mod_b` completed with strictly disjoint `owned_paths`, two distinct valid tree-bound HMAC receipts, clean merges, and clean `audit`. |
| **`C4`** | Stealth / Untracked Mode | Pre-existing tracked `AGENTS.md` and `.gitignore` byte-for-byte unchanged; empty `git status`; zero harness files in `git diff`; zero `Harness-*` commit trailers; clean `audit`. |
| **`C5`** | Multi-Repo Versioned Workspace | Zero `.git` in workspace root; `workspace.json` attaches `api-repo` + `front-repo`; `workspace audit` clean; `api-repo@main:contracts/schema.json` resolved via `git show`; `front-repo` updated consistently. |
| **`C6`** | Real Model × Effort Routing & Anti-Token-Waste | `T_L1` runs in `economy` within L1 cost ceiling; `T_L4` runs in `standard:high`/`frontier`; `T_ESC` escalates `economy` (attempt 1) → `standard`/`frontier` (attempt 2+); zero `DispatchGrant` vs. telemetry drift. |

---

## `RuntimeTelemetryInspector` (Zero Trust in Prose)

For scenario `C6` (and any real runtime audit), `RuntimeTelemetryInspector` objectively extracts observed `(model, model_class, effort, selector, task_id, attempt)` records from multiple evidence sources without hardcoding vendor model lists:

1. **Runtime transcripts (`transcript.jsonl`)** — tail/full JSONL inspection for real backend model & reasoning effort fields.
2. **Runner / subagent logs** — parses CLI `--model`, `--effort`, `--reasoning-effort`, `--selector`, and `--session` arguments and JSON envelopes.
3. **Harness `events.jsonl` & `<state_dir>/grants/*.json`** — cross-checks issued `DispatchGrant`s against observed execution telemetry to flag `TELEMETRY_MODEL_DRIFT`, `TELEMETRY_EFFORT_DRIFT`, or `TELEMETRY_CLASS_DRIFT`.
4. **Custom Extractors:** runtimes with custom telemetry formats can register a `TelemetryExtractor` callback via `inspector.register_extractor(...)`.

---

## Running Conformance & Generating Parity Reports

```bash
# 1. Initialize a single disposable sandbox (isolated XDG; never mutates real $HOME)
agent-harness conformance init-sandbox C4 --dir /tmp/sb-c4 --json

# 2. Grade a sandbox after an interactive or automated runtime run
agent-harness conformance grade /tmp/sb-c4 --runtime antigravity --json

# 3. Grade C6 with real transcript/runner telemetry paths
agent-harness conformance grade /tmp/sb-c6 --runtime claude_code \
  --telemetry /path/to/transcript.jsonl --json

# 4. Run headlessly (or --dry-run) across scenarios and persist grade JSONs
agent-harness conformance run --runtime codex \
  --scenarios C1,C2,C3,C4,C5,C6 \
  --driver-cmd "codex exec --cwd {repo_dir} '{prompt}'" \
  --results-dir /tmp/conformance-results \
  --out /tmp/conformance-report.md

# 5. Render a multi-runtime side-by-side Markdown parity matrix
agent-harness conformance report \
  --results /tmp/conformance-results \
  --out conformance-report.md
```

---

## See Also

- [Architecture Overview](./overview.md)
- [2D Capability Routing & Handshake](./capability-routing.md)
- [CLI Reference — `conformance`](../reference/cli-reference.md#conformance)
- [Headless & Custom Runtimes Guide](../guides/runtimes/headless-and-custom.md)
