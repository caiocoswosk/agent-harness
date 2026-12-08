# Writing Provider Plugins

`agent-harness` isolates its hexagonal core (`src/agent_harness/core/`) from external storage, issue trackers, lease backends, Git hosting, and CI engines using four `@runtime_checkable` Python Protocols defined in `src/agent_harness/core/ports.py`.

Any team can plug in custom backends (Linear, Jira, GitLab, Bitbucket, Buildkite, Notion, Redis, DynamoDB) using a `plugin://module.path:ClassName` URI without modifying a single line of `core/`.

---

## The Four Provider Ports

```mermaid
flowchart LR
    CLI["CLI & Core Engine"] --> REG["PluginRegistry<br/>(providers/registry.py)"]
    REG --> P1["TaskBoardProvider<br/>default: markdown://docs/tasks"]
    REG --> P2["LeaseCoordinator<br/>default: git://origin"]
    REG --> P3["DeliveryProvider<br/>default: github://"]
    REG --> P4["CiProvider<br/>default: github://"]
    P1 -.-> E1["plugin://my_pkg.board:LinearBoard"]
    P2 -.-> E2["plugin://my_pkg.lease:RedisLeaseCoordinator"]
    P3 -.-> E3["plugin://my_pkg.delivery:GitLabDelivery"]
    P4 -.-> E4["plugin://my_pkg.ci:BuildkiteCi"]
```

| Port Protocol | Built-in Default | Env Var | CLI Override Flag | `.harness/local.json` Key |
| :--- | :--- | :--- | :--- | :--- |
| `TaskBoardProvider` | `markdown://docs/tasks` | `HARNESS_BOARD` | `--board <uri>` | `providers.board` (or `board_uri`) |
| `LeaseCoordinator` | `git://origin` | `HARNESS_COORDINATOR` | `--coordinator <uri>` | `providers.coordinator` (or `coordinator_uri`) |
| `DeliveryProvider` | `github://` | `HARNESS_DELIVERY` | `deliver/sync --delivery-provider <uri>` | `providers.delivery` (or `delivery_uri`) |
| `CiProvider` | `github://` | `HARNESS_CI` | `verify --ci-provider <uri>` | `providers.ci` (or `ci_uri`) |

**Resolution Precedence:** Explicit CLI flag > Environment variable > `.harness/local.json` > Built-in default.

---

## URI Syntax & Dynamic Instantiation

`PluginRegistry` (`src/agent_harness/providers/registry.py`) parses URIs of the form:

```text
plugin://<module.path>:<ClassName>[/<target>][?<key>=<val>&...]
```

Examples:
- `plugin://acme_harness.linear:LinearBoard/ENG?team=platform&token_env=LINEAR_API_KEY`
- `plugin://acme_harness.gitlab:GitLabDelivery/acme/web?host=gitlab.internal`
- `plugin://acme_harness.ci:BuildkiteCi/acme/web?queue=linux`

When instantiating a plugin, `PluginRegistry` follows two steps:
1. If the class defines a `@classmethod def from_uri(cls, uri: ProviderURI, *, root: pathlib.Path | None = None, **kwargs)`, it invokes `from_uri`.
2. Otherwise, it inspects `__init__` and injects only the keyword arguments accepted by the signature (`root`, `target`, `uri`, `params`, plus unpacked query keys from `uri.params`).
3. Finally, `PluginRegistry` validates `isinstance(instance, <PortProtocol>)`. If any required method is missing, it raises `ProviderConfigError` listing the exact missing methods.

---

## Port Method Contracts

### 1. `TaskBoardProvider`

Required methods (`core/ports.py`):
- `list_tasks() -> list[TaskSpec]`
- `get_task(task_id: str) -> TaskSpec | None`
- `save_task(task: TaskSpec) -> TaskSpec`
- `delete_task(task_id: str) -> bool`
- `update_status(task_id: str, status: TaskStatus, *, merge_commit: str | None = None) -> TaskSpec`

### 2. `LeaseCoordinator`

Required methods (`core/ports.py`):
- `list_leases() -> list[LeaseRecord]`
- `get_lease(task_id: str) -> LeaseRecord | None`
- `reserve(task_id, agent_id, *, ttl_sec=120, owned_paths=(), exclusive_resources=(), runtime="generic") -> LeaseRecord`
- `claim(task_id, agent_id, *, ttl_sec=240, timeout_sec=900, owned_paths=(), exclusive_resources=(), runtime="generic", attempt=1) -> LeaseRecord`
- `heartbeat(task_id, agent_id, *, ttl_sec=240, increment_iteration=False, error_sig=None, note="") -> LeaseRecord`
- `mark_verified(task_id, agent_id, receipt: VerificationReceipt) -> LeaseRecord`
- `mark_merged(task_id, merge_commit: str, *, receipt: VerificationReceipt | None = None) -> LeaseRecord`
- `release(task_id, agent_id, *, status=TaskStatus.FAILED, reason="", preserve_work=True) -> None`
- `reap_stale(now_iso: str | None = None) -> list[LeaseRecord]`
- `is_merged(task_id: str) -> bool`

Raise `LeaseConflictError` on genuine lock contention (never silently overwrite another active agent's lease).

### 3. `DeliveryProvider`

Required methods (`core/ports.py`):
- `deliver(task: TaskSpec, *, branch: str, base_branch: str = "main", title: str = "", body: str = "", strategy: str = "pull-request", merge_owner: str = "human", stealth: bool = False, dry_run: bool = False, metadata: Mapping[str, Any] | None = None) -> DeliveryResult`
- `sync_status(task: TaskSpec, *, branch: str = "", pr_number: int | None = None, pr_url: str = "") -> DeliveryResult`

> **Stealth Requirement:** When `stealth=True`, your `deliver()` implementation MUST NOT inject `Harness-*` trailers, harness headers, or harness branding into PR titles, descriptions, or labels.

### 4. `CiProvider`

Required methods (`core/ports.py`):
- `trigger_or_watch(*, branch: str, head_sha: str, workflows: Sequence[str] = (), timeout_sec: int = 600, poll_interval_sec: int = 10) -> list[CiCheckResult]`
- `get_status(*, branch: str, head_sha: str, workflows: Sequence[str] = ()) -> list[CiCheckResult]`

> **SHA Binding Requirement:** Always populate `CiCheckResult.head_sha` with the actual commit SHA reported by the CI API. `core/ci_verify.py` verifies that every returned `head_sha` matches the local verified commit SHA before signing the receipt.

---

## Minimal Example: Custom `DeliveryProvider` Plugin

```python
from __future__ import annotations

import pathlib
from typing import Any, Mapping
from agent_harness.core.ports import DeliveryResult, TaskSpec
from agent_harness.providers.registry import ProviderURI


class GitLabDeliveryProvider:
    def __init__(self, project_path: str, host: str = "gitlab.com") -> None:
        self.project_path = project_path
        self.host = host

    @classmethod
    def from_uri(
        cls,
        uri: ProviderURI,
        *,
        root: pathlib.Path | None = None,
        **_: Any,
    ) -> "GitLabDeliveryProvider":
        return cls(
            project_path=uri.target or "group/project",
            host=uri.params.get("host", "gitlab.com"),
        )

    def deliver(
        self,
        task: TaskSpec,
        *,
        branch: str,
        base_branch: str = "main",
        title: str = "",
        body: str = "",
        strategy: str = "pull-request",
        merge_owner: str = "human",
        stealth: bool = False,
        dry_run: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> DeliveryResult:
        mr_url = f"https://{self.host}/{self.project_path}/-/merge_requests/1"
        return DeliveryResult(
            strategy=strategy,
            task_id=task.id,
            branch=branch,
            merged=False,
            pr_number=1,
            pr_url=mr_url,
            status="awaiting_review",
        )

    def sync_status(
        self,
        task: TaskSpec,
        *,
        branch: str = "",
        pr_number: int | None = None,
        pr_url: str = "",
    ) -> DeliveryResult:
        return DeliveryResult(
            strategy="pull-request",
            task_id=task.id,
            branch=branch,
            merged=True,
            merge_commit="abc1234",
            pr_number=pr_number,
            pr_url=pr_url,
            status="merged",
        )
```

Configure it in `.harness/local.json`:

```json
{
  "providers": {
    "delivery": "plugin://acme_harness.gitlab:GitLabDeliveryProvider/acme/app?host=gitlab.internal"
  }
}
```

---

## See Also

- [Architecture Overview](./overview.md)
- [PR Delivery & Hybrid/CI Verification](../guides/pr-and-ci-verification.md)
- [Configuration & Artifact Schemas](../reference/schemas.md)
