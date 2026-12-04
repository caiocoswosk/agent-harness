"""
Dependency Inversion Ports & Immutable Domain Models for Harness v2.

The harness core depends exclusively on the abstract Protocol interfaces
(`TaskBoardProvider`, `LeaseCoordinator`) and frozen domain value objects
defined here. Zero external dependencies — Python 3 stdlib only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Protocol, runtime_checkable


# ---------------------------------------------------------------------------
# Domain Exceptions
# ---------------------------------------------------------------------------


class HarnessError(Exception):
    """Base exception for harness domain and provider errors."""


class ProviderConfigError(HarnessError):
    """Raised when a provider URI, plugin, or adapter contract is invalid."""


class LeaseConflictError(HarnessError):
    """Raised when a task or resource lease cannot be acquired due to contention."""


class TaskNotFoundError(HarnessError):
    """Raised when a referenced task ID does not exist on the board."""


# ---------------------------------------------------------------------------
# Immutable Domain Models
# ---------------------------------------------------------------------------


class TaskStatus(str, Enum):
    """Canonical task lifecycle states across board and lease providers."""

    PENDING = "pending"
    RESERVED = "reserved"
    IN_PROGRESS = "in_progress"
    VERIFIED = "verified"
    MERGED = "merged"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"

    @property
    def is_terminal(self) -> bool:
        return self in (TaskStatus.MERGED, TaskStatus.DONE)

    @property
    def unlocks_dependents(self) -> bool:
        return self in (TaskStatus.MERGED, TaskStatus.DONE)

    @classmethod
    def coerce(cls, value: TaskStatus | str) -> TaskStatus:
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value).strip().lower())
        except ValueError as exc:
            raise ValueError(f"Unsupported TaskStatus: {value!r}") from exc


def _to_str_tuple(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, str):
        return (values,)
    return tuple(str(v) for v in values)


def _to_int_tuple(values: Any) -> tuple[int, ...]:
    if not values:
        return ()
    return tuple(int(v) for v in values)


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not raw:
        return MappingProxyType({})
    return MappingProxyType(dict(raw))


@dataclass(frozen=True)
class TaskSpec:
    """Immutable specification of a single harness task."""

    id: str
    title: str
    phase: str = ""
    kind: str = "feature"
    capability: str = "L3"
    depends_on: tuple[str, ...] = ()
    owned_paths: tuple[str, ...] = ()
    readonly_paths: tuple[str, ...] = ()
    exclusive_resources: tuple[str, ...] = ()
    verify_commands: tuple[str, ...] = ()
    dod: tuple[str, ...] = ()
    status: TaskStatus = TaskStatus.PENDING
    request: str = ""
    plan_doc: str = ""
    merge_commit: str | None = None
    body: str = ""
    max_iterations: int = 10
    timeout_sec: int = 900
    heartbeat_ttl_sec: int = 240
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "depends_on", _to_str_tuple(self.depends_on))
        object.__setattr__(self, "owned_paths", _to_str_tuple(self.owned_paths))
        object.__setattr__(self, "readonly_paths", _to_str_tuple(self.readonly_paths))
        object.__setattr__(self, "exclusive_resources", _to_str_tuple(self.exclusive_resources))
        object.__setattr__(self, "verify_commands", _to_str_tuple(self.verify_commands))
        object.__setattr__(self, "dod", _to_str_tuple(self.dod))
        object.__setattr__(self, "status", TaskStatus.coerce(self.status))
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "phase": self.phase,
            "kind": self.kind,
            "capability": self.capability,
            "depends_on": list(self.depends_on),
            "owned_paths": list(self.owned_paths),
            "readonly_paths": list(self.readonly_paths),
            "exclusive_resources": list(self.exclusive_resources),
            "verify_commands": list(self.verify_commands),
            "dod": list(self.dod),
            "status": self.status.value,
            "request": self.request,
            "plan_doc": self.plan_doc,
            "merge_commit": self.merge_commit,
            "body": self.body,
            "max_iterations": self.max_iterations,
            "timeout_sec": self.timeout_sec,
            "heartbeat_ttl_sec": self.heartbeat_ttl_sec,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TaskSpec:
        return cls(
            id=str(data["id"]),
            title=str(data["title"]),
            phase=str(data.get("phase", "")),
            kind=str(data.get("kind", "feature")),
            capability=str(data.get("capability", "L3")),
            depends_on=_to_str_tuple(data.get("depends_on")),
            owned_paths=_to_str_tuple(data.get("owned_paths")),
            readonly_paths=_to_str_tuple(data.get("readonly_paths")),
            exclusive_resources=_to_str_tuple(data.get("exclusive_resources")),
            verify_commands=_to_str_tuple(data.get("verify_commands")),
            dod=_to_str_tuple(data.get("dod")),
            status=TaskStatus.coerce(data.get("status", TaskStatus.PENDING)),
            request=str(data.get("request", "")),
            plan_doc=str(data.get("plan_doc", "")),
            merge_commit=data.get("merge_commit"),
            body=str(data.get("body", "")),
            max_iterations=int(data.get("max_iterations", 10)),
            timeout_sec=int(data.get("timeout_sec", 900)),
            heartbeat_ttl_sec=int(data.get("heartbeat_ttl_sec", 240)),
            metadata=data.get("metadata") or {},
        )


@dataclass(frozen=True)
class LeaseRecord:
    """Immutable snapshot of a task reservation, active lease, or terminal record."""

    task_id: str
    agent_id: str
    status: TaskStatus = TaskStatus.IN_PROGRESS
    attempt: int = 1
    runtime: str = "generic"
    claimed_at: str = ""
    last_heartbeat: str = ""
    expires_at: str = ""
    hard_deadline: str = ""
    branch: str | None = None
    worktree_path: str | None = None
    head_sha: str | None = None
    owned_paths: tuple[str, ...] = ()
    exclusive_resources: tuple[str, ...] = ()
    iterations: int = 0
    error_sigs: tuple[str, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", TaskStatus.coerce(self.status))
        object.__setattr__(self, "owned_paths", _to_str_tuple(self.owned_paths))
        object.__setattr__(self, "exclusive_resources", _to_str_tuple(self.exclusive_resources))
        object.__setattr__(self, "error_sigs", _to_str_tuple(self.error_sigs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "status": self.status.value,
            "attempt": self.attempt,
            "runtime": self.runtime,
            "claimed_at": self.claimed_at,
            "last_heartbeat": self.last_heartbeat,
            "expires_at": self.expires_at,
            "hard_deadline": self.hard_deadline,
            "branch": self.branch,
            "worktree_path": self.worktree_path,
            "head_sha": self.head_sha,
            "owned_paths": list(self.owned_paths),
            "exclusive_resources": list(self.exclusive_resources),
            "iterations": self.iterations,
            "error_sigs": list(self.error_sigs),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LeaseRecord:
        return cls(
            task_id=str(data["task_id"]),
            agent_id=str(data["agent_id"]),
            status=TaskStatus.coerce(data.get("status", TaskStatus.IN_PROGRESS)),
            attempt=int(data.get("attempt", 1)),
            runtime=str(data.get("runtime", "generic")),
            claimed_at=str(data.get("claimed_at", "")),
            last_heartbeat=str(data.get("last_heartbeat", "")),
            expires_at=str(data.get("expires_at", "")),
            hard_deadline=str(data.get("hard_deadline", "")),
            branch=data.get("branch"),
            worktree_path=data.get("worktree_path"),
            head_sha=data.get("head_sha"),
            owned_paths=_to_str_tuple(data.get("owned_paths")),
            exclusive_resources=_to_str_tuple(data.get("exclusive_resources")),
            iterations=int(data.get("iterations", 0)),
            error_sigs=_to_str_tuple(data.get("error_sigs")),
            note=str(data.get("note", "")),
        )


@dataclass(frozen=True)
class DispatchGrant:
    """Short-lived signed capability grant binding a dispatch decision to a live session."""

    grant_id: str
    task_id: str
    required_level: str
    resolved_class: str
    resolved_effort: str
    selector: str
    session_fingerprint: str
    issued_at: str
    expires_at: str
    allow_overcost: bool = False
    signature: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "task_id": self.task_id,
            "required_level": self.required_level,
            "resolved_class": self.resolved_class,
            "resolved_effort": self.resolved_effort,
            "selector": self.selector,
            "session_fingerprint": self.session_fingerprint,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "allow_overcost": self.allow_overcost,
            "signature": self.signature,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DispatchGrant:
        return cls(
            grant_id=str(data["grant_id"]),
            task_id=str(data["task_id"]),
            required_level=str(data["required_level"]),
            resolved_class=str(data["resolved_class"]),
            resolved_effort=str(data["resolved_effort"]),
            selector=str(data["selector"]),
            session_fingerprint=str(data["session_fingerprint"]),
            issued_at=str(data["issued_at"]),
            expires_at=str(data["expires_at"]),
            allow_overcost=bool(data.get("allow_overcost", False)),
            signature=str(data.get("signature", "")),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class VerificationReceipt:
    """Tree-bound HMAC-SHA256 proof produced by objective verification commands."""

    task_id: str
    agent_id: str
    attempt: int
    verified_at: str
    head_sha: str
    tree_sha: str
    commands: tuple[str, ...] = ()
    passed: bool = False
    exit_codes: tuple[int, ...] = ()
    worktree_path: str = ""
    hmac_sha256: str = ""
    summary: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "commands", _to_str_tuple(self.commands))
        object.__setattr__(self, "exit_codes", _to_int_tuple(self.exit_codes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "attempt": self.attempt,
            "verified_at": self.verified_at,
            "head_sha": self.head_sha,
            "tree_sha": self.tree_sha,
            "commands": list(self.commands),
            "passed": self.passed,
            "exit_codes": list(self.exit_codes),
            "worktree_path": self.worktree_path,
            "hmac_sha256": self.hmac_sha256,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerificationReceipt:
        return cls(
            task_id=str(data["task_id"]),
            agent_id=str(data["agent_id"]),
            attempt=int(data["attempt"]),
            verified_at=str(data["verified_at"]),
            head_sha=str(data["head_sha"]),
            tree_sha=str(data["tree_sha"]),
            commands=_to_str_tuple(data.get("commands")),
            passed=bool(data.get("passed", False)),
            exit_codes=_to_int_tuple(data.get("exit_codes")),
            worktree_path=str(data.get("worktree_path", "")),
            hmac_sha256=str(data.get("hmac_sha256", "")),
            summary=str(data.get("summary", "")),
        )


@dataclass(frozen=True)
class AuditFinding:
    """Single structured finding emitted by harness security and git history audit."""

    code: str
    severity: str
    message: str
    commit_sha: str | None = None
    task_id: str | None = None
    paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "paths", _to_str_tuple(self.paths))

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "commit_sha": self.commit_sha,
            "task_id": self.task_id,
            "paths": list(self.paths),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuditFinding:
        return cls(
            code=str(data["code"]),
            severity=str(data["severity"]),
            message=str(data["message"]),
            commit_sha=data.get("commit_sha"),
            task_id=data.get("task_id"),
            paths=_to_str_tuple(data.get("paths")),
        )


# ---------------------------------------------------------------------------
# Abstract Dependency Inversion Ports (Protocols)
# ---------------------------------------------------------------------------


@runtime_checkable
class TaskBoardProvider(Protocol):
    """Port for reading and persisting task definitions (Markdown, GitHub, Linear, Notion)."""

    def list_tasks(self) -> list[TaskSpec]:
        """Return all registered tasks in deterministic order."""
        ...

    def get_task(self, task_id: str) -> TaskSpec | None:
        """Return a single task by ID, or None if it does not exist."""
        ...

    def save_task(self, task: TaskSpec) -> TaskSpec:
        """Atomically create or update a task definition and return the stored spec."""
        ...

    def delete_task(self, task_id: str) -> bool:
        """Delete a task by ID. Returns True if removed, False if not found."""
        ...

    def update_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        merge_commit: str | None = None,
    ) -> TaskSpec:
        """Update a task's status (and optional merge commit SHA) atomically."""
        ...


@runtime_checkable
class LeaseCoordinator(Protocol):
    """Port for distributed or local task locking, heartbeats, and merge-state tracking."""

    def list_leases(self) -> list[LeaseRecord]:
        """Return all currently tracked leases (reserved, in_progress, verified, etc.)."""
        ...

    def get_lease(self, task_id: str) -> LeaseRecord | None:
        """Return the current lease record for a task, or None if unleased."""
        ...

    def reserve(
        self,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 120,
        owned_paths: tuple[str, ...] = (),
        exclusive_resources: tuple[str, ...] = (),
        runtime: str = "generic",
    ) -> LeaseRecord:
        """Pre-reserve a task slot during wave dispatch to prevent double-spawning."""
        ...

    def claim(
        self,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 240,
        timeout_sec: int = 900,
        owned_paths: tuple[str, ...] = (),
        exclusive_resources: tuple[str, ...] = (),
        runtime: str = "generic",
        attempt: int = 1,
    ) -> LeaseRecord:
        """Atomically acquire an exclusive execution lease for a task."""
        ...

    def heartbeat(
        self,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 240,
        increment_iteration: bool = False,
        error_sig: str | None = None,
        note: str = "",
    ) -> LeaseRecord:
        """Renew lease TTL and optionally record an iteration or error signature."""
        ...

    def mark_verified(
        self,
        task_id: str,
        agent_id: str,
        receipt: VerificationReceipt,
    ) -> LeaseRecord:
        """Mark a claimed task as verified with its signed VerificationReceipt."""
        ...

    def mark_merged(
        self,
        task_id: str,
        merge_commit: str,
        *,
        receipt: VerificationReceipt | None = None,
    ) -> LeaseRecord:
        """Record that a verified task has landed on the target branch."""
        ...

    def release(
        self,
        task_id: str,
        agent_id: str,
        *,
        status: TaskStatus = TaskStatus.FAILED,
        reason: str = "",
        preserve_work: bool = True,
    ) -> None:
        """Release an active lease on failure or cancellation, optionally preserving work."""
        ...

    def reap_stale(self, now_iso: str | None = None) -> list[LeaseRecord]:
        """Reclaim expired reservations or leases and return the reaped records."""
        ...

    def is_merged(self, task_id: str) -> bool:
        """Return True iff the task has landed as merged on the authoritative branch."""
        ...
