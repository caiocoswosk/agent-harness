# agent-harness — Agent Instructions (Vendor-Neutral)

> Applies to every AI coding agent working on this repository, regardless of vendor or runtime.
> Run `agent-harness protocol` for the full normative specification.

## 1. Roles

- **Orchestrator** (one per session): the main agent. It never implements a task or edits a guarded path itself. It registers every request as a task, dispatches one worker per task, merges with `merge`, and audits with `audit`.
- **Worker** (one per task): executes exactly one task through `claim → heartbeat → commit → verify → complete` (or `fail`), staying strictly inside its `owned_paths`.

## 2. Core Commands

```bash
agent-harness add-task ...                    # register a request (PROTOCOL §0)
agent-harness reap-stale                      # release stale leases
agent-harness next --runtime <RUNTIME> --json # ready wave and selectors
agent-harness dispatch-prompt <ID> --runtime <RUNTIME>
agent-harness status && agent-harness events --tail 20
agent-harness merge <ID>                      # only the orchestrator, only via the harness
agent-harness audit
```

`--runtime` accepts any name (`--ecosystem` is an alias). Headless runners use `run-task`, `run-wave`, and `reserve-wave`; long commands use `exec`.

## 3. Model Selection

Tasks declare a capability level (`L1`–`L5`), never a hardcoded vendor model name. Ask the harness which selector and effort to use for a task (`agent-harness next --runtime <RUNTIME> --session <model>:<effort> --json`) and follow its routing and escalation decisions.

## 4. Non-Negotiable Guarantees

1. **Ownership:** a task never edits outside `owned_paths`. Overlaps are rejected at `claim`.
2. **Verification:** only `verify` exit `0` followed by `complete` finishes a task. Prose is never proof.
3. **Merge only via harness:** task branches reach `main` only through `agent-harness merge <ID>`, which writes Git trailers and updates `docs/tasks/<ID>.md` atomically.
4. **Audit:** `agent-harness audit` flags direct guarded commits, unmapped merges, and done tasks without a valid receipt.
