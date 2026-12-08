# Headless & Custom Runtimes Guide

`agent-harness` v2.0 is **100% runtime-agnostic**. Any AI coding CLI — including **Codex CLI**, **OpenCode**, **Aider**, **Cursor**, **Goose**, or a custom internal script — can act as an orchestrator or worker using the exact same `claim` → `heartbeat` → `verify` → `complete` → `deliver` gates.

---

## 1. Execution Modes for Any Runtime

```mermaid
flowchart LR
    T["Ready Wave<br/>(agent-harness next --json)"] --> M1["Mode 1: Headless Runner<br/>run-task / run-wave<br/>(HARNESS_RUNNER_CMD or local.json)"]
    T --> M2["Mode 2: Sequential Single-Agent<br/>1 agent claims, edits, verifies, delivers"]
    T --> M3["Mode 3: Custom Orchestrator<br/>Reads dispatch-prompt & spawns workers"]
```

### Headless Runner (`run-task` / `run-wave` / `reserve-wave`)

`agent-harness` can drive any external CLI directly while automatically renewing lease heartbeats in the background and checkpointing WIP commits:

```bash
# Option A: Environment variable command template
export HARNESS_RUNNER_CMD="codex exec"
agent-harness run-task T01 --runtime codex
agent-harness run-wave --runtime codex --max 3

# Option B: Explicit CLI flag
agent-harness run-task T01 --runtime opencode --runner-cmd "opencode run"
```

### Reusable Runner Profiles in `.harness/local.json`

Define per-tool profiles in your gitignored `<harness_home>/local.json`:

```json
{
  "runner": {
    "default_profile": "codex",
    "profiles": {
      "codex": {
        "cmd": ["codex", "exec"],
        "runtime": "codex"
      },
      "opencode": {
        "cmd": ["opencode", "run"],
        "runtime": "opencode"
      },
      "aider": {
        "cmd": ["aider", "--yes-always", "--message-file", "{prompt_file}"],
        "runtime": "aider"
      }
    }
  }
}
```

Then run:

```bash
agent-harness run-wave --profile opencode --max 2
```

When running multiple concurrent orchestrators against the same repository, pre-reserve waves on the lease coordinator first:

```bash
agent-harness reserve-wave --runtime codex --max 4
```

---

## 2. Registering Your Runtime Menu (`session register-menu`)

Because `agent-harness` never hardcodes vendor model names, tell the router what selectors your CLI supports:

```bash
# Example: Codex / OpenCode / Aider / custom multi-tier wrapper
agent-harness session register-menu \
  --runtime codex \
  --session-model "my-standard-model" \
  --session-class standard \
  --session-effort medium \
  --can-override-effort \
  --selector "fast-model:economy:low" \
  --selector "std-model:standard" \
  --selector "deep-model:frontier:high"
```

Or load from a JSON file (useful in CI or wrapper scripts):

```bash
agent-harness session register-menu --runtime custom_cli --file /path/to/runtime-menu.json --json
```

For **single-model runtimes** (where every worker runs on the same model), register only `inherit` or a single selector. On retries, `agent-harness` automatically applies the **3-Stage Cognitive Escalation Ladder** (`Direct` → `Diagnostic + Diff/Stderr` → `Surgical Containment`) in `dispatch-prompt` so retries remain effective even without swapping models.

---

## 3. Wrapping Long Synchronous Commands (`exec`)

If a worker needs to execute a long-running build, database migration, or E2E test suite inside `.worktrees/<ID>` without letting its lease expire:

```bash
agent-harness exec T01 --agent codex-t01-att1 --interval 60 --cwd .worktrees/T01 -- \
  npm run test:e2e
```

`exec` renews the lease heartbeat in a background thread every `--interval` seconds (without incrementing the iteration counter) until the command exits.

---

## 4. Evaluating Any Custom Runtime with Conformance (`C1`–`C6`)

Verify that your custom CLI wrapper obeys all `agent-harness` invariants objectively:

```bash
# Dry-run sandbox creation for all 6 standardized scenarios
agent-harness conformance run \
  --runtime my_custom_cli \
  --scenarios C1,C2,C3,C4,C5,C6 \
  --dry-run \
  --results-dir /tmp/conformance-results

# Full headless execution with your driver command
agent-harness conformance run \
  --runtime my_custom_cli \
  --scenarios C1,C2,C3,C4,C5,C6 \
  --driver-cmd "my-cli --cwd {repo_dir} --prompt {prompt}" \
  --results-dir /tmp/conformance-results \
  --out conformance-report.md
```

Driver commands receive both template placeholders (`{sandbox_dir}`, `{repo_dir}`, `{scenario_id}`, `{runtime}`, `{prompt}`) and environment variables (`CONFORMANCE_SCENARIO_ID`, `CONFORMANCE_RUNTIME`, `CONFORMANCE_SANDBOX_DIR`, `CONFORMANCE_REPO_DIR`, `CONFORMANCE_PROMPT`, `CONFORMANCE_TELEMETRY_DIR`).

---

## See Also

- [2D Capability Routing & Handshake](../../architecture/capability-routing.md)
- [Conformance Testing Architecture](../../architecture/conformance-testing.md)
- [Claude Code Guide](./claude-code.md)
- [Antigravity Guide](./antigravity.md)
- [CLI Reference](../../reference/cli-reference.md)
