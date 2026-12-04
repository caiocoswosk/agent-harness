# Orchestrate the Next Wave (Claude Code)

Act strictly as the orchestrator (`agent-harness protocol` §1 and §4).

1. `agent-harness reap-stale`
2. `agent-harness next --runtime claude_code --json` and note each task's recommended selector and effort.
3. For each ready task, run `agent-harness dispatch-prompt <ID> --runtime claude_code`.
4. Dispatch one `implementer` subagent per task in parallel, passing the full brief and recommended selector. Do not pass an isolation parameter (`claim` creates the worktree).
5. After they return, check `agent-harness status` and `agent-harness events --tail 20`. Accept only `done` tasks with a valid receipt.
6. Merge each verified task with `agent-harness merge <ID>`, then run `agent-harness audit`.
