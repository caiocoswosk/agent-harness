# 2D Capability Routing, Runtime Handshake & Budget Profiles

`agent-harness` v2.0 decouples **task complexity** from **commercial model names**. Tasks declare a timeless semantic level (`L1`–`L5`), while every runtime dynamically advertises what models and effort controls it actually has available right now.

> **100% Vendor-Agnostic Guarantee:** `src/agent_harness/core/capability.py` and `src/agent_harness/data/capabilities.json` contain **zero hardcoded commercial vendor or model SKU tables** (enforced automatically by `tests/test_capability_gate.py`).

---

## The 2D Matrix (`model_class x reasoning_effort`)

Every execution candidate is evaluated as a 2D pair `(model_class, reasoning_effort)` in O(1) time (`< 1 ms`):

- **Model classes:** `economy` | `standard` | `frontier`
- **Reasoning efforts:** `low` | `medium` | `high`

| Pair (`class:effort`) | Max Reachable Level | Relative Cost Weight | Typical Role |
| :--- | :---: | :---: | :--- |
| `economy:low` | `L1` | `1.0` | Trivial configs, docs, boilerplate |
| `economy:medium` | `L1` | `1.5` | Mechanical edits |
| `economy:high` | `L2` | `2.0` | Routine bugfixes, simple adapters |
| `standard:low` | `L2` | `3.0` | Routine tasks when economy unavailable |
| `standard:medium` | `L3` | `5.0` | Standard engineering features & tests |
| `standard:high` | `L4` | `8.0` | Concurrency, security, complex state |
| `frontier:low` | `L3` | `10.0` | Fast frontier check |
| `frontier:medium` | `L4` | `15.0` | High-complexity architecture |
| `frontier:high` | `L5` | `25.0` | Critical cross-cutting & final escalation |

---

## 4-Layer Session Resolution & Runtime Capability Handshake

```mermaid
flowchart TD
    REQ["Dispatch Request<br/>(next / dispatch-prompt / claim)"] --> L1{"Layer 1: Registered RuntimeMenu?<br/><state_dir>/runtime-menu-<rt>.json"}
    L1 -- Yes --> ENV["Build SessionEnvelope<br/>(selectors, model, class, effort)"]
    L1 -- No --> L2{"Layer 2: SessionIntrospector<br/>(HARNESS_SESSION* env / transcript.jsonl)"}
    L2 --> L3["Layer 3: .harness/local.json<br/>(model_overrides, selector_overrides)"]
    L3 --> L4{"Any explicit selectors?"}
    L4 -- Yes --> ENV
    L4 -- No --> FALL["Layer 4: Universal inherit-only fallback<br/>(handshake_recommended = true)"]
    FALL --> ENV
    ENV --> GATE["CapabilityRouter.evaluate_dispatch()<br/>(Budget Profile + Floor + Ceiling)"]
    GATE -- Allowed --> GRANT["Issue HMAC-signed DispatchGrant<br/>(TTL 120s, bound to session_fingerprint)"]
    GATE -- Blocked --> ERR["Exit 2:<br/>CAPABILITY_INSUFFICIENT /<br/>COST_CEILING_EXCEEDED /<br/>INHERIT_UNVERIFIED"]
```

### Registering a Runtime Menu (Handshake)

When an orchestrator or runtime starts a session, it registers its current model, effort, and available subagent selectors into `<state_dir>/runtime-menu-<runtime>.json`:

```bash
agent-harness session register-menu \
  --runtime my_runtime \
  --session-model balanced-coder \
  --session-class standard \
  --session-effort medium \
  --can-override-effort \
  --selector fast:economy:low \
  --selector balanced:standard \
  --selector deep:frontier:high
```

- Menus are **ephemeral runtime state** stored in `<state_dir>` (never tracked in Git).
- Inspect registered menus at any time with `agent-harness session show-menu [--runtime <name>] [--json]`.
- When a menu is registered for a runtime, `next`, `dispatch-prompt`, and `claim` automatically evaluate live capability gates against it without requiring `--session` on every command.

---

## Budget Profiles (`budget` | `balanced` | `quality`)

Projects and developers can tune cost vs. quality behavior without modifying tasks:

| Profile | L1 / L2 / L3 / L4 / L5 Ceilings | Class Restrictions | Routing Behavior |
| :--- | :---: | :--- | :--- |
| `budget` | `2.0 / 3.0 / 5.0 / 8.0 / 8.0` | Forbids `frontier` (unless `--allow-overcost`) | Minimizes token spend; caps execution at `standard:high` |
| `balanced` _(default)_ | `3.0 / 5.0 / 8.0 / 25.0 / 25.0` | None | Cheapest sufficient pair: `L1–L2` → `economy`, `L3–L4` → `standard`, `L5` → `frontier` |
| `quality` | `5.0 / 8.0 / 15.0 / 25.0 / 25.0` | None | Prefers `standard:high` and `frontier` starting at `L3`/`L4` |

**Resolution Precedence:**
1. Environment variable `HARNESS_BUDGET_PROFILE`
2. Machine-local `.harness/local.json` (`capability.budget_profile`)
3. Project `<harness_home>/config.json` (`budget_profile`)
4. Default (`balanced`)

---

## Anti-Drift `DispatchGrant` Verification

To prevent a session from switching to a weaker or more expensive model between dispatch and execution:

1. `next` or `dispatch-prompt` computes a deterministic `session_fingerprint` from the live `(runtime, parent_model, parent_class, parent_effort, selectors)` and signs a short-lived `DispatchGrant` (default TTL `120s`, max `600s`) using `<git-common-dir>/harness/secret`.
2. The grant is persisted at `<state_dir>/grants/<TASK_ID>.json` and embedded into the `claim` command (`--grant <grant_id>`).
3. `claim` re-introspects the live session (including JSONL transcript tail inspection when available) and calls `CapabilityRouter.verify_grant()`:
   - Rejects invalid signatures (`GRANT_INVALID_SIGNATURE`), expired grants (`GRANT_EXPIRED`), mismatched tasks/levels (`GRANT_TASK_MISMATCH`, `GRANT_LEVEL_MISMATCH`), or mid-session model/effort changes (`SESSION_DRIFT_DETECTED`) with exit code `2`.

---

## 3-Stage Cognitive Escalation Ladder

When a task attempt fails (`fail` or `reap-stale`), `agent-harness` escalates **both** the required capability level and the structured cognitive directives injected by `dispatch-prompt` — making retries effective even on **single-model runtimes**:

| Attempt | Stage | Mode | Capability Bump | Directives Injected |
| :---: | :---: | :--- | :---: | :--- |
| `1` | Stage 1 | `direct` | `+0` | Implement cleanly against plan & DoD; run verify immediately. |
| `2` | Stage 2 | `diagnostic` | `+1` (max `L5`) | Reproduce exact prior failure, inspect prior diff/stderr/error signatures, add targeted regression test. |
| `3+` | Stage 3 | `surgical_containment` | `+2` (max `L5`) | Freeze scope to minimal failing invariant; revert speculative edits; fail cleanly with diagnostics if still blocked. |

---

## Empirical Model Telemetry (`session model-insights`)

`agent-harness session model-insights [--min-samples 3] [--json]` scans local `<state_dir>/events.jsonl` to aggregate success, failure, and post-escalation recovery rates per `(model_or_selector, capability_level)`:

- **Strictly Read-Only:** Never mutates `capabilities.json`, `local.json`, or `runtime-menu*.json`.
- **Actionable Proposals:** Surfaces `reclassify_downgrade` proposals when a selector consistently fails at a level (e.g., `>= 50%` failure rate across `>= 3` samples) and only succeeds after escalation, or `reclassify_upgrade` proposals when an `economy` selector achieves `>= 90%` first-attempt success at `L3+` with zero escalations.

---

## See Also

- [Architecture Overview](./overview.md)
- [Runtime Capability Menu Schema](../reference/schemas.md#11-runtime-menujson-runtime-capability-handshake)
- [Claude Code Runtime Guide](../guides/runtimes/claude-code.md)
- [Antigravity Runtime Guide](../guides/runtimes/antigravity.md)
- [Headless & Custom Runtimes](../guides/runtimes/headless-and-custom.md)
