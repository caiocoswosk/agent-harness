---
name: harness-orchestrator
description: >-
  Use when acting as the orchestrator for agent-harness tasks in Antigravity:
  register requests, dispatch waves via invoke_subagent, and merge verified tasks.
---

# Harness Orchestrator (Antigravity)

Follow [AGENTS.md](../../../AGENTS.md) and `agent-harness protocol` §1, §4, and §8. Runtime name: `antigravity`.

1. Register each request with `agent-harness add-task` (PROTOCOL §0). Never edit guarded paths yourself.
2. Run `agent-harness reap-stale`, then `agent-harness next --runtime antigravity --json`.
3. For each ready task, run `agent-harness dispatch-prompt <ID> --runtime antigravity`.
4. Dispatch each task with `invoke_subagent`:
   - `TypeName`: `"self"`
   - `Role`: `"Task <ID> Worker"`
   - `Workspace`: `"inherit"`. Do not use `"share"`. The worker's `claim` creates its own `.worktrees/<ID>`, and sharing the workspace causes a double-worktree lock split.
   - `Prompt`: the full dispatch output, plus an instruction to follow [.agents/skills/harness-worker/SKILL.md](../harness-worker/SKILL.md).
5. Monitor with `agent-harness status` and `agent-harness events --tail 20`. For a worker that exited without `complete` or `fail`, run `agent-harness fail <ID> --agent <AGENT> --force --reason "<cause>"`.
6. Merge each `done` task with `agent-harness merge <ID>`, then run `agent-harness audit`.
