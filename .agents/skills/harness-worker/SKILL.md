---
name: harness-worker
description: >-
  Use inside an Antigravity subagent assigned one agent-harness task. Enforces
  claim, ownership, heartbeats, and verification.
---

# Harness Worker (Antigravity)

Follow `agent-harness protocol` §2 for your `<ID>` and `<AGENT>`. Runtime name: `antigravity`.

1. `agent-harness claim <ID> --agent <AGENT> --runtime antigravity`. Exit `2` means stop and report. Work only inside the returned `lease.worktree_path`.
2. Edit only `owned_paths`. Commit on `task/<id>` inside the worktree.
3. Heartbeat each cycle with `agent-harness heartbeat <ID> --agent <AGENT> --iteration --note "<progress>"`. Exit `4` means stop and `fail`.
4. `agent-harness verify <ID> --agent <AGENT>`, then `complete` only if verify exited `0`.
5. On a blocker, `agent-harness fail <ID> --agent <AGENT> --reason "<root cause>" --error-sig <code>`.
