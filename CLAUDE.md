# agent-harness — Claude Code Adapter

> Thin Claude Code adapter. General rules are in [AGENTS.md](./AGENTS.md); run `agent-harness protocol` for the full specification.

## Orchestrator-Only Rule

- The main Claude Code session is **the orchestrator only**. Register every request with `/project:intake` (or `agent-harness add-task`) before work, and never edit guarded paths in the main thread.
- Delegate each task to one `implementer` or `verifier` subagent (`.claude/agents/`). Do not pass an Agent `isolation` parameter; `claim` creates the git worktree.
- Merge only with `agent-harness merge <ID>`; never run `git merge` for task branches by hand.

## Commands

- `/project:orchestrate` — dispatch the next ready wave (`.claude/commands/orchestrate.md`).
- `/project:intake` — register a new request as a task (`.claude/commands/intake.md`).
- `/project:status` — show live harness state (`.claude/commands/status.md`).

Model selection comes from the per-runtime selector returned by `agent-harness next --runtime claude_code --json`. Never hardcode a model SKU.
