"""
Declarative Mutable Workflow Engine (v2), Versioned Store & Optional Level 1 WorkItem State Machine.

Provides:
  - Canonical `workflow.json` v2 frozen models (`WorkflowGate`, `ScopeGuard`, `WorkflowStage`,
    `WorkflowDefinition`, `WorkItem`, `StageTransitionResult`, `ScopeCheckResult`).
  - DAG and transition validator (`validate_workflow`, `assert_valid_workflow`).
  - `WorkflowStore`: versioned persistence at `<harness_home>/workflows/<id>.json` with
    immutable history snapshots `<harness_home>/workflows/history/<id>.v<N>.json`.
  - Optional Level 1 `WorkItemStore` & execution engine (`<state_dir>/items/<ITEM_ID>.json`):
      * `start_item`, `advance_item`, `approve_item` (`chat_or_cli` vs `cli_only`), `reject_item`
      * `check_scope_guard` (`forbid_categories` + `watched_paths` via `core.glob_match`)
      * `reclassify_item` (switches workflow, preserves context, inserts missing earlier stages)
      * `migrate_items_to_version` (Strategy A `grandfather` vs Strategy B `migrate` with `stage_map`)
  - `classify_request`: deterministic lightweight request-to-workflow classifier.
  - `build_stage_guide`: structured dynamic brief for AI agents and CLI callers.

Zero external dependencies — Python 3.10+ stdlib only.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
import re
import subprocess
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from .artifacts import (
    ArtifactError,
    build_template_vars,
    interpolate_template,
    parse_artifact_ref,
    record_attestation,
    resolve_artifact_ref,
    snapshot_file_hashes,
    verify_artifact_gate,
)
from .glob_match import atomic_write_json, normalize_pattern, path_matches_any
from .ports import ArtifactAttestation, HarnessError

WORKFLOW_SCHEMA_VERSION = 2
WORK_ITEM_SCHEMA_VERSION = 1

VALID_ACTORS: tuple[str, ...] = ("orchestrator", "worker", "human", "ci")
VALID_STAGE_MODES: tuple[str, ...] = ("interactive", "isolated_worktree", "readonly", "automated")
VALID_GATE_TYPES: tuple[str, ...] = (
    "plan_exists",
    "artifact_exists",
    "artifact_modified",
    "artifact_attested",
    "human_approval",
    "command",
    "tasks_registered_and_valid",
    "all_tasks_delivered",
    "receipt_valid",
    "ci_passed",
    "pr_merged",
)
VALID_APPROVAL_MODES: tuple[str, ...] = ("chat_or_cli", "cli_only")
VALID_APPROVAL_CHANNELS: tuple[str, ...] = ("cli", "chat")
VALID_MIGRATION_POLICIES: tuple[str, ...] = ("grandfather", "migrate")
VALID_STAGE_STATUSES: tuple[str, ...] = (
    "pending",
    "active",
    "done",
    "blocked",
    "skipped",
    "grandfathered_skipped",
)
TERMINAL_STAGE_IDS: frozenset[str] = frozenset({"done", "completed"})

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "with",
        "without",
    }
)
_SYNONYM_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    ("bugfix", frozenset({"bug", "bugfix", "fix", "hotfix", "crash", "error", "broken", "regression", "patch", "defect"})),
    ("feature", frozenset({"feature", "new", "add", "build", "redesign", "ux", "ui", "prototype", "checkout", "product"})),
    ("refactor", frozenset({"refactor", "cleanup", "cleanup", "restructure", "techdebt", "debt", "simplify"})),
    ("research", frozenset({"research", "thesis", "tcc", "paper", "chapter", "experiment", "benchmark", "hypothesis", "study"})),
    ("docs", frozenset({"doc", "docs", "documentation", "readme", "guide", "adr"})),
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WorkflowError(HarnessError):
    """Base error for workflow definitions, storage, and item transitions."""


class WorkflowValidationError(WorkflowError, ValueError):
    """Raised when a workflow definition or migration mapping is structurally invalid."""


class WorkflowNotFoundError(WorkflowError):
    """Raised when a referenced workflow (or version) does not exist."""


class WorkItemNotFoundError(WorkflowError):
    """Raised when a referenced Level 1 work item does not exist."""


class GateFailedError(WorkflowError):
    """Raised when a stage gate fails and `raise_on_failure=True` is requested."""

    def __init__(self, message: str, failed_gates: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(message)
        self.failed_gates = tuple(dict(g) for g in failed_gates)


class ApprovalModeError(WorkflowError):
    """Raised when an approval channel violates the configured approval mode (e.g. `cli_only`)."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _utcnow_iso() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _to_str_tuple(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, str):
        return (values,)
    return tuple(str(v) for v in values)


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not raw:
        return MappingProxyType({})
    if isinstance(raw, MappingProxyType):
        return raw
    return MappingProxyType(dict(raw))


def _unfreeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_value(v) for v in value]
    return value


def _freeze_history(entries: Iterable[Mapping[str, Any]] | None) -> tuple[Mapping[str, Any], ...]:
    if not entries:
        return ()
    return tuple(_freeze_mapping(e) for e in entries)


def _freeze_nested_mappings(raw: Mapping[str, Mapping[str, Any]] | None) -> Mapping[str, Mapping[str, Any]]:
    if not raw:
        return MappingProxyType({})
    return MappingProxyType({str(k): _freeze_mapping(v) for k, v in raw.items()})


# ---------------------------------------------------------------------------
# Canonical Frozen Models (`workflow.json` v2 & `WorkItem`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowGate:
    """Objective verification gate required before a workflow stage may advance."""

    type: str
    path: str = ""
    uri: str = ""
    prompt: str = ""
    command: str = ""
    require_human_approval: bool = False
    mode: str = ""
    params: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "type", str(self.type).strip())
        object.__setattr__(self, "path", str(self.path).strip())
        object.__setattr__(self, "uri", str(self.uri).strip())
        object.__setattr__(self, "prompt", str(self.prompt).strip())
        object.__setattr__(self, "command", str(self.command).strip())
        object.__setattr__(self, "mode", str(self.mode).strip())
        object.__setattr__(self, "params", _freeze_mapping(self.params))

    @property
    def artifact_uri(self) -> str:
        return self.uri or self.path

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": self.type}
        if self.uri:
            payload["uri"] = self.uri
        elif self.path:
            payload["path"] = self.path
        if self.prompt:
            payload["prompt"] = self.prompt
        if self.command:
            payload["command"] = self.command
        if self.require_human_approval:
            payload["require_human_approval"] = True
        if self.mode:
            payload["mode"] = self.mode
        if self.params:
            payload["params"] = _unfreeze_value(self.params)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowGate:
        return cls(
            type=str(data["type"]),
            path=str(data.get("path", "")),
            uri=str(data.get("uri", "")),
            prompt=str(data.get("prompt", "")),
            command=str(data.get("command", "")),
            require_human_approval=bool(data.get("require_human_approval", False)),
            mode=str(data.get("mode", "")),
            params=data.get("params") or {},
        )


@dataclass(frozen=True)
class ScopeGuard:
    """Declarative boundary guarding a workflow against out-of-scope expansion."""

    description: str = ""
    forbid_categories: tuple[str, ...] = ()
    watched_paths: tuple[str, ...] = ()
    promote_to: str = ""
    policy: str = "recommend_or_announce"

    def __post_init__(self) -> None:
        object.__setattr__(self, "description", str(self.description).strip())
        object.__setattr__(self, "forbid_categories", _to_str_tuple(self.forbid_categories))
        object.__setattr__(self, "watched_paths", _to_str_tuple(self.watched_paths))
        object.__setattr__(self, "promote_to", str(self.promote_to).strip())
        object.__setattr__(self, "policy", str(self.policy or "recommend_or_announce").strip())

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.description:
            payload["description"] = self.description
        if self.forbid_categories:
            payload["forbid_categories"] = list(self.forbid_categories)
        if self.watched_paths:
            payload["watched_paths"] = list(self.watched_paths)
        if self.promote_to:
            payload["promote_to"] = self.promote_to
        if self.policy:
            payload["policy"] = self.policy
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ScopeGuard:
        return cls(
            description=str(data.get("description", "")),
            forbid_categories=_to_str_tuple(data.get("forbid_categories")),
            watched_paths=_to_str_tuple(data.get("watched_paths")),
            promote_to=str(data.get("promote_to", "")),
            policy=str(data.get("policy", "recommend_or_announce")),
        )


@dataclass(frozen=True)
class WorkflowStage:
    """Single declarative stage inside a `WorkflowDefinition`."""

    id: str
    name: str
    actor: str = "orchestrator"
    mode: str = "interactive"
    capability: str = ""
    required_artifacts: tuple[str, ...] = ()
    gates: tuple[WorkflowGate, ...] = ()
    next: str = ""
    on_reject: str = ""
    optional: bool = False
    skippable: bool = False
    verification: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    delivery: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    description: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", str(self.id).strip())
        object.__setattr__(self, "name", str(self.name).strip())
        object.__setattr__(self, "actor", str(self.actor or "orchestrator").strip())
        object.__setattr__(self, "mode", str(self.mode or "interactive").strip())
        object.__setattr__(self, "capability", str(self.capability).strip())
        object.__setattr__(self, "required_artifacts", _to_str_tuple(self.required_artifacts))
        coerced_gates = tuple(
            g if isinstance(g, WorkflowGate) else WorkflowGate.from_dict(g)
            for g in (self.gates or ())
        )
        object.__setattr__(self, "gates", coerced_gates)
        object.__setattr__(self, "next", str(self.next).strip())
        object.__setattr__(self, "on_reject", str(self.on_reject).strip())
        object.__setattr__(self, "verification", _freeze_mapping(self.verification))
        object.__setattr__(self, "delivery", _freeze_mapping(self.delivery))
        object.__setattr__(self, "description", str(self.description).strip())
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    @property
    def is_skippable(self) -> bool:
        return bool(self.optional or self.skippable)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "actor": self.actor,
        }
        if self.mode and self.mode != "interactive":
            payload["mode"] = self.mode
        if self.capability:
            payload["capability"] = self.capability
        if self.description:
            payload["description"] = self.description
        if self.required_artifacts:
            payload["required_artifacts"] = list(self.required_artifacts)
        if self.gates:
            payload["gates"] = [g.to_dict() for g in self.gates]
        if self.verification:
            payload["verification"] = _unfreeze_value(self.verification)
        if self.delivery:
            payload["delivery"] = _unfreeze_value(self.delivery)
        if self.optional:
            payload["optional"] = True
        if self.skippable:
            payload["skippable"] = True
        if self.on_reject:
            payload["on_reject"] = self.on_reject
        if self.next:
            payload["next"] = self.next
        if self.metadata:
            payload["metadata"] = _unfreeze_value(self.metadata)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowStage:
        next_target = data.get("next")
        if next_target is None:
            next_target = data.get("on_pass", "")
        reject_target = data.get("on_reject")
        if reject_target is None:
            reject_target = data.get("on_fail", "")
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            actor=str(data.get("actor", "orchestrator")),
            mode=str(data.get("mode", "interactive")),
            capability=str(data.get("capability", "")),
            required_artifacts=_to_str_tuple(data.get("required_artifacts")),
            gates=tuple(
                g if isinstance(g, WorkflowGate) else WorkflowGate.from_dict(g)
                for g in (data.get("gates") or ())
            ),
            next=str(next_target or ""),
            on_reject=str(reject_target or ""),
            optional=bool(data.get("optional", False)),
            skippable=bool(data.get("skippable", False)),
            verification=data.get("verification") or {},
            delivery=data.get("delivery") or {},
            description=str(data.get("description", "")),
            metadata=data.get("metadata") or {},
        )


@dataclass(frozen=True)
class WorkflowDefinition:
    """Canonical versioned `workflow.json` v2 definition."""

    workflow_id: str
    version: int = 1
    description: str = ""
    applies_to: tuple[str, ...] = ()
    stages: tuple[WorkflowStage, ...] = ()
    scope_guard: ScopeGuard | None = None
    schema_version: int = WORKFLOW_SCHEMA_VERSION
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "workflow_id", str(self.workflow_id).strip())
        object.__setattr__(self, "version", int(self.version))
        object.__setattr__(self, "description", str(self.description).strip())
        object.__setattr__(self, "applies_to", _to_str_tuple(self.applies_to))
        coerced_stages = tuple(
            s if isinstance(s, WorkflowStage) else WorkflowStage.from_dict(s)
            for s in (self.stages or ())
        )
        object.__setattr__(self, "stages", coerced_stages)
        if isinstance(self.scope_guard, Mapping):
            object.__setattr__(self, "scope_guard", ScopeGuard.from_dict(self.scope_guard))
        object.__setattr__(self, "schema_version", int(self.schema_version))
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    def stage_ids(self) -> tuple[str, ...]:
        return tuple(s.id for s in self.stages)

    def get_stage(self, stage_id: str) -> WorkflowStage | None:
        for stage in self.stages:
            if stage.id == stage_id:
                return stage
        return None

    def stage_index(self, stage_id: str) -> int:
        for idx, stage in enumerate(self.stages):
            if stage.id == stage_id:
                return idx
        return -1

    def first_stage(self) -> WorkflowStage:
        if not self.stages:
            raise WorkflowValidationError(f"Workflow '{self.workflow_id}' has no stages.")
        return self.stages[0]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "workflow_id": self.workflow_id,
            "version": self.version,
            "description": self.description,
            "applies_to": list(self.applies_to),
        }
        if self.scope_guard is not None:
            payload["scope_guard"] = self.scope_guard.to_dict()
        payload["stages"] = [s.to_dict() for s in self.stages]
        if self.metadata:
            payload["metadata"] = _unfreeze_value(self.metadata)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowDefinition:
        raw_sg = data.get("scope_guard")
        sg: ScopeGuard | None = None
        if isinstance(raw_sg, ScopeGuard):
            sg = raw_sg
        elif isinstance(raw_sg, Mapping) and raw_sg:
            sg = ScopeGuard.from_dict(raw_sg)
        return cls(
            workflow_id=str(data["workflow_id"]),
            version=int(data.get("version", 1)),
            description=str(data.get("description", "")),
            applies_to=_to_str_tuple(data.get("applies_to")),
            stages=tuple(
                s if isinstance(s, WorkflowStage) else WorkflowStage.from_dict(s)
                for s in (data.get("stages") or ())
            ),
            scope_guard=sg,
            schema_version=int(data.get("schema_version", WORKFLOW_SCHEMA_VERSION)),
            metadata=data.get("metadata") or {},
        )


@dataclass(frozen=True)
class WorkItem:
    """Immutable state snapshot of an optional Level 1 tracked initiative/work item."""

    item_id: str
    title: str
    workflow_id: str
    workflow_version: int
    current_stage: str
    status: str = "active"
    request: str = ""
    created_at: str = ""
    updated_at: str = ""
    stage_statuses: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    completed_stages: tuple[str, ...] = ()
    skipped_stages: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    attestations: tuple[ArtifactAttestation, ...] = ()
    approvals: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    baseline_hashes: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    history: tuple[Mapping[str, Any], ...] = ()
    task_ids: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: int = WORK_ITEM_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", str(self.item_id).strip())
        object.__setattr__(self, "title", str(self.title).strip())
        object.__setattr__(self, "workflow_id", str(self.workflow_id).strip())
        object.__setattr__(self, "workflow_version", int(self.workflow_version))
        object.__setattr__(self, "current_stage", str(self.current_stage).strip())
        object.__setattr__(self, "status", str(self.status or "active").strip())
        object.__setattr__(self, "stage_statuses", _freeze_mapping(self.stage_statuses))
        object.__setattr__(self, "completed_stages", _to_str_tuple(self.completed_stages))
        object.__setattr__(self, "skipped_stages", _freeze_mapping(self.skipped_stages))
        coerced_att = tuple(
            a if isinstance(a, ArtifactAttestation) else ArtifactAttestation.from_dict(a)
            for a in (self.attestations or ())
        )
        object.__setattr__(self, "attestations", coerced_att)
        object.__setattr__(self, "approvals", _freeze_nested_mappings(self.approvals))
        object.__setattr__(self, "baseline_hashes", _freeze_mapping(self.baseline_hashes))
        object.__setattr__(self, "history", _freeze_history(self.history))
        object.__setattr__(self, "task_ids", _to_str_tuple(self.task_ids))
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))
        object.__setattr__(self, "schema_version", int(self.schema_version))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "item_id": self.item_id,
            "title": self.title,
            "workflow_id": self.workflow_id,
            "workflow_version": self.workflow_version,
            "current_stage": self.current_stage,
            "status": self.status,
            "request": self.request,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "stage_statuses": _unfreeze_value(self.stage_statuses),
            "completed_stages": list(self.completed_stages),
            "skipped_stages": _unfreeze_value(self.skipped_stages),
            "attestations": [a.to_dict() for a in self.attestations],
            "approvals": _unfreeze_value(self.approvals),
            "baseline_hashes": _unfreeze_value(self.baseline_hashes),
            "history": [_unfreeze_value(h) for h in self.history],
            "task_ids": list(self.task_ids),
            "metadata": _unfreeze_value(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkItem:
        return cls(
            item_id=str(data["item_id"]),
            title=str(data["title"]),
            workflow_id=str(data["workflow_id"]),
            workflow_version=int(data.get("workflow_version", 1)),
            current_stage=str(data["current_stage"]),
            status=str(data.get("status", "active")),
            request=str(data.get("request", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            stage_statuses=data.get("stage_statuses") or {},
            completed_stages=_to_str_tuple(data.get("completed_stages")),
            skipped_stages=data.get("skipped_stages") or {},
            attestations=tuple(
                a if isinstance(a, ArtifactAttestation) else ArtifactAttestation.from_dict(a)
                for a in (data.get("attestations") or ())
            ),
            approvals=data.get("approvals") or {},
            baseline_hashes=data.get("baseline_hashes") or {},
            history=tuple(data.get("history") or ()),
            task_ids=_to_str_tuple(data.get("task_ids")),
            metadata=data.get("metadata") or {},
            schema_version=int(data.get("schema_version", WORK_ITEM_SCHEMA_VERSION)),
        )


@dataclass(frozen=True)
class StageTransitionResult:
    """Structured result of advancing, rejecting, skipping, or reclassifying a `WorkItem`."""

    item: WorkItem
    advanced: bool
    from_stage: str
    to_stage: str
    gate_results: tuple[Mapping[str, Any], ...] = ()
    skipped: bool = False
    message: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "gate_results", _freeze_history(self.gate_results))

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item.item_id,
            "workflow_id": self.item.workflow_id,
            "workflow_version": self.item.workflow_version,
            "status": self.item.status,
            "advanced": self.advanced,
            "from_stage": self.from_stage,
            "to_stage": self.to_stage,
            "skipped": self.skipped,
            "message": self.message,
            "gate_results": [_unfreeze_value(g) for g in self.gate_results],
        }


@dataclass(frozen=True)
class ScopeCheckResult:
    """Structured result of evaluating a workflow's `ScopeGuard`."""

    in_scope: bool
    workflow_id: str
    promote_to: str = ""
    policy: str = "recommend_or_announce"
    violated_categories: tuple[str, ...] = ()
    matched_watched_paths: tuple[str, ...] = ()
    message: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "violated_categories", _to_str_tuple(self.violated_categories))
        object.__setattr__(self, "matched_watched_paths", _to_str_tuple(self.matched_watched_paths))

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_scope": self.in_scope,
            "workflow_id": self.workflow_id,
            "promote_to": self.promote_to,
            "policy": self.policy,
            "violated_categories": list(self.violated_categories),
            "matched_watched_paths": list(self.matched_watched_paths),
            "message": self.message,
        }


# ---------------------------------------------------------------------------
# DAG & Transition Validation
# ---------------------------------------------------------------------------


def validate_workflow(workflow: WorkflowDefinition) -> list[str]:
    """Validate a `WorkflowDefinition` structure, gates, transitions, and forward DAG."""
    errors: list[str] = []

    if not workflow.workflow_id or not _SAFE_ID_RE.match(workflow.workflow_id):
        errors.append(
            f"Invalid workflow_id {workflow.workflow_id!r}: must match {_SAFE_ID_RE.pattern}."
        )
    if workflow.version < 1:
        errors.append(f"Workflow version must be >= 1, got {workflow.version}.")
    if not workflow.stages:
        errors.append("Workflow must declare at least one stage.")
        return errors

    seen_ids: set[str] = set()
    for idx, stage in enumerate(workflow.stages):
        if not stage.id or not _SAFE_ID_RE.match(stage.id):
            errors.append(f"Stage[{idx}] has invalid id {stage.id!r}.")
        elif stage.id in TERMINAL_STAGE_IDS:
            errors.append(f"Stage id {stage.id!r} is reserved for terminal states.")
        elif stage.id in seen_ids:
            errors.append(f"Duplicate stage id {stage.id!r}.")
        seen_ids.add(stage.id)

        if stage.actor not in VALID_ACTORS:
            errors.append(
                f"Stage {stage.id!r} has unsupported actor {stage.actor!r} "
                f"(expected one of {VALID_ACTORS})."
            )
        if stage.mode not in VALID_STAGE_MODES:
            errors.append(
                f"Stage {stage.id!r} has unsupported mode {stage.mode!r} "
                f"(expected one of {VALID_STAGE_MODES})."
            )

        for art in stage.required_artifacts:
            try:
                parse_artifact_ref(art)
            except ArtifactError as exc:
                errors.append(f"Stage {stage.id!r} has invalid required_artifact {art!r}: {exc}")

        for g_idx, gate in enumerate(stage.gates):
            if gate.type not in VALID_GATE_TYPES:
                errors.append(
                    f"Stage {stage.id!r} gate[{g_idx}] has unsupported type {gate.type!r}."
                )
            if gate.type in ("artifact_exists", "artifact_modified", "artifact_attested"):
                if not gate.artifact_uri:
                    errors.append(
                        f"Stage {stage.id!r} gate[{g_idx}] ({gate.type}) requires 'path' or 'uri'."
                    )
                else:
                    try:
                        parse_artifact_ref(gate.artifact_uri)
                    except ArtifactError as exc:
                        errors.append(
                            f"Stage {stage.id!r} gate[{g_idx}] has invalid artifact URI "
                            f"{gate.artifact_uri!r}: {exc}"
                        )
            elif gate.type == "plan_exists" and gate.artifact_uri:
                try:
                    parse_artifact_ref(gate.artifact_uri)
                except ArtifactError as exc:
                    errors.append(
                        f"Stage {stage.id!r} gate[{g_idx}] has invalid plan URI "
                        f"{gate.artifact_uri!r}: {exc}"
                    )
            elif gate.type == "command" and not gate.command:
                errors.append(f"Stage {stage.id!r} gate[{g_idx}] (command) requires 'command'.")
            elif gate.type == "human_approval" and gate.mode and gate.mode not in VALID_APPROVAL_MODES:
                errors.append(
                    f"Stage {stage.id!r} gate[{g_idx}] has invalid approval mode {gate.mode!r}."
                )

    # Validate transition targets
    stage_map = {s.id: s for s in workflow.stages}
    for stage in workflow.stages:
        if stage.next and stage.next not in TERMINAL_STAGE_IDS:
            if stage.next == stage.id:
                errors.append(f"Stage {stage.id!r} cannot transition to itself via 'next'.")
            elif stage.next not in stage_map:
                errors.append(
                    f"Stage {stage.id!r} references unknown 'next' stage {stage.next!r}."
                )
        if stage.on_reject:
            if stage.on_reject == stage.id:
                errors.append(f"Stage {stage.id!r} cannot transition to itself via 'on_reject'.")
            elif stage.on_reject not in stage_map:
                errors.append(
                    f"Stage {stage.id!r} references unknown 'on_reject' stage {stage.on_reject!r}."
                )

    if errors:
        return errors

    # Validate forward `next` DAG has no cycles
    for start in workflow.stages:
        visited: set[str] = set()
        cur: str | None = start.id
        while cur and cur not in TERMINAL_STAGE_IDS:
            if cur in visited:
                errors.append(f"Forward 'next' transition cycle detected involving stage {cur!r}.")
                break
            visited.add(cur)
            cur = stage_map[cur].next or None

    # Validate reachability from first stage (via next and on_reject)
    reachable: set[str] = set()
    stack = [workflow.stages[0].id]
    while stack:
        sid = stack.pop()
        if sid in reachable or sid not in stage_map:
            continue
        reachable.add(sid)
        st = stage_map[sid]
        if st.next and st.next not in TERMINAL_STAGE_IDS:
            stack.append(st.next)
        if st.on_reject:
            stack.append(st.on_reject)

    unreachable = [s.id for s in workflow.stages if s.id not in reachable]
    if unreachable:
        errors.append(
            f"Unreachable stage(s) from entry stage {workflow.stages[0].id!r}: {unreachable}."
        )

    return errors


def assert_valid_workflow(workflow: WorkflowDefinition) -> None:
    """Raise `WorkflowValidationError` if `workflow` fails structural or DAG validation."""
    errs = validate_workflow(workflow)
    if errs:
        raise WorkflowValidationError(
            f"Invalid workflow '{workflow.workflow_id}': " + "; ".join(errs)
        )


# ---------------------------------------------------------------------------
# Versioned WorkflowStore (with Immutable History Snapshots)
# ---------------------------------------------------------------------------


class WorkflowStore:
    """
    Stores declarative workflows under `<harness_home>/workflows/<id>.json`
    with immutable version snapshots at `<harness_home>/workflows/history/<id>.v<N>.json`.
    """

    def __init__(self, workflows_dir: pathlib.Path | str) -> None:
        self.workflows_dir = pathlib.Path(workflows_dir).expanduser().resolve()
        self.history_dir = self.workflows_dir / "history"

    @classmethod
    def from_layout(cls, layout: Any) -> WorkflowStore:
        return cls(layout.workflows_dir)

    def workflow_path(self, workflow_id: str) -> pathlib.Path:
        return self.workflows_dir / f"{workflow_id}.json"

    def history_path(self, workflow_id: str, version: int) -> pathlib.Path:
        return self.history_dir / f"{workflow_id}.v{int(version)}.json"

    def _read_workflow_file(self, path: pathlib.Path) -> WorkflowDefinition | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowValidationError(f"Corrupt workflow file {path}: {exc}") from exc
        if not isinstance(data, Mapping):
            raise WorkflowValidationError(f"Workflow file {path} must contain a JSON object.")
        return WorkflowDefinition.from_dict(data)

    def list_workflows(self) -> list[WorkflowDefinition]:
        """Return all active workflow definitions sorted by `workflow_id`."""
        if not self.workflows_dir.is_dir():
            return []
        workflows: list[WorkflowDefinition] = []
        for path in sorted(self.workflows_dir.glob("*.json")):
            wf = self._read_workflow_file(path)
            if wf is not None:
                workflows.append(wf)
        workflows.sort(key=lambda w: w.workflow_id)
        return workflows

    def list_versions(self, workflow_id: str) -> list[int]:
        """Return sorted version numbers available for `workflow_id`."""
        versions: set[int] = set()
        active = self._read_workflow_file(self.workflow_path(workflow_id))
        if active is not None:
            versions.add(active.version)
        if self.history_dir.is_dir():
            prefix = f"{workflow_id}.v"
            for path in self.history_dir.glob(f"{workflow_id}.v*.json"):
                stem = path.stem  # e.g. feature.v2
                if stem.startswith(prefix):
                    ver_str = stem[len(prefix) :]
                    if ver_str.isdigit():
                        versions.add(int(ver_str))
        return sorted(versions)

    def get_workflow(
        self,
        workflow_id: str,
        *,
        version: int | None = None,
    ) -> WorkflowDefinition | None:
        """Load the active workflow or a specific immutable historical version."""
        if version is not None:
            snap = self._read_workflow_file(self.history_path(workflow_id, version))
            if snap is not None:
                return snap
            active = self._read_workflow_file(self.workflow_path(workflow_id))
            if active is not None and active.version == int(version):
                return active
            return None
        return self._read_workflow_file(self.workflow_path(workflow_id))

    def require_workflow(
        self,
        workflow_id: str,
        *,
        version: int | None = None,
    ) -> WorkflowDefinition:
        wf = self.get_workflow(workflow_id, version=version)
        if wf is None:
            suffix = f" (version {version})" if version is not None else ""
            raise WorkflowNotFoundError(f"Workflow {workflow_id!r}{suffix} not found.")
        return wf

    def save_workflow(
        self,
        workflow: WorkflowDefinition,
        *,
        write_snapshot: bool = True,
    ) -> WorkflowDefinition:
        """Validate and atomically persist a workflow definition and its immutable snapshot."""
        assert_valid_workflow(workflow)
        payload = workflow.to_dict()
        snap_path = self.history_path(workflow.workflow_id, workflow.version)

        if write_snapshot:
            if snap_path.is_file():
                existing = self._read_workflow_file(snap_path)
                if existing is not None and existing.to_dict() != payload:
                    raise WorkflowValidationError(
                        f"Immutable workflow snapshot {snap_path.name} already exists with "
                        "different content; bump version via edit_workflow() instead."
                    )
            else:
                atomic_write_json(snap_path, payload)

        atomic_write_json(self.workflow_path(workflow.workflow_id), payload)
        return workflow

    def add_workflow(
        self,
        workflow: WorkflowDefinition,
        *,
        overwrite: bool = False,
    ) -> WorkflowDefinition:
        """Register a new workflow definition (rejects duplicates unless `overwrite=True`)."""
        if not overwrite and self.workflow_path(workflow.workflow_id).is_file():
            raise WorkflowError(
                f"Workflow {workflow.workflow_id!r} already exists; use edit_workflow() to evolve it."
            )
        return self.save_workflow(workflow, write_snapshot=True)

    def edit_workflow(
        self,
        workflow_id: str,
        *,
        updater: Callable[[WorkflowDefinition], WorkflowDefinition] | None = None,
        new_definition: WorkflowDefinition | None = None,
        description: str | None = None,
        applies_to: Sequence[str] | None = None,
        scope_guard: ScopeGuard | None = None,
        add_stage: WorkflowStage | Mapping[str, Any] | None = None,
        after_stage: str | None = None,
        before_stage: str | None = None,
        remove_stage: str | None = None,
        set_delivery: tuple[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
        set_verification: tuple[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> WorkflowDefinition:
        """
        Evolve an existing workflow definition, auto-bumping `version` (`vN -> vN+1`)
        and preserving immutable version snapshots in `history/`.
        """
        current = self.require_workflow(workflow_id)

        # Ensure current version is snapshotted before evolving.
        cur_snap = self.history_path(current.workflow_id, current.version)
        if not cur_snap.is_file():
            atomic_write_json(cur_snap, current.to_dict())

        updated = current
        if new_definition is not None:
            updated = replace(new_definition, workflow_id=current.workflow_id)
        if updater is not None:
            updated = replace(updater(updated), workflow_id=current.workflow_id)

        if description is not None:
            updated = replace(updated, description=description)
        if applies_to is not None:
            updated = replace(updated, applies_to=tuple(applies_to))
        if scope_guard is not None:
            updated = replace(updated, scope_guard=scope_guard)

        if add_stage is not None:
            stage_obj = (
                add_stage
                if isinstance(add_stage, WorkflowStage)
                else WorkflowStage.from_dict(add_stage)
            )
            stages = list(updated.stages)
            if after_stage and before_stage:
                raise WorkflowValidationError("Specify only one of after_stage or before_stage.")
            if after_stage:
                idx = updated.stage_index(after_stage)
                if idx < 0:
                    raise WorkflowValidationError(f"Unknown after_stage {after_stage!r}.")
                prev_stage = stages[idx]
                old_next = prev_stage.next or "done"
                new_stage = stage_obj if stage_obj.next else replace(stage_obj, next=old_next)
                stages[idx] = replace(prev_stage, next=new_stage.id)
                stages.insert(idx + 1, new_stage)
            elif before_stage:
                idx = updated.stage_index(before_stage)
                if idx < 0:
                    raise WorkflowValidationError(f"Unknown before_stage {before_stage!r}.")
                new_stage = stage_obj if stage_obj.next else replace(stage_obj, next=before_stage)
                stages = [
                    replace(s, next=new_stage.id) if s.next == before_stage else s
                    for s in stages
                ]
                stages.insert(idx, new_stage)
            else:
                # Append before terminal
                if stages:
                    last = stages[-1]
                    old_next = last.next or "done"
                    new_stage = stage_obj if stage_obj.next else replace(stage_obj, next=old_next)
                    stages[-1] = replace(last, next=new_stage.id)
                    stages.append(new_stage)
                else:
                    stages.append(stage_obj if stage_obj.next else replace(stage_obj, next="done"))
            updated = replace(updated, stages=tuple(stages))

        if remove_stage is not None:
            idx = updated.stage_index(remove_stage)
            if idx < 0:
                raise WorkflowValidationError(f"Unknown stage to remove: {remove_stage!r}.")
            target_removed = updated.stages[idx]
            replacement_next = target_removed.next or "done"
            new_stages: list[WorkflowStage] = []
            for st in updated.stages:
                if st.id == remove_stage:
                    continue
                st_next = replacement_next if st.next == remove_stage else st.next
                st_rej = "" if st.on_reject == remove_stage else st.on_reject
                new_stages.append(replace(st, next=st_next, on_reject=st_rej))
            updated = replace(updated, stages=tuple(new_stages))

        if set_delivery is not None:
            if isinstance(set_delivery, tuple) and len(set_delivery) == 2:
                target_sid, delivery_cfg = set_delivery
                new_stages = [
                    replace(s, delivery=delivery_cfg) if s.id == target_sid else s
                    for s in updated.stages
                ]
            else:
                # Update last stage carrying delivery, or final stage.
                delivery_cfg = dict(set_delivery)
                target_idx = next(
                    (i for i in range(len(updated.stages) - 1, -1, -1) if updated.stages[i].delivery),
                    len(updated.stages) - 1,
                )
                new_stages = [
                    replace(s, delivery=delivery_cfg) if i == target_idx else s
                    for i, s in enumerate(updated.stages)
                ]
            updated = replace(updated, stages=tuple(new_stages))

        if set_verification is not None:
            if isinstance(set_verification, tuple) and len(set_verification) == 2:
                target_sid, verify_cfg = set_verification
                new_stages = [
                    replace(s, verification=verify_cfg) if s.id == target_sid else s
                    for s in updated.stages
                ]
            else:
                verify_cfg = dict(set_verification)
                target_idx = next(
                    (i for i in range(len(updated.stages) - 1, -1, -1) if updated.stages[i].verification),
                    len(updated.stages) - 1,
                )
                new_stages = [
                    replace(s, verification=verify_cfg) if i == target_idx else s
                    for i, s in enumerate(updated.stages)
                ]
            updated = replace(updated, stages=tuple(new_stages))

        bumped = replace(updated, version=current.version + 1)
        return self.save_workflow(bumped, write_snapshot=True)

    def delete_workflow(self, workflow_id: str) -> bool:
        """Remove the active workflow file while preserving immutable history snapshots."""
        path = self.workflow_path(workflow_id)
        if not path.is_file():
            return False
        path.unlink()
        return True


# ---------------------------------------------------------------------------
# Scope Guard, Request Classification & Stage Guide Helpers
# ---------------------------------------------------------------------------


def evaluate_scope_guard(
    workflow: WorkflowDefinition,
    *,
    categories: Iterable[str] = (),
    touched_paths: Iterable[str] = (),
) -> ScopeCheckResult:
    """Evaluate a workflow's `ScopeGuard` against discovered categories and touched paths."""
    sg = workflow.scope_guard
    if sg is None:
        return ScopeCheckResult(
            in_scope=True,
            workflow_id=workflow.workflow_id,
            message=f"Workflow '{workflow.workflow_id}' has no scope guard restrictions.",
        )

    forbidden_lower = {c.strip().lower(): c for c in sg.forbid_categories}
    violated_cats: list[str] = []
    for raw_cat in categories:
        key = str(raw_cat).strip().lower()
        if key in forbidden_lower:
            violated_cats.append(forbidden_lower[key])

    matched_paths: list[str] = []
    if sg.watched_paths:
        for raw_path in touched_paths:
            norm = normalize_pattern(str(raw_path))
            if norm and path_matches_any(norm, sg.watched_paths):
                matched_paths.append(norm)

    if not violated_cats and not matched_paths:
        return ScopeCheckResult(
            in_scope=True,
            workflow_id=workflow.workflow_id,
            promote_to=sg.promote_to,
            policy=sg.policy,
            message=f"Work remains within scope of workflow '{workflow.workflow_id}'.",
        )

    reasons: list[str] = []
    if violated_cats:
        reasons.append(f"forbidden categories triggered: {', '.join(violated_cats)}")
    if matched_paths:
        reasons.append(f"watched paths touched: {', '.join(matched_paths)}")
    promo = (
        f" Recommend reclassifying to '{sg.promote_to}'."
        if sg.promote_to
        else " Consider reclassifying to a broader workflow."
    )
    return ScopeCheckResult(
        in_scope=False,
        workflow_id=workflow.workflow_id,
        promote_to=sg.promote_to,
        policy=sg.policy,
        violated_categories=tuple(sorted(set(violated_cats))),
        matched_watched_paths=tuple(sorted(set(matched_paths))),
        message=f"Scope guard exceeded for '{workflow.workflow_id}' ({'; '.join(reasons)}).{promo}",
    )


def _tokenize_text(text: str) -> set[str]:
    return {tok for tok in _WORD_RE.findall(text.lower()) if len(tok) >= 2 and tok not in _STOP_WORDS}


def classify_request(
    request_text: str,
    workflows: Sequence[WorkflowDefinition],
    *,
    default_workflow_id: str = "",
) -> dict[str, Any]:
    """
    Deterministically score and recommend the best matching workflow for `request_text`
    based on each workflow's `applies_to`, `workflow_id`, `description`, and stage names.
    """
    if not workflows:
        raise WorkflowValidationError("Cannot classify request: no workflows available.")

    req_lower = request_text.strip().lower()
    req_tokens = _tokenize_text(req_lower)

    # Identify active synonym domains present in the request text.
    active_domains: set[str] = set()
    for domain, synonyms in _SYNONYM_GROUPS:
        if req_tokens & synonyms:
            active_domains.add(domain)

    scored: list[dict[str, Any]] = []
    for wf in workflows:
        score = 0.0
        signals: list[str] = []

        wf_id_lower = wf.workflow_id.lower()
        wf_id_tokens = _tokenize_text(wf_id_lower.replace("-", " ").replace("_", " "))
        applies_lower = [a.strip().lower() for a in wf.applies_to if a.strip()]
        applies_tokens: set[str] = set()
        for tag in applies_lower:
            applies_tokens |= _tokenize_text(tag.replace("-", " ").replace("_", " "))
            if tag in req_tokens:
                score += 6.0
                signals.append(f"applies_to:{tag}")
            elif len(tag) >= 3 and tag in req_lower:
                score += 4.0
                signals.append(f"applies_to_substr:{tag}")

        # Direct workflow_id matches
        if wf_id_lower in req_tokens or (len(wf_id_lower) >= 3 and wf_id_lower in req_lower):
            score += 5.0
            signals.append(f"workflow_id:{wf.workflow_id}")
        else:
            id_overlap = req_tokens & wf_id_tokens
            if id_overlap:
                score += 3.0 * len(id_overlap)
                signals.extend(f"id_token:{t}" for t in sorted(id_overlap))

        # Synonym domain affinity against applies_to / workflow_id
        for domain, synonyms in _SYNONYM_GROUPS:
            if domain not in active_domains:
                continue
            wf_labels = applies_tokens | wf_id_tokens
            if (wf_labels & synonyms) or domain in wf_labels:
                matched_words = sorted(req_tokens & synonyms)
                score += 4.0 + 0.5 * min(len(matched_words), 4)
                signals.append(f"domain:{domain}({','.join(matched_words[:3])})")

        # Description & stage name overlap
        desc_tokens = _tokenize_text(wf.description)
        desc_overlap = req_tokens & desc_tokens
        if desc_overlap:
            score += 1.2 * len(desc_overlap)
            signals.extend(f"desc:{t}" for t in sorted(desc_overlap)[:5])

        stage_tokens: set[str] = set()
        for st in wf.stages:
            stage_tokens |= _tokenize_text(f"{st.id} {st.name} {st.description}")
        stage_overlap = (req_tokens & stage_tokens) - desc_overlap
        if stage_overlap:
            score += 0.6 * len(stage_overlap)
            signals.extend(f"stage:{t}" for t in sorted(stage_overlap)[:4])

        scored.append(
            {
                "workflow_id": wf.workflow_id,
                "score": round(score, 2),
                "matched_signals": signals,
            }
        )

    scored.sort(key=lambda entry: (-entry["score"], entry["workflow_id"]))
    top = scored[0]

    if top["score"] <= 0.0:
        fallback_id = (
            default_workflow_id
            if default_workflow_id and any(w.workflow_id == default_workflow_id for w in workflows)
            else workflows[0].workflow_id
        )
        return {
            "workflow_id": fallback_id,
            "confidence": "fallback",
            "score": 0.0,
            "matched_signals": [],
            "candidates": scored,
        }

    runner_up = scored[1]["score"] if len(scored) > 1 else 0.0
    margin = top["score"] - runner_up
    if top["score"] >= 6.0 and margin >= 2.0:
        confidence = "high"
    elif top["score"] >= 3.0:
        confidence = "medium"
    else:
        confidence = "low"

    return {
        "workflow_id": top["workflow_id"],
        "confidence": confidence,
        "score": top["score"],
        "matched_signals": top["matched_signals"],
        "candidates": scored,
    }


def build_stage_guide(
    item: WorkItem,
    workflow: WorkflowDefinition,
    layout_vars: Mapping[str, Any] | None = None,
    *,
    approval_mode: str = "chat_or_cli",
) -> dict[str, Any]:
    """
    Build a structured, self-contained execution brief telling an AI agent or human
    exactly what stage `item` is in, required artifacts, active gates, scope guard
    checklist, and the exact next CLI command.
    """
    variables = build_template_vars(item_id=item.item_id, id=item.item_id, extra=layout_vars)

    if item.status == "completed" or item.current_stage in TERMINAL_STAGE_IDS:
        return {
            "item_id": item.item_id,
            "title": item.title,
            "workflow_id": workflow.workflow_id,
            "workflow_version": workflow.version,
            "status": item.status,
            "stage": None,
            "required_artifacts": [],
            "gates": [],
            "approval_mode": approval_mode,
            "scope_guard": workflow.scope_guard.to_dict() if workflow.scope_guard else None,
            "next_command": "",
            "summary": (
                f"Item {item.item_id} ('{item.title}') completed workflow "
                f"'{workflow.workflow_id}' v{workflow.version}."
            ),
        }

    stage = workflow.get_stage(item.current_stage)
    if stage is None:
        raise WorkflowValidationError(
            f"Item {item.item_id} references stage {item.current_stage!r} "
            f"missing from workflow '{workflow.workflow_id}' v{workflow.version}."
        )

    resolved_artifacts = [
        resolve_artifact_ref(raw, variables).to_dict() for raw in stage.required_artifacts
    ]

    effective_approval_mode = approval_mode
    gates_info: list[dict[str, Any]] = []
    needs_approval = False
    for gate in stage.gates:
        g_dict = gate.to_dict()
        if gate.artifact_uri:
            ref = resolve_artifact_ref(gate.artifact_uri, variables)
            g_dict["resolved_artifact"] = ref.to_dict()
        if gate.command:
            g_dict["resolved_command"] = interpolate_template(gate.command, variables)
        if gate.type == "human_approval":
            if gate.mode:
                effective_approval_mode = gate.mode
            if stage.id not in item.approvals:
                needs_approval = True
            g_dict["approved"] = stage.id in item.approvals
            g_dict["effective_mode"] = effective_approval_mode
        gates_info.append(g_dict)

    scope_guard_guide: dict[str, Any] | None = None
    if workflow.scope_guard is not None:
        sg = workflow.scope_guard
        checklist: list[str] = []
        if sg.forbid_categories:
            checklist.append(
                f"Do NOT proceed under '{workflow.workflow_id}' if the solution requires: "
                + ", ".join(sg.forbid_categories)
            )
        if sg.watched_paths:
            checklist.append(
                "Touching watched paths triggers scope review: " + ", ".join(sg.watched_paths)
            )
        if sg.promote_to:
            checklist.append(
                f"If scope expands, run: agent-harness item reclassify {item.item_id} "
                f"--to {sg.promote_to} --reason \"<why>\""
            )
        scope_guard_guide = {
            **sg.to_dict(),
            "checklist": checklist,
        }

    if needs_approval:
        next_cmd = f"agent-harness item approve {item.item_id}"
        if effective_approval_mode == "cli_only":
            next_cmd += " --via cli"
    else:
        next_cmd = f"agent-harness item advance {item.item_id}"

    artifact_names = ", ".join(a["uri"] for a in resolved_artifacts) or "none"
    gate_names = ", ".join(g["type"] for g in gates_info) or "none"
    summary = (
        f"Item {item.item_id} is at stage '{stage.id}' ({stage.name}) of workflow "
        f"'{workflow.workflow_id}' v{workflow.version}. Actor: {stage.actor}. "
        f"Required artifacts: {artifact_names}. Gates: {gate_names}. "
        f"Next command: {next_cmd}"
    )

    return {
        "item_id": item.item_id,
        "title": item.title,
        "workflow_id": workflow.workflow_id,
        "workflow_version": workflow.version,
        "status": item.status,
        "stage": {
            "id": stage.id,
            "name": stage.name,
            "actor": stage.actor,
            "mode": stage.mode,
            "capability": stage.capability,
            "optional": stage.is_skippable,
            "description": stage.description,
            "next": stage.next or "done",
            "on_reject": stage.on_reject,
            "verification": _unfreeze_value(stage.verification),
            "delivery": _unfreeze_value(stage.delivery),
        },
        "required_artifacts": resolved_artifacts,
        "gates": gates_info,
        "approval_mode": effective_approval_mode,
        "scope_guard": scope_guard_guide,
        "next_command": next_cmd,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Level 1 WorkItemStore & Workflow Execution Engine
# ---------------------------------------------------------------------------


class WorkItemStore:
    """
    Persists optional Level 1 `WorkItem` records at `<state_dir>/items/<ITEM_ID>.json`
    and executes stage transitions, gates, approvals, scope guards, reclassifications,
    and workflow version migrations.
    """

    def __init__(
        self,
        items_dir: pathlib.Path | str,
        workflow_store: WorkflowStore,
        *,
        repo_root: pathlib.Path | str | None = None,
        layout: Any | None = None,
        approval_mode: str = "chat_or_cli",
    ) -> None:
        if approval_mode not in VALID_APPROVAL_MODES:
            raise WorkflowValidationError(
                f"Unsupported approval_mode {approval_mode!r}; expected one of {VALID_APPROVAL_MODES}."
            )
        self.items_dir = pathlib.Path(items_dir).expanduser().resolve()
        self.workflow_store = workflow_store
        self.layout = layout
        if repo_root is not None:
            self.repo_root = pathlib.Path(repo_root).expanduser().resolve()
        elif layout is not None and hasattr(layout, "repo_root"):
            self.repo_root = pathlib.Path(layout.repo_root).expanduser().resolve()
        else:
            self.repo_root = pathlib.Path.cwd().resolve()
        self.approval_mode = approval_mode

    @classmethod
    def from_layout(
        cls,
        layout: Any,
        *,
        workflow_store: WorkflowStore | None = None,
    ) -> WorkItemStore:
        wf_store = workflow_store or WorkflowStore.from_layout(layout)
        mode = "chat_or_cli"
        cfg = getattr(layout, "config", None)
        if isinstance(cfg, Mapping):
            ha = cfg.get("human_approval")
            if isinstance(ha, Mapping):
                raw_mode = str(ha.get("mode", "chat_or_cli")).strip()
                if raw_mode in VALID_APPROVAL_MODES:
                    mode = raw_mode
        return cls(
            pathlib.Path(layout.state_dir) / "items",
            wf_store,
            repo_root=layout.repo_root,
            layout=layout,
            approval_mode=mode,
        )

    def item_path(self, item_id: str) -> pathlib.Path:
        return self.items_dir / f"{item_id}.json"

    def _template_vars(self, item_id: str) -> dict[str, str]:
        return build_template_vars(
            layout=self.layout,
            repo_root=self.repo_root,
            item_id=item_id,
            id=item_id,
        )

    def _snapshot_stage_baselines(self, stage: WorkflowStage, item_id: str) -> dict[str, str]:
        uris: list[str] = list(stage.required_artifacts)
        for gate in stage.gates:
            if gate.artifact_uri and gate.type in ("artifact_exists", "artifact_modified", "plan_exists"):
                uris.append(gate.artifact_uri)
        if not uris:
            return {}
        return snapshot_file_hashes(
            uris,
            repo_root=self.repo_root,
            variables=self._template_vars(item_id),
        )

    def _next_item_id(self) -> str:
        existing = {item.item_id for item in self.list_items()}
        idx = 1
        while f"I{idx:02d}" in existing:
            idx += 1
        return f"I{idx:02d}"

    def list_items(self) -> list[WorkItem]:
        """Return all stored work items sorted deterministically by `item_id`."""
        if not self.items_dir.is_dir():
            return []
        items: list[WorkItem] = []
        for path in sorted(self.items_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise WorkflowValidationError(f"Corrupt work item file {path}: {exc}") from exc
            if isinstance(data, Mapping):
                items.append(WorkItem.from_dict(data))
        items.sort(key=lambda it: it.item_id)
        return items

    def get_item(self, item_id: str) -> WorkItem | None:
        path = self.item_path(item_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowValidationError(f"Corrupt work item file {path}: {exc}") from exc
        if not isinstance(data, Mapping):
            raise WorkflowValidationError(f"Work item file {path} must contain a JSON object.")
        return WorkItem.from_dict(data)

    def require_item(self, item_id: str) -> WorkItem:
        item = self.get_item(item_id)
        if item is None:
            raise WorkItemNotFoundError(f"Work item {item_id!r} not found.")
        return item

    def save_item(self, item: WorkItem) -> WorkItem:
        atomic_write_json(self.item_path(item.item_id), item.to_dict())
        return item

    def start_item(
        self,
        workflow_id: str,
        title: str,
        *,
        item_id: str | None = None,
        request: str = "",
        metadata: Mapping[str, Any] | None = None,
        actor: str = "orchestrator",
    ) -> WorkItem:
        """Create and persist a new Level 1 `WorkItem` bound to the active version of `workflow_id`."""
        wf = self.workflow_store.require_workflow(workflow_id)
        resolved_id = (item_id or self._next_item_id()).strip()
        if not resolved_id or not _SAFE_ID_RE.match(resolved_id):
            raise WorkflowValidationError(f"Invalid item_id {resolved_id!r}.")
        if self.item_path(resolved_id).is_file():
            raise WorkflowError(f"Work item {resolved_id!r} already exists.")

        first = wf.first_stage()
        now = _utcnow_iso()
        stage_statuses = {
            st.id: ("active" if idx == 0 else "pending")
            for idx, st in enumerate(wf.stages)
        }
        baselines = self._snapshot_stage_baselines(first, resolved_id)
        history = (
            {
                "event": "started",
                "at": now,
                "actor": actor,
                "workflow_id": wf.workflow_id,
                "workflow_version": wf.version,
                "stage": first.id,
            },
        )
        item = WorkItem(
            item_id=resolved_id,
            title=title,
            workflow_id=wf.workflow_id,
            workflow_version=wf.version,
            current_stage=first.id,
            status="active",
            request=request,
            created_at=now,
            updated_at=now,
            stage_statuses=stage_statuses,
            baseline_hashes=baselines,
            history=history,
            metadata=metadata or {},
        )
        return self.save_item(item)

    def record_item_attestation(
        self,
        item_id: str,
        uri: str,
        *,
        actor: str = "orchestrator",
        summary: str = "",
        version: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkItem:
        """Record an `ArtifactAttestation` onto a `WorkItem` and persist atomically."""
        item = self.require_item(item_id)
        att = record_attestation(
            uri,
            actor=actor,
            summary=summary,
            version=version,
            metadata=metadata,
            variables=self._template_vars(item_id),
        )
        now = _utcnow_iso()
        history = list(item.history) + [
            {
                "event": "attested",
                "at": now,
                "actor": actor,
                "stage": item.current_stage,
                "uri": att.uri,
                "summary": att.summary,
                "version": att.version,
            }
        ]
        updated = replace(
            item,
            attestations=item.attestations + (att,),
            updated_at=now,
            history=tuple(history),
        )
        return self.save_item(updated)

    def link_tasks(self, item_id: str, task_ids: Sequence[str]) -> WorkItem:
        """Associate Level 2 task IDs with a Level 1 `WorkItem`."""
        item = self.require_item(item_id)
        merged = list(item.task_ids)
        for tid in task_ids:
            clean = str(tid).strip()
            if clean and clean not in merged:
                merged.append(clean)
        updated = replace(item, task_ids=tuple(merged), updated_at=_utcnow_iso())
        return self.save_item(updated)

    def _effective_approval_mode(
        self,
        stage: WorkflowStage,
        explicit_mode: str | None = None,
    ) -> str:
        if explicit_mode is not None:
            mode = str(explicit_mode).strip()
            if mode not in VALID_APPROVAL_MODES:
                raise WorkflowValidationError(
                    f"Unsupported approval mode {mode!r}; expected one of {VALID_APPROVAL_MODES}."
                )
            return mode
        for gate in stage.gates:
            if gate.type == "human_approval" and gate.mode:
                return gate.mode
        return self.approval_mode

    def approve_item(
        self,
        item_id: str,
        *,
        actor: str = "human",
        mode: str | None = None,
        via: str = "cli",
        note: str = "",
    ) -> WorkItem:
        """
        Record human approval for the item's current stage.

        Enforces `human_approval.mode`: when `cli_only`, any approval submitted
        with `via="chat"` raises `ApprovalModeError`.
        """
        item = self.require_item(item_id)
        if item.status == "completed" or item.current_stage in TERMINAL_STAGE_IDS:
            raise WorkflowError(f"Work item {item_id!r} is already completed.")

        wf = self.workflow_store.require_workflow(item.workflow_id, version=item.workflow_version)
        stage = wf.get_stage(item.current_stage)
        if stage is None:
            raise WorkflowValidationError(
                f"Current stage {item.current_stage!r} not found in workflow '{wf.workflow_id}' v{wf.version}."
            )

        clean_via = str(via).strip().lower()
        if clean_via not in VALID_APPROVAL_CHANNELS:
            raise WorkflowValidationError(
                f"Unsupported approval channel via={via!r}; expected one of {VALID_APPROVAL_CHANNELS}."
            )

        effective_mode = self._effective_approval_mode(stage, explicit_mode=mode)
        if effective_mode == "cli_only" and clean_via != "cli":
            raise ApprovalModeError(
                f"Approval rejected for item {item_id!r} stage {stage.id!r}: "
                f"approval mode is 'cli_only' and cannot be approved via {clean_via!r}."
            )

        now = _utcnow_iso()
        approvals = {k: dict(v) for k, v in item.approvals.items()}
        approvals[stage.id] = {
            "actor": str(actor).strip() or "human",
            "via": clean_via,
            "mode": effective_mode,
            "approved_at": now,
            "note": str(note).strip(),
        }
        history = list(item.history) + [
            {
                "event": "approved",
                "at": now,
                "actor": str(actor).strip() or "human",
                "via": clean_via,
                "mode": effective_mode,
                "stage": stage.id,
                "note": str(note).strip(),
            }
        ]
        updated = replace(
            item,
            approvals=approvals,
            status="active" if item.status == "blocked" else item.status,
            updated_at=now,
            history=tuple(history),
        )
        return self.save_item(updated)

    def reject_item(
        self,
        item_id: str,
        *,
        reason: str = "",
        actor: str = "human",
    ) -> StageTransitionResult:
        """
        Reject the current stage, transitioning back to `stage.on_reject` when configured
        or marking the current stage blocked otherwise.
        """
        item = self.require_item(item_id)
        if item.status == "completed" or item.current_stage in TERMINAL_STAGE_IDS:
            raise WorkflowError(f"Work item {item_id!r} is already completed.")

        wf = self.workflow_store.require_workflow(item.workflow_id, version=item.workflow_version)
        stage = wf.get_stage(item.current_stage)
        if stage is None:
            raise WorkflowValidationError(
                f"Current stage {item.current_stage!r} not found in workflow '{wf.workflow_id}' v{wf.version}."
            )

        now = _utcnow_iso()
        from_stage = stage.id
        target_stage = stage.on_reject
        stage_statuses = dict(item.stage_statuses)
        approvals = {k: dict(v) for k, v in item.approvals.items()}
        approvals.pop(from_stage, None)
        completed = list(item.completed_stages)

        if target_stage:
            target_idx = wf.stage_index(target_stage)
            cur_idx = wf.stage_index(from_stage)
            approvals.pop(target_stage, None)
            if target_idx >= 0 and cur_idx >= target_idx:
                for st in wf.stages[target_idx : cur_idx + 1]:
                    stage_statuses[st.id] = "active" if st.id == target_stage else "pending"
                    approvals.pop(st.id, None)
                    if st.id in completed:
                        completed.remove(st.id)
            else:
                stage_statuses[from_stage] = "pending"
                stage_statuses[target_stage] = "active"
                if target_stage in completed:
                    completed.remove(target_stage)
            target_obj = wf.get_stage(target_stage)
            baselines = (
                self._snapshot_stage_baselines(target_obj, item.item_id)
                if target_obj is not None
                else {}
            )
            new_status = "active"
            to_stage = target_stage
            transitioned = True
            msg = f"Stage '{from_stage}' rejected; returned to '{target_stage}'."
        else:
            stage_statuses[from_stage] = "blocked"
            baselines = dict(item.baseline_hashes)
            new_status = "blocked"
            to_stage = from_stage
            transitioned = False
            msg = f"Stage '{from_stage}' rejected and marked blocked (no on_reject target)."

        if reason:
            msg = f"{msg} Reason: {reason}"

        history = list(item.history) + [
            {
                "event": "rejected",
                "at": now,
                "actor": actor,
                "from_stage": from_stage,
                "to_stage": to_stage,
                "reason": reason,
            }
        ]
        updated = replace(
            item,
            current_stage=to_stage,
            status=new_status,
            stage_statuses=stage_statuses,
            completed_stages=tuple(completed),
            approvals=approvals,
            baseline_hashes=baselines,
            updated_at=now,
            history=tuple(history),
        )
        saved = self.save_item(updated)
        return StageTransitionResult(
            item=saved,
            advanced=transitioned,
            from_stage=from_stage,
            to_stage=to_stage,
            message=msg,
        )

    def _resolve_inline_approval(
        self,
        stage: WorkflowStage,
        item: WorkItem,
        approvals: Any,
    ) -> tuple[bool, str]:
        """Check whether `stage` is approved (via persisted item approval or inline `approvals`)."""
        effective_mode = self._effective_approval_mode(stage)
        persisted = item.approvals.get(stage.id)
        if persisted is not None:
            via = str(persisted.get("via", "cli")).strip().lower()
            if effective_mode == "cli_only" and via != "cli":
                return (
                    False,
                    f"Approval for stage '{stage.id}' was via {via!r}, but mode is 'cli_only'.",
                )
            return True, f"Approved by {persisted.get('actor', 'human')} via {via}."

        if not approvals:
            return False, ""

        if approvals is True:
            return True, "Approved inline."

        if isinstance(approvals, Mapping):
            entry = approvals.get(stage.id)
            if entry is None and "via" in approvals:
                entry = approvals
            if entry is True:
                return True, "Approved inline."
            if isinstance(entry, Mapping):
                via = str(entry.get("via", "cli")).strip().lower()
                if effective_mode == "cli_only" and via != "cli":
                    return (
                        False,
                        f"Inline approval via {via!r} rejected: mode is 'cli_only'.",
                    )
                return True, f"Approved inline by {entry.get('actor', 'human')} via {via}."
        elif isinstance(approvals, (set, frozenset, list, tuple)):
            if stage.id in approvals:
                return True, "Approved inline."

        return False, ""

    def _run_gate_command(
        self,
        command: str,
        command_runner: Callable[[str, pathlib.Path], Any] | None,
    ) -> tuple[bool, str]:
        if command_runner is not None:
            res = command_runner(command, self.repo_root)
            if isinstance(res, subprocess.CompletedProcess):
                ok = res.returncode == 0
                out = (res.stdout or res.stderr or "").strip()
                return ok, f"exit={res.returncode}" + (f" ({out[:160]})" if out else "")
            if isinstance(res, tuple) and len(res) >= 1:
                code = int(res[0])
                detail = str(res[1] if len(res) > 1 else "").strip()
                return code == 0, f"exit={code}" + (f" ({detail[:160]})" if detail else "")
            return bool(res), "custom command runner"

        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
        )
        detail = (proc.stderr or proc.stdout or "").strip()
        return proc.returncode == 0, f"exit={proc.returncode}" + (f" ({detail[:160]})" if detail else "")

    def advance_item(
        self,
        item_id: str,
        *,
        actor: str = "orchestrator",
        approvals: Any = None,
        attestations: Sequence[ArtifactAttestation | Mapping[str, Any]] | None = None,
        modified_paths: Iterable[str | pathlib.Path] | None = None,
        skip_optional: bool = False,
        skip_reason: str = "",
        command_runner: Callable[[str, pathlib.Path], Any] | None = None,
        tasks_validator: Callable[[WorkItem], tuple[bool, str]] | None = None,
        tasks_delivered_checker: Callable[[WorkItem], tuple[bool, str]] | None = None,
        receipt_validator: Callable[[WorkItem], tuple[bool, str]] | None = None,
        ci_checker: Callable[[WorkItem], tuple[bool, str]] | None = None,
        pr_checker: Callable[[WorkItem], tuple[bool, str]] | None = None,
        git_base_ref: str | None = None,
        raise_on_failure: bool = False,
    ) -> StageTransitionResult:
        """
        Evaluate all gates on the current stage and advance `item_id` when satisfied.

        Supports skipping optional/skippable stages with an audited `skip_reason`.
        """
        item = self.require_item(item_id)
        if item.status == "completed" or item.current_stage in TERMINAL_STAGE_IDS:
            return StageTransitionResult(
                item=item,
                advanced=False,
                from_stage=item.current_stage,
                to_stage="done",
                message=f"Work item {item_id!r} is already completed.",
            )

        wf = self.workflow_store.require_workflow(item.workflow_id, version=item.workflow_version)
        stage = wf.get_stage(item.current_stage)
        if stage is None:
            raise WorkflowValidationError(
                f"Stage {item.current_stage!r} missing in workflow '{wf.workflow_id}' v{wf.version}."
            )

        variables = self._template_vars(item.item_id)
        now = _utcnow_iso()

        # Merge any newly supplied attestations into item state
        new_atts: list[ArtifactAttestation] = []
        if attestations:
            for raw_att in attestations:
                att = (
                    raw_att
                    if isinstance(raw_att, ArtifactAttestation)
                    else ArtifactAttestation.from_dict(raw_att)
                )
                resolved_uri = resolve_artifact_ref(att.uri, variables).uri
                if resolved_uri != att.uri:
                    att = replace(att, uri=resolved_uri)
                new_atts.append(att)
        all_attestations = item.attestations + tuple(new_atts)

        # Handle optional/skippable stage skip
        if skip_optional:
            if not stage.is_skippable:
                failed = (
                    {
                        "type": "skip_optional",
                        "passed": False,
                        "reason": f"Stage '{stage.id}' is required and cannot be skipped.",
                    },
                )
                msg = f"Cannot skip required stage '{stage.id}'."
                if raise_on_failure:
                    raise GateFailedError(msg, failed)
                return StageTransitionResult(
                    item=item,
                    advanced=False,
                    from_stage=stage.id,
                    to_stage=stage.id,
                    gate_results=failed,
                    message=msg,
                )

            next_stage_id = stage.next or "done"
            stage_statuses = dict(item.stage_statuses)
            stage_statuses[stage.id] = "skipped"
            skipped_stages = dict(item.skipped_stages)
            skipped_stages[stage.id] = skip_reason or "Skipped optional stage"

            if next_stage_id in TERMINAL_STAGE_IDS or not next_stage_id:
                new_current = "done"
                new_status = "completed"
                baselines: dict[str, str] = {}
            else:
                new_current = next_stage_id
                new_status = "active"
                stage_statuses[next_stage_id] = "active"
                nxt = wf.get_stage(next_stage_id)
                baselines = self._snapshot_stage_baselines(nxt, item.item_id) if nxt else {}

            history = list(item.history) + [
                {
                    "event": "skipped",
                    "at": now,
                    "actor": actor,
                    "from_stage": stage.id,
                    "to_stage": new_current,
                    "reason": skipped_stages[stage.id],
                }
            ]
            updated = replace(
                item,
                current_stage=new_current,
                status=new_status,
                stage_statuses=stage_statuses,
                skipped_stages=skipped_stages,
                attestations=all_attestations,
                baseline_hashes=baselines,
                updated_at=now,
                history=tuple(history),
            )
            saved = self.save_item(updated)
            return StageTransitionResult(
                item=saved,
                advanced=True,
                from_stage=stage.id,
                to_stage=new_current,
                skipped=True,
                message=f"Skipped optional stage '{stage.id}' -> '{new_current}'.",
            )

        # Evaluate gates
        stage_approved, approval_note = self._resolve_inline_approval(stage, item, approvals)
        gate_results: list[dict[str, Any]] = []
        explicitly_gated_uris: set[str] = set()

        for gate in stage.gates:
            if gate.type == "plan_exists":
                plan_uri = gate.artifact_uri or str(item.metadata.get("plan_doc") or "")
                if not plan_uri:
                    plan_uri = "file://{{docs_dir}}/plans/{{id}}*.md"
                res = verify_artifact_gate(
                    plan_uri,
                    gate_type="artifact_exists",
                    variables=variables,
                    repo_root=self.repo_root,
                    attestations=all_attestations,
                    human_approved=stage_approved,
                    require_human_approval=gate.require_human_approval,
                )
                explicitly_gated_uris.add(res.artifact.uri)
                gate_results.append({**res.to_dict(), "type": "plan_exists"})

            elif gate.type in ("artifact_exists", "artifact_modified", "artifact_attested"):
                res = verify_artifact_gate(
                    gate.artifact_uri,
                    gate_type=gate.type,
                    variables=variables,
                    repo_root=self.repo_root,
                    baseline_hashes=item.baseline_hashes,
                    modified_paths=modified_paths,
                    git_base_ref=git_base_ref,
                    attestations=all_attestations,
                    human_approved=stage_approved,
                    require_human_approval=gate.require_human_approval,
                )
                explicitly_gated_uris.add(res.artifact.uri)
                gate_results.append({**res.to_dict(), "type": gate.type})

            elif gate.type == "human_approval":
                effective_mode = self._effective_approval_mode(stage)
                if stage_approved:
                    gate_results.append(
                        {
                            "type": "human_approval",
                            "passed": True,
                            "mode": effective_mode,
                            "reason": approval_note or f"Human approval recorded for '{stage.id}'.",
                        }
                    )
                else:
                    prompt_hint = f" ({gate.prompt})" if gate.prompt else ""
                    detail = approval_note or (
                        f"Awaiting human approval for stage '{stage.id}'{prompt_hint}. "
                        f"Run: agent-harness item approve {item.item_id}"
                    )
                    gate_results.append(
                        {
                            "type": "human_approval",
                            "passed": False,
                            "mode": effective_mode,
                            "reason": detail,
                        }
                    )

            elif gate.type == "command":
                cmd = interpolate_template(gate.command, variables)
                ok, detail = self._run_gate_command(cmd, command_runner)
                gate_results.append(
                    {
                        "type": "command",
                        "command": cmd,
                        "passed": ok,
                        "reason": detail,
                    }
                )

            elif gate.type == "tasks_registered_and_valid":
                if tasks_validator is not None:
                    ok, detail = tasks_validator(item)
                else:
                    has_linked = len(item.task_ids) > 0
                    has_board_files = False
                    if self.layout is not None and hasattr(self.layout, "tasks_dir"):
                        tdir = pathlib.Path(self.layout.tasks_dir)
                        has_board_files = tdir.is_dir() and any(tdir.glob("*.md"))
                    ok = has_linked or has_board_files or bool(item.metadata.get("tasks_valid"))
                    detail = (
                        "Tasks registered and valid."
                        if ok
                        else "No valid tasks registered for this work item yet."
                    )
                gate_results.append(
                    {
                        "type": "tasks_registered_and_valid",
                        "passed": bool(ok),
                        "reason": detail,
                    }
                )

            elif gate.type == "all_tasks_delivered":
                if tasks_delivered_checker is not None:
                    ok, detail = tasks_delivered_checker(item)
                else:
                    ok = bool(item.metadata.get("all_tasks_delivered"))
                    detail = (
                        "All linked tasks delivered."
                        if ok
                        else "Linked tasks are not yet all delivered."
                    )
                gate_results.append(
                    {
                        "type": "all_tasks_delivered",
                        "passed": bool(ok),
                        "reason": detail,
                    }
                )

            elif gate.type == "receipt_valid":
                if receipt_validator is not None:
                    ok, detail = receipt_validator(item)
                else:
                    ok = bool(item.metadata.get("receipt_valid"))
                    detail = "Valid verification receipt recorded." if ok else "Missing valid verification receipt."
                gate_results.append({"type": "receipt_valid", "passed": bool(ok), "reason": detail})

            elif gate.type == "ci_passed":
                if ci_checker is not None:
                    ok, detail = ci_checker(item)
                else:
                    ok = bool(item.metadata.get("ci_passed"))
                    detail = "CI checks passed." if ok else "CI checks have not passed."
                gate_results.append({"type": "ci_passed", "passed": bool(ok), "reason": detail})

            elif gate.type == "pr_merged":
                if pr_checker is not None:
                    ok, detail = pr_checker(item)
                else:
                    ok = bool(item.metadata.get("pr_merged"))
                    detail = "Pull request merged." if ok else "Pull request has not been merged."
                gate_results.append({"type": "pr_merged", "passed": bool(ok), "reason": detail})

        # Enforce required_artifacts not already explicitly checked by a gate
        for raw_art in stage.required_artifacts:
            resolved_ref = resolve_artifact_ref(raw_art, variables)
            if resolved_ref.uri in explicitly_gated_uris:
                continue
            res = verify_artifact_gate(
                resolved_ref,
                gate_type="artifact_exists",
                variables=variables,
                repo_root=self.repo_root,
                attestations=all_attestations,
                human_approved=stage_approved,
            )
            gate_results.append({**res.to_dict(), "type": "required_artifact"})

        failed = [g for g in gate_results if not g.get("passed")]
        if failed:
            # Still persist any new attestations provided on this attempt
            persisted_item = item
            if new_atts:
                persisted_item = self.save_item(
                    replace(item, attestations=all_attestations, updated_at=now)
                )
            msg = (
                f"Cannot advance stage '{stage.id}': "
                + "; ".join(str(g.get("reason") or g.get("type")) for g in failed)
            )
            if raise_on_failure:
                raise GateFailedError(msg, failed)
            return StageTransitionResult(
                item=persisted_item,
                advanced=False,
                from_stage=stage.id,
                to_stage=stage.id,
                gate_results=tuple(gate_results),
                message=msg,
            )

        # All gates passed — transition to next stage
        next_stage_id = stage.next or "done"
        stage_statuses = dict(item.stage_statuses)
        stage_statuses[stage.id] = "done"

        completed = list(item.completed_stages)
        if stage.id not in completed:
            completed.append(stage.id)

        if next_stage_id in TERMINAL_STAGE_IDS or not next_stage_id:
            new_current = "done"
            new_status = "completed"
            baselines = {}
        else:
            new_current = next_stage_id
            new_status = "active"
            stage_statuses[next_stage_id] = "active"
            nxt = wf.get_stage(next_stage_id)
            baselines = self._snapshot_stage_baselines(nxt, item.item_id) if nxt else {}

        history = list(item.history) + [
            {
                "event": "advanced",
                "at": now,
                "actor": actor,
                "from_stage": stage.id,
                "to_stage": new_current,
            }
        ]
        updated = replace(
            item,
            current_stage=new_current,
            status=new_status,
            stage_statuses=stage_statuses,
            completed_stages=tuple(completed),
            attestations=all_attestations,
            baseline_hashes=baselines,
            updated_at=now,
            history=tuple(history),
        )
        saved = self.save_item(updated)
        return StageTransitionResult(
            item=saved,
            advanced=True,
            from_stage=stage.id,
            to_stage=new_current,
            gate_results=tuple(gate_results),
            message=f"Advanced stage '{stage.id}' -> '{new_current}'.",
        )

    def check_scope_guard(
        self,
        item_id: str,
        *,
        categories: Iterable[str] = (),
        touched_paths: Iterable[str] = (),
    ) -> ScopeCheckResult:
        """Evaluate the bound workflow's `ScopeGuard` for `item_id`."""
        item = self.require_item(item_id)
        wf = self.workflow_store.require_workflow(item.workflow_id, version=item.workflow_version)
        return evaluate_scope_guard(wf, categories=categories, touched_paths=touched_paths)

    def reclassify_item(
        self,
        item_id: str,
        target_workflow_id: str,
        *,
        reason: str = "",
        actor: str = "orchestrator",
        target_stage: str | None = None,
    ) -> StageTransitionResult:
        """
        Reclassify `item_id` to `target_workflow_id` (e.g. `bugfix` -> `feature`).

        Preserves all completed context, history, attestations, approvals, and linked tasks,
        and inserts any missing earlier stages from the target workflow by routing
        `current_stage` to the earliest incomplete stage of `target_workflow_id`.
        """
        item = self.require_item(item_id)
        target_wf = self.workflow_store.require_workflow(target_workflow_id)

        old_workflow_id = item.workflow_id
        old_workflow_version = item.workflow_version
        old_stage = item.current_stage
        completed_set = set(item.completed_stages)

        if target_stage is not None:
            if target_wf.get_stage(target_stage) is None:
                raise WorkflowValidationError(
                    f"Target stage {target_stage!r} does not exist in workflow '{target_wf.workflow_id}'."
                )
            new_current = target_stage
        else:
            # Find the earliest stage in target_wf that has not already been completed
            first_missing = next(
                (st.id for st in target_wf.stages if st.id not in completed_set),
                None,
            )
            new_current = first_missing if first_missing is not None else "done"

        inserted_stages: list[str] = []
        new_statuses: dict[str, str] = {}
        for st in target_wf.stages:
            if st.id in completed_set:
                new_statuses[st.id] = "done"
            elif st.id == new_current:
                new_statuses[st.id] = "active"
                if st.id not in item.stage_statuses:
                    inserted_stages.append(st.id)
            else:
                new_statuses[st.id] = "pending"
                if st.id not in item.stage_statuses:
                    inserted_stages.append(st.id)

        new_status = "completed" if new_current in TERMINAL_STAGE_IDS else "active"
        cur_stage_obj = target_wf.get_stage(new_current)
        baselines = (
            self._snapshot_stage_baselines(cur_stage_obj, item.item_id)
            if cur_stage_obj is not None
            else {}
        )

        now = _utcnow_iso()
        reclass_record = {
            "at": now,
            "actor": actor,
            "from_workflow": old_workflow_id,
            "from_version": old_workflow_version,
            "from_stage": old_stage,
            "to_workflow": target_wf.workflow_id,
            "to_version": target_wf.version,
            "to_stage": new_current,
            "inserted_stages": inserted_stages,
            "reason": reason,
        }
        meta = _unfreeze_value(item.metadata)
        reclass_list = list(meta.get("reclassifications") or [])
        reclass_list.append(reclass_record)
        meta["reclassifications"] = reclass_list

        history = list(item.history) + [{"event": "reclassified", **reclass_record}]

        updated = replace(
            item,
            workflow_id=target_wf.workflow_id,
            workflow_version=target_wf.version,
            current_stage=new_current,
            status=new_status,
            stage_statuses=new_statuses,
            baseline_hashes=baselines,
            updated_at=now,
            history=tuple(history),
            metadata=meta,
        )
        saved = self.save_item(updated)
        return StageTransitionResult(
            item=saved,
            advanced=True,
            from_stage=old_stage,
            to_stage=new_current,
            message=(
                f"Reclassified item '{item.item_id}' from '{old_workflow_id}' v{old_workflow_version} "
                f"to '{target_wf.workflow_id}' v{target_wf.version} at stage '{new_current}' "
                f"(inserted {len(inserted_stages)} missing stage(s))."
            ),
        )

    def migrate_items_to_version(
        self,
        workflow_id: str,
        target_version: int,
        *,
        policy: str = "grandfather",
        stage_map: Mapping[str, str] | None = None,
        include_earlier: str = "skip",
        actor: str = "orchestrator",
    ) -> dict[str, Any]:
        """
        Apply a version evolution policy to active items of `workflow_id`:
          - `policy="grandfather"` (Strategy A): active items continue on their birth version.
          - `policy="migrate"` (Strategy B): active items are migrated to `target_version`:
              * Stages added AFTER the current stage enter the path as `pending`.
              * Stages added BEFORE the current stage are marked `grandfathered_skipped`
                when `include_earlier="skip"` (or run retroactively when `include_earlier="run"`).
              * Removed/renamed current stages require an explicit `stage_map` entry
                (`{old_stage: new_stage}`), otherwise `WorkflowValidationError` is raised.
        """
        if policy not in VALID_MIGRATION_POLICIES:
            raise WorkflowValidationError(
                f"Unsupported migration policy {policy!r}; expected one of {VALID_MIGRATION_POLICIES}."
            )
        if include_earlier not in ("skip", "run"):
            raise WorkflowValidationError(
                f"Unsupported include_earlier={include_earlier!r}; expected 'skip' or 'run'."
            )

        target_wf = self.workflow_store.require_workflow(workflow_id, version=target_version)
        mapping = {str(k): str(v) for k, v in (stage_map or {}).items()}

        # Validate explicit mapping targets up front
        for old_sid, new_sid in mapping.items():
            if new_sid not in TERMINAL_STAGE_IDS and target_wf.get_stage(new_sid) is None:
                raise WorkflowValidationError(
                    f"Invalid stage_map entry {old_sid!r} -> {new_sid!r}: "
                    f"target stage does not exist in '{workflow_id}' v{target_version}."
                )

        candidates = [
            it
            for it in self.list_items()
            if it.workflow_id == workflow_id
            and it.status not in ("completed", "cancelled")
            and it.workflow_version != target_version
        ]

        if policy == "grandfather":
            return {
                "policy": "grandfather",
                "workflow_id": workflow_id,
                "target_version": target_version,
                "grandfathered": [it.item_id for it in candidates],
                "migrated": [],
                "details": [],
            }

        migrated_ids: list[str] = []
        details: list[dict[str, Any]] = []
        now = _utcnow_iso()

        for item in candidates:
            # Resolve current stage into target_wf
            if target_wf.get_stage(item.current_stage) is not None:
                mapped_current = item.current_stage
            elif item.current_stage in mapping:
                mapped_current = mapping[item.current_stage]
            else:
                raise WorkflowValidationError(
                    f"Cannot migrate item {item.item_id!r} from '{workflow_id}' v{item.workflow_version} "
                    f"to v{target_version}: current stage {item.current_stage!r} was removed or renamed. "
                    "Provide an explicit stage_map."
                )

            # Map completed stages (preserving renamed completed stages via stage_map)
            completed_set = set(item.completed_stages)
            for old_s in list(completed_set):
                if old_s in mapping:
                    completed_set.add(mapping[old_s])

            cur_idx = (
                len(target_wf.stages)
                if mapped_current in TERMINAL_STAGE_IDS
                else target_wf.stage_index(mapped_current)
            )

            new_statuses: dict[str, str] = {}
            skipped_stages = dict(item.skipped_stages)
            grandfathered_earlier: list[str] = []
            retroactive_earlier: list[str] = []

            for idx, st in enumerate(target_wf.stages):
                if st.id in completed_set:
                    new_statuses[st.id] = "done"
                elif item.stage_statuses.get(st.id) in ("skipped", "grandfathered_skipped"):
                    new_statuses[st.id] = item.stage_statuses[st.id]
                elif idx < cur_idx:
                    if include_earlier == "skip":
                        new_statuses[st.id] = "grandfathered_skipped"
                        skipped_stages[st.id] = (
                            f"grandfathered_skipped on migration to {workflow_id} v{target_version}"
                        )
                        grandfathered_earlier.append(st.id)
                    else:
                        new_statuses[st.id] = "pending"
                        retroactive_earlier.append(st.id)
                elif idx == cur_idx:
                    new_statuses[st.id] = "active"
                else:
                    new_statuses[st.id] = "pending"

            final_current = mapped_current
            if retroactive_earlier:
                final_current = retroactive_earlier[0]
                if mapped_current in new_statuses and new_statuses[mapped_current] == "active":
                    new_statuses[mapped_current] = "pending"
                new_statuses[final_current] = "active"

            new_status = "completed" if final_current in TERMINAL_STAGE_IDS else item.status
            cur_obj = target_wf.get_stage(final_current)
            baselines = (
                self._snapshot_stage_baselines(cur_obj, item.item_id)
                if cur_obj is not None
                else {}
            )

            mig_event = {
                "event": "migrated",
                "at": now,
                "actor": actor,
                "from_version": item.workflow_version,
                "to_version": target_version,
                "from_stage": item.current_stage,
                "to_stage": final_current,
                "grandfathered_skipped": grandfathered_earlier,
                "retroactive_stages": retroactive_earlier,
            }
            updated = replace(
                item,
                workflow_version=target_version,
                current_stage=final_current,
                status=new_status,
                stage_statuses=new_statuses,
                skipped_stages=skipped_stages,
                baseline_hashes=baselines,
                updated_at=now,
                history=tuple(list(item.history) + [mig_event]),
            )
            self.save_item(updated)
            migrated_ids.append(item.item_id)
            details.append(
                {
                    "item_id": item.item_id,
                    "from_version": item.workflow_version,
                    "to_version": target_version,
                    "from_stage": item.current_stage,
                    "to_stage": final_current,
                    "grandfathered_skipped": grandfathered_earlier,
                    "retroactive_stages": retroactive_earlier,
                }
            )

        return {
            "policy": "migrate",
            "workflow_id": workflow_id,
            "target_version": target_version,
            "grandfathered": [],
            "migrated": migrated_ids,
            "details": details,
        }
