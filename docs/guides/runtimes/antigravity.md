# Antigravity Runtime Guide

This guide explains how to configure and run `agent-harness` v2.0 with **Antigravity** (`agy` CLI and Antigravity IDE), covering hooks, skills, `Workspace: inherit` subagent rules, transcript auto-discovery, and the Runtime Capability Handshake.

---

## 1. Setup & Hook Installation

### Per-Repository Setup (Tracked Projects)

```bash
agent-harness bootstrap --preset auto --runtimes antigravity --commit
```

This scaffolds:
- `AGENTS.md` — concise vendor-neutral instructions pointing to `agent-harness protocol`
- `.agents/hooks.json` — `SessionStart` hook running `agent-harness hook session-start`
- `.agents/skills/harness-orchestrator/` & `.agents/skills/harness-worker/` — native Antigravity skills

### Global Hooks (Zero-Footprint / Stealth Projects)

For `in-repo-untracked` or `external-home` repositories (or repositories with a pre-existing tracked `AGENTS.md`), install global hooks once:

```bash
agent-harness install-runtime-hooks --global --runtimes antigravity
```

This idempotently updates `~/.gemini/antigravity/hooks.json`. On any repository registered in `$XDG_CONFIG_HOME/agent-harness/projects.json`, `agent-harness hook session-start` injects a compact `injectSteps[].systemMessage.systemMessage` brief at session start; on unconfigured repositories it returns `{}` silently.

---

## 2. Critical Subagent Rule: Always Use `Workspace: inherit`

When an Antigravity orchestrator spawns worker subagents via `invoke_subagent`:

```mermaid
flowchart LR
    ORCH["Antigravity Orchestrator"] -->|"invoke_subagent(Workspace='inherit')"| W1["Worker T01<br/>claims .worktrees/T01"]
    ORCH -->|"invoke_subagent(Workspace='inherit')"| W2["Worker T02<br/>claims .worktrees/T02"]
    W1 --> COMMON["Shared <git-common-dir>/harness/<br/>(state.json, receipts/, .lock)"]
    W2 --> COMMON
```

- **ALWAYS pass `Workspace: "inherit"`** (never `Workspace: "branch"` or `"share"`).
- Why: `agent-harness claim` creates its own isolated `.worktrees/<ID>` branch (`task/<id>`) and shares runtime state/receipts/locks through `<git-common-dir>/harness/`. Spawning an extra cloned workspace splits `<git-common-dir>`, causing receipts and leases to become invisible to the orchestrator.
- **Always pass `--root <repo_root>`** on `agent-harness` CLI commands invoked from inside a worktree or parent workspace so paths resolve deterministically.

---

## 3. Runtime Capability Handshake (`session register-menu`)

Register your active Antigravity session model and available subagent model selectors at the beginning of an orchestrator session:

```bash
agent-harness session register-menu \
  --runtime antigravity \
  --session-model "<active-session-model>" \
  --session-class standard \
  --session-effort medium \
  --no-override-effort \
  --selector "<economy-selector>:economy:low" \
  --selector "<standard-selector>:standard:medium" \
  --selector "<frontier-selector>:frontier:high" \
  --selector inherit
```

Inspect the active menu or review empirical selector accuracy from `events.jsonl`:

```bash
agent-harness session show-menu --runtime antigravity
agent-harness session model-insights --runtime antigravity
```

---

## 4. Transcript Auto-Discovery & Drift Protection

`core/capability.py` supports automatic backend model/effort introspection from JSONL conversation transcripts (`discover_transcript_path` and `introspect_transcript_model`):

- **Supported environment variables:**
  - `HARNESS_TRANSCRIPT_PATH` (explicit path to `transcript.jsonl`)
  - `HARNESS_BRAIN_DIR` / `HARNESS_ARTIFACT_DIR` (or `ANTIGRAVITY_BRAIN_DIR` / `ANTIGRAVITY_ARTIFACT_DIR` when `--runtime antigravity`)
  - `HARNESS_CONVERSATION_ID` + `HARNESS_APP_DATA_DIR` (or `ANTIGRAVITY_CONVERSATION_ID` + `ANTIGRAVITY_APP_DATA_DIR`)
- Tail-scanning reads at most the last 64 KB in binary mode (`< 1 ms`), detecting mid-session model switches before `claim --grant <grant_id>` accepts a task (`SESSION_DRIFT_DETECTED`, exit `2`).
- Discovery **never** scans unrelated sessions on disk; it activates only when an explicit path, artifact dir, or conversation ID is supplied.

---

## 5. Worker Keepalive & Verification Checklist

1. Claim with `--agent <agent_id> --runtime antigravity` (plus `--grant <id>` when issued).
2. Send keepalive heartbeats every 60–90 seconds during long reads/waits **without** `--iteration` (`agent-harness heartbeat <ID> --agent <AGENT> --note "<progress>"`), and pass `--iteration` once per edit/test cycle.
3. Commit all changes inside `.worktrees/<ID>` on `task/<id>` before running `verify`.
4. Run `verify` and ONLY call `complete` if `verify` exits `0`.
5. Report results to the orchestrator via `send_message`.

---

## See Also

- [2D Capability Routing & Handshake](../../architecture/capability-routing.md)
- [Storage Profiles & Stealth Mode](../storage-and-stealth-mode.md)
- [Troubleshooting](../../reference/troubleshooting.md)
