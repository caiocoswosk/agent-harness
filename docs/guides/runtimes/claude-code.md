# Claude Code Runtime Guide

This guide covers configuring and operating `agent-harness` v2.0 with **Claude Code**, supporting both repository-tracked projects and zero-footprint stealth adoption.

---

## 1. Setup & Hook Installation

### Per-Repository Setup (Tracked Projects)

```bash
agent-harness bootstrap --preset auto --runtimes claude --commit
```

This scaffolds:
- `CLAUDE.md` — concise pointer to `agent-harness protocol` and repository workflow rules
- `.claude/settings.json` — `SessionStart` (`agent-harness hook claude-session-start`) and `SubagentStop` (`agent-harness hook claude-subagent-stop`) hooks
- `.claude/agents/` and `.claude/commands/` — orchestrator/worker role definitions and slash commands

### Global Hooks (Zero-Footprint / Stealth Projects)

If you are using `in-repo-untracked` or `external-home` (or want automatic harness awareness across every registered repo without committing `.claude/settings.json`), install global user hooks once:

```bash
agent-harness install-runtime-hooks --global --runtimes claude
```

This idempotently merges the `SessionStart` and `SubagentStop` entries into `~/.claude/settings.json` without overwriting your existing Claude settings. When you open an unregistered repository, the hook exits cleanly with `{}` (zero noise).

---

## 2. Hook Contracts

```mermaid
sequenceDiagram
    participant CC as Claude Code
    participant H1 as hook claude-session-start
    participant H2 as hook claude-subagent-stop
    participant AH as agent-harness Core

    CC->>H1: SessionStart (stdin JSON with cwd)
    H1->>AH: ProjectResolver.resolve(cwd) + session-brief
    AH-->>H1: One-line status + intake/handshake reminder
    H1-->>CC: {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}

    CC->>H2: SubagentStop (stdin JSON with cwd)
    H2->>AH: Audit active leases & receipts
    H2-->>CC: {"hookSpecificOutput": {"hookEventName": "SubagentStop", "additionalContext": "..."}}
```

---

## 3. Runtime Capability Handshake (`session register-menu`)

Because `agent-harness` v2.0 contains **zero hardcoded commercial model tables**, register your active Claude Code model and subagent selectors once per session:

```bash
agent-harness session register-menu \
  --runtime claude_code \
  --session-model "<active-session-model>" \
  --session-class standard \
  --session-effort medium \
  --can-override-effort \
  --selector "<fast-selector>:economy:low" \
  --selector "<standard-selector>:standard" \
  --selector "<deep-selector>:frontier:high" \
  --selector inherit
```

Verify the registered menu:

```bash
agent-harness session show-menu --runtime claude_code
```

Once registered in `<state_dir>/runtime-menu-claude_code.json`:
- `agent-harness next --runtime claude_code --json` automatically selects the cheapest sufficient selector for each `L1`–`L5` task within your active `budget_profile` (`budget` | `balanced` | `quality`) and issues a short-lived `DispatchGrant`.
- `agent-harness dispatch-prompt <ID> --runtime claude_code` renders a self-contained subagent prompt embedding the exact `--grant <grant_id>`.

---

## 4. Subagent Orchestration Rules

1. **Always use `claim` for worktree isolation:** Do NOT rely on runtime-level worktree flags that conflict with `agent-harness`. Let the worker run `agent-harness claim <ID> --agent <AGENT> --runtime claude_code --grant <GRANT_ID>` so `agent-harness` provisions `.worktrees/<ID>` with exact `owned_paths` locking and dependency snapshots.
2. **Parallel waves:** Compute disjoint tasks with `agent-harness next --runtime claude_code --json` and dispatch one worker subagent per task in the returned `ready_wave`.
3. **Hard-gated completion:** Workers must commit on `task/<id>` inside `.worktrees/<ID>`, run `agent-harness verify <ID> --agent <AGENT>`, and only call `agent-harness complete` if `verify` exits `0`.
4. **Delivery & audit:** Only the orchestrator calls `agent-harness deliver <ID>` (or `merge <ID>` / `sync`) and `agent-harness audit`.

---

## 5. Verification & Troubleshooting

Run live diagnostics anytime:

```bash
agent-harness doctor
```

If a task fails with `CAPABILITY_INSUFFICIENT`, `COST_CEILING_EXCEEDED`, or `SESSION_DRIFT_DETECTED`, see [Troubleshooting](../../reference/troubleshooting.md) and [2D Capability Routing](../../architecture/capability-routing.md).
