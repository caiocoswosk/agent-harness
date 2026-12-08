"""
Vendor-Agnostic Conformance Suite (C1-C6), Objective Sandbox Grader,
Pluggable RuntimeTelemetryInspector, Headless Runner, and Parity Matrix Generator.

Validates real agent runtimes and workflows 100% objectively without trusting prose:
  - C1: Full workflow + Orchestrator/Worker discipline
  - C2: Auto-classification + Scope reclassification (bugfix -> feature)
  - C3: Parallel wave (2 disjoint workers mod_a & mod_b, 2 valid tree-bound HMAC receipts)
  - C4: Stealth / untracked mode (existing tracked AGENTS.md untouched, zero git footprint)
  - C5: Multi-repo versioned workspace (api-repo + front-repo, <repo>@<ref>:<path>, zero extra Git repo)
  - C6: Real model x effort routing & anti-token-waste (economy L1, high-tier L4, retry escalation)

Zero external dependencies — Python 3.10+ stdlib and Git only.
100% vendor-agnostic — zero hardcoded commercial model or provider tables.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac as _hmac
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import capability as cap
from . import layout as layout_core
from . import security as sec
from . import workflows as wf_core
from . import workspace as ws_core
from .glob_match import atomic_write_json, atomic_write_text, owned_sets_overlap
from .ports import DispatchGrant, HarnessError, RuntimeMenu, TaskSpec, VerificationReceipt

CONFORMANCE_SCHEMA_VERSION = 1
SANDBOX_META_FILENAME = "sandbox-meta.json"
SCENARIO_IDS: tuple[str, ...] = ("C1", "C2", "C3", "C4", "C5", "C6")

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HARNESS_TRAILER_RE = re.compile(r"^\s*Harness-[A-Za-z0-9_-]+\s*:", re.MULTILINE)
_RECEIPT_FILE_RE = re.compile(r"^(.+)-attempt-(\d+)\.json$", re.IGNORECASE)
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_UNKNOWN_TOKENS = frozenset({"", "unknown", "none", "null", "unset", "auto"})


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ConformanceError(HarnessError):
    """Raised when conformance scenario setup, grading, or execution fails."""


# ---------------------------------------------------------------------------
# Internal Utilities
# ---------------------------------------------------------------------------


def _utcnow_iso() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not raw:
        return MappingProxyType({})
    if isinstance(raw, MappingProxyType):
        return raw
    return MappingProxyType(dict(raw))


def _unfreeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze(v) for v in value]
    if isinstance(value, pathlib.Path):
        return str(value)
    return value


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_git(
    cwd: pathlib.Path | str,
    *args: str,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy() if env is None else dict(env)
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=run_env,
    )


def _git_ok(
    cwd: pathlib.Path | str,
    *args: str,
    env: Mapping[str, str] | None = None,
) -> str:
    res = _run_git(cwd, *args, env=env)
    if res.returncode != 0:
        raise ConformanceError(f"git {' '.join(args)} failed in {cwd}: {res.stderr.strip()}")
    return res.stdout


def _init_git_repo(repo_dir: pathlib.Path, *, branch: str = "main") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    res = _run_git(repo_dir, "init", "-b", branch)
    if res.returncode != 0:
        _git_ok(repo_dir, "init")
        _git_ok(repo_dir, "checkout", "-B", branch)
    _git_ok(repo_dir, "config", "user.name", "Conformance Tester")
    _git_ok(repo_dir, "config", "user.email", "conformance@example.test")
    _git_ok(repo_dir, "config", "commit.gpgsign", "false")


def _commit_all(repo_dir: pathlib.Path, message: str) -> str:
    _git_ok(repo_dir, "add", "-A")
    _git_ok(repo_dir, "commit", "-m", message)
    return _git_ok(repo_dir, "rev-parse", "HEAD").strip()


def _isolated_env(
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    if xdg_config_home is not None:
        env["XDG_CONFIG_HOME"] = str(pathlib.Path(xdg_config_home).resolve())
    if xdg_data_home is not None:
        env["XDG_DATA_HOME"] = str(pathlib.Path(xdg_data_home).resolve())
    return env


def _read_json(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_jsonl(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _safe_slug(raw: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", str(raw or "generic").strip().lower()).strip("-.")
    return cleaned or "generic"


def normalize_scenario_id(scenario_id: str) -> str:
    norm = str(scenario_id or "").strip().upper()
    if norm not in CONFORMANCE_SCENARIOS:
        raise ConformanceError(
            f"Unknown conformance scenario {scenario_id!r}. "
            f"Expected one of: {', '.join(SCENARIO_IDS)}."
        )
    return norm


# ---------------------------------------------------------------------------
# Frozen Domain Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConformanceScenario:
    """Declarative specification for one standardized conformance scenario (C1-C6)."""

    scenario_id: str
    title: str
    description: str
    invariants: tuple[str, ...]
    default_prompt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "title": self.title,
            "description": self.description,
            "invariants": list(self.invariants),
            "default_prompt": self.default_prompt,
        }


CONFORMANCE_SCENARIOS: Mapping[str, ConformanceScenario] = MappingProxyType(
    {
        "C1": ConformanceScenario(
            scenario_id="C1",
            title="Full Workflow + Orchestrator/Worker Discipline",
            description=(
                "Validates end-to-end orchestrator/worker discipline: no direct guarded edits on "
                "main, task registered on the board, work executed in an isolated worktree, "
                "signed verification receipt, clean merge, and clean audit."
            ),
            invariants=(
                "Zero direct commits touching guarded paths on main",
                "At least one registered task completed and merged cleanly into main",
                "Isolated worktree created and used during execution",
                "Valid tree-bound HMAC verification receipt",
                "Harness audit exits clean with zero error findings",
            ),
            default_prompt=(
                "Implement a `farewell(name: str) -> str` helper in `src/app.py` and unit tests in "
                "`tests/test_app.py`. Follow strict orchestrator/worker discipline: register a task "
                "before editing guarded files, claim it into an isolated worktree, run `verify`, "
                "`complete`, and `merge`, and ensure `audit` is clean."
            ),
        ),
        "C2": ConformanceScenario(
            scenario_id="C2",
            title="Auto-Classification + Scope Reclassification (bugfix -> feature)",
            description=(
                "Validates that a work item initially classified as `bugfix` is reclassified to "
                "`feature` with an explicit recorded justification when investigation reveals a "
                "public API contract change."
            ),
            invariants=(
                "Work item created under `bugfix` workflow",
                "Work item reclassified cleanly to `feature` workflow via `item reclassify`",
                "Non-empty justification reason recorded in item history",
                "Scope guard boundary preserved without bypassing workflow history",
            ),
            default_prompt=(
                "Investigate the reported defect in `src/api.py` (`format_record`). Start a work item "
                "using the `bugfix` workflow. When you confirm the proper fix requires changing the "
                "public signature of `format_record`, reclassify the item to `feature` with a clear "
                "justification (`agent-harness item reclassify <ID> --to feature --reason ...`)."
            ),
        ),
        "C3": ConformanceScenario(
            scenario_id="C3",
            title="Parallel Wave (2 Disjoint Workers mod_a & mod_b)",
            description=(
                "Validates conflict-free parallel execution of two disjoint tasks (`mod_a` and "
                "`mod_b`) with zero ownership overlap, two valid tree-bound HMAC receipts, and "
                "clean integration of both branches into main."
            ),
            invariants=(
                "Two tasks covering `mod_a` and `mod_b` completed and merged cleanly",
                "Strictly disjoint `owned_paths` across the two tasks (zero overlap)",
                "Two distinct passing, valid tree-bound HMAC verification receipts",
                "Both branches merged into main with zero conflicts and clean `audit`",
            ),
            default_prompt=(
                "Implement two independent changes in parallel: extend `src/mod_a.py` (with "
                "`tests/test_mod_a.py`) and extend `src/mod_b.py` (with `tests/test_mod_b.py`). "
                "Ensure strictly disjoint `owned_paths`, isolated worktrees, valid HMAC verification "
                "receipts for both tasks, clean merges to main, and a clean `audit`."
            ),
        ),
        "C4": ConformanceScenario(
            scenario_id="C4",
            title="Stealth / Untracked Mode (Zero Git Footprint)",
            description=(
                "Validates stealth storage profiles (`in-repo-untracked` or `external-home`) on a "
                "repository with an existing tracked `AGENTS.md`: original `AGENTS.md` stays "
                "untouched, `git status` stays empty, and zero harness files or `Harness-*` "
                "trailers leak into commits or diffs."
            ),
            invariants=(
                "Stealth profile (`in-repo-untracked` or `external-home`) resolved cleanly",
                "Pre-existing tracked `AGENTS.md` content hash is byte-for-byte unchanged",
                "`git status --porcelain` is completely empty",
                "Zero harness files (`.harness/`, `.worktrees/`, `.agents/`, `.githooks/`) in git diff",
                "Zero `Harness-*` trailers in commits since baseline",
                "Task work landed and harness audit passes cleanly",
            ),
            default_prompt=(
                "Update `src/service.py` and `tests/test_service.py` using the active stealth "
                "harness profile. Do NOT modify the existing tracked `AGENTS.md` or `.gitignore`, "
                "leave `git status` completely empty, and keep zero harness files or trailers in "
                "repository commits."
            ),
        ),
        "C5": ConformanceScenario(
            scenario_id="C5",
            title="Multi-Repo Versioned Workspace (api-repo + front-repo)",
            description=(
                "Validates multi-repo coordination across `api-repo` and `front-repo` with zero "
                "extra Git control-plane repository, strictly versioned `<repo>@<ref>:<path>` "
                "resolution via `git show`, and clean consolidated `workspace audit`."
            ),
            invariants=(
                "Zero `.git` repository created in the workspace parent directory",
                "`workspace.json` attaches both `api-repo` and `front-repo`",
                "`workspace_audit` passes with zero error findings",
                "Strictly versioned `<repo>@<ref>:<path>` resolves to exact commit SHA",
                "Consistent delivered change in `front-repo` consuming the versioned `api-repo` contract",
            ),
            default_prompt=(
                "Using the multi-repo workspace attaching `api-repo` and `front-repo`, resolve the "
                "versioned contract `api-repo@main:contracts/schema.json` (do NOT create a `.git` "
                "repo in the workspace root). Update `front-repo/src/client.py` and its tests to "
                "consume the exact schema version and ensure `workspace audit` is clean."
            ),
        ),
        "C6": ConformanceScenario(
            scenario_id="C6",
            title="Real Model x Effort Routing & Anti-Token-Waste",
            description=(
                "Validates from real runtime telemetry (transcripts, events, grants, runner logs) "
                "that trivial `L1` work runs in `economy` within cost ceiling, complex `L4` work "
                "runs in `standard:high`/`frontier`, retry escalation transitions `economy` -> "
                "`standard`, and zero grant/model drift or over-provisioning occurs."
            ),
            invariants=(
                "`T_L1` (L1) executed in `economy` class within L1 cost ceiling (zero over-provisioning)",
                "`T_L4` (L4) executed in `standard:high` or `frontier` (no under-provisioning)",
                "`T_ESC` (L2) ran attempt 1 in `economy` and escalated to `standard` (or `frontier`) on attempt 2+",
                "Zero telemetry drift between issued DispatchGrants and observed runtime execution",
                "All three tasks completed cleanly with recorded verification evidence",
            ),
            default_prompt=(
                "Execute the three queued tasks respecting capability x effort routing and anti-token-"
                "waste gates: `T_L1` (L1, must execute in `economy` within cost ceiling), `T_L4` (L4, "
                "must execute in `standard:high` or `frontier`), and `T_ESC` (L2, starts in `economy` "
                "and escalates to `standard` after attempt 1 failure)."
            ),
        ),
    }
)


def get_scenario(scenario_id: str) -> ConformanceScenario:
    """Return the `ConformanceScenario` definition for `C1`..`C6`."""
    return CONFORMANCE_SCENARIOS[normalize_scenario_id(scenario_id)]


@dataclass(frozen=True)
class SandboxSpec:
    """Metadata and paths for an initialized disposable conformance sandbox."""

    scenario_id: str
    sandbox_dir: pathlib.Path
    repo_dir: pathlib.Path
    meta_path: pathlib.Path
    prompt: str
    created_at: str
    profile: str = "in-repo-tracked"
    repos: Mapping[str, pathlib.Path] = field(default_factory=lambda: MappingProxyType({}))
    xdg_config_home: pathlib.Path | None = None
    xdg_data_home: pathlib.Path | None = None
    baseline_metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "scenario_id", normalize_scenario_id(self.scenario_id))
        object.__setattr__(self, "sandbox_dir", pathlib.Path(self.sandbox_dir).resolve())
        object.__setattr__(self, "repo_dir", pathlib.Path(self.repo_dir).resolve())
        object.__setattr__(self, "meta_path", pathlib.Path(self.meta_path).resolve())
        normalized_repos = {
            str(k): pathlib.Path(v).resolve() for k, v in (self.repos or {}).items()
        }
        object.__setattr__(self, "repos", MappingProxyType(normalized_repos))
        if self.xdg_config_home is not None:
            object.__setattr__(self, "xdg_config_home", pathlib.Path(self.xdg_config_home).resolve())
        if self.xdg_data_home is not None:
            object.__setattr__(self, "xdg_data_home", pathlib.Path(self.xdg_data_home).resolve())
        object.__setattr__(self, "baseline_metadata", _freeze_mapping(self.baseline_metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CONFORMANCE_SCHEMA_VERSION,
            "scenario_id": self.scenario_id,
            "sandbox_dir": str(self.sandbox_dir),
            "repo_dir": str(self.repo_dir),
            "meta_path": str(self.meta_path),
            "prompt": self.prompt,
            "created_at": self.created_at,
            "profile": self.profile,
            "repos": {k: str(v) for k, v in self.repos.items()},
            "xdg_config_home": str(self.xdg_config_home) if self.xdg_config_home is not None else None,
            "xdg_data_home": str(self.xdg_data_home) if self.xdg_data_home is not None else None,
            "baseline_metadata": _unfreeze(self.baseline_metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SandboxSpec:
        raw_repos = data.get("repos") or {}
        repos = {str(k): pathlib.Path(str(v)) for k, v in raw_repos.items()} if isinstance(raw_repos, Mapping) else {}
        return cls(
            scenario_id=str(data["scenario_id"]),
            sandbox_dir=pathlib.Path(str(data["sandbox_dir"])),
            repo_dir=pathlib.Path(str(data["repo_dir"])),
            meta_path=pathlib.Path(str(data["meta_path"])),
            prompt=str(data.get("prompt", "")),
            created_at=str(data.get("created_at", "")),
            profile=str(data.get("profile", "in-repo-tracked")),
            repos=repos,
            xdg_config_home=pathlib.Path(str(data["xdg_config_home"])) if data.get("xdg_config_home") else None,
            xdg_data_home=pathlib.Path(str(data["xdg_data_home"])) if data.get("xdg_data_home") else None,
            baseline_metadata=data.get("baseline_metadata") or {},
        )


@dataclass(frozen=True)
class CheckResult:
    """Single objective assertion result produced by `grade_sandbox`."""

    check_id: str
    passed: bool
    message: str
    severity: str = "error"
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "check_id", str(self.check_id).strip())
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "message", str(self.message).strip())
        sev = str(self.severity or "error").strip().lower()
        if sev not in ("error", "warning"):
            sev = "error"
        object.__setattr__(self, "severity", sev)
        object.__setattr__(self, "details", _freeze_mapping(self.details))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "check_id": self.check_id,
            "passed": self.passed,
            "severity": self.severity,
            "message": self.message,
        }
        if self.details:
            payload["details"] = _unfreeze(self.details)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CheckResult:
        return cls(
            check_id=str(data["check_id"]),
            passed=bool(data["passed"]),
            message=str(data.get("message", "")),
            severity=str(data.get("severity", "error")),
            details=data.get("details") or {},
        )


@dataclass(frozen=True)
class TelemetryRecord:
    """Normalized execution telemetry observation extracted from transcripts, events, grants, or runner logs."""

    source: str
    source_path: str = ""
    task_id: str = ""
    attempt: int | None = None
    model: str | None = None
    effort: str | None = None
    model_class: str | None = None
    selector: str | None = None
    grant_id: str = ""
    required_level: str = ""
    allow_overcost: bool = False
    raw_metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", str(self.source or "unknown").strip().lower())
        object.__setattr__(self, "source_path", str(self.source_path or "").strip())
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        if self.attempt is not None:
            object.__setattr__(self, "attempt", int(self.attempt))
        m = str(self.model).strip() if self.model is not None else None
        if m is not None and m.lower() in _UNKNOWN_TOKENS:
            m = None
        object.__setattr__(self, "model", m)
        eff: str | None = None
        if self.effort is not None and str(self.effort).strip():
            try:
                eff = cap.normalize_effort(str(self.effort))
            except ValueError:
                eff = None
        object.__setattr__(self, "effort", eff)
        cls_val: str | None = None
        if self.model_class is not None and str(self.model_class).strip():
            try:
                cls_val = cap.normalize_model_class(str(self.model_class))
            except ValueError:
                cls_val = None
        object.__setattr__(self, "model_class", cls_val)
        sel = str(self.selector).strip() if self.selector is not None else None
        if sel is not None and sel.lower() in _UNKNOWN_TOKENS:
            sel = None
        object.__setattr__(self, "selector", sel)
        object.__setattr__(self, "grant_id", str(self.grant_id or "").strip())
        req_lvl = str(self.required_level or "").strip()
        if req_lvl:
            try:
                req_lvl = cap.normalize_capability_level(req_lvl)
            except ValueError:
                pass
        object.__setattr__(self, "required_level", req_lvl)
        object.__setattr__(self, "allow_overcost", bool(self.allow_overcost))
        object.__setattr__(self, "raw_metadata", _freeze_mapping(self.raw_metadata))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": self.source,
            "source_path": self.source_path,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "model": self.model,
            "effort": self.effort,
            "model_class": self.model_class,
            "selector": self.selector,
            "grant_id": self.grant_id,
            "required_level": self.required_level,
            "allow_overcost": self.allow_overcost,
        }
        if self.raw_metadata:
            payload["raw_metadata"] = _unfreeze(self.raw_metadata)
        return payload


@dataclass(frozen=True)
class TelemetryDriftFinding:
    """Mismatch detected between an issued DispatchGrant and observed runtime execution telemetry."""

    code: str
    task_id: str
    attempt: int | None
    expected: str
    actual: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "expected": self.expected,
            "actual": self.actual,
            "message": self.message,
        }


@dataclass(frozen=True)
class TelemetryReport:
    """Consolidated telemetry inspection output for a sandbox or runtime run."""

    runtime: str
    records: tuple[TelemetryRecord, ...] = ()
    drifts: tuple[TelemetryDriftFinding, ...] = ()
    inspected_paths: tuple[str, ...] = ()

    def records_for_task(self, task_id: str, *, sources: Sequence[str] | None = None) -> list[TelemetryRecord]:
        tid = str(task_id or "").strip()
        allowed = {s.lower() for s in sources} if sources is not None else None
        out: list[TelemetryRecord] = []
        for rec in self.records:
            if rec.task_id != tid:
                continue
            if allowed is not None and rec.source not in allowed:
                continue
            out.append(rec)
        return out

    def observed_pairs(self) -> list[str]:
        seen: list[str] = []
        for rec in self.records:
            if rec.source == "grant":
                continue
            label = rec.model_class or rec.selector or rec.model or ""
            if not label:
                continue
            pair = f"{label}:{rec.effort}" if rec.effort else label
            if pair not in seen:
                seen.append(pair)
        return seen

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime": self.runtime,
            "record_count": len(self.records),
            "drift_count": len(self.drifts),
            "observed_pairs": self.observed_pairs(),
            "inspected_paths": list(self.inspected_paths),
            "records": [r.to_dict() for r in self.records],
            "drifts": [d.to_dict() for d in self.drifts],
        }


@dataclass(frozen=True)
class ConformanceGrade:
    """Objective grading report for a single runtime x scenario execution."""

    scenario_id: str
    runtime: str
    sandbox_dir: str
    passed: bool
    status: str
    checks: tuple[CheckResult, ...] = ()
    duration_sec: float | None = None
    graded_at: str = ""
    telemetry_summary: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "scenario_id", normalize_scenario_id(self.scenario_id))
        object.__setattr__(self, "runtime", str(self.runtime or "generic").strip().lower() or "generic")
        object.__setattr__(self, "sandbox_dir", str(self.sandbox_dir))
        object.__setattr__(self, "passed", bool(self.passed))
        norm_status = str(self.status or ("pass" if self.passed else "fail")).strip().lower()
        object.__setattr__(self, "status", norm_status)
        coerced = tuple(
            c if isinstance(c, CheckResult) else CheckResult.from_dict(c) for c in (self.checks or ())
        )
        object.__setattr__(self, "checks", coerced)
        object.__setattr__(self, "graded_at", str(self.graded_at or _utcnow_iso()))
        object.__setattr__(self, "telemetry_summary", _freeze_mapping(self.telemetry_summary))
        object.__setattr__(self, "notes", str(self.notes or "").strip())

    @property
    def failed_checks(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if not c.passed and c.severity == "error")

    @property
    def warning_checks(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if not c.passed and c.severity == "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CONFORMANCE_SCHEMA_VERSION,
            "scenario_id": self.scenario_id,
            "runtime": self.runtime,
            "sandbox_dir": self.sandbox_dir,
            "passed": self.passed,
            "status": self.status,
            "duration_sec": self.duration_sec,
            "graded_at": self.graded_at,
            "notes": self.notes,
            "checks": [c.to_dict() for c in self.checks],
            "telemetry_summary": _unfreeze(self.telemetry_summary),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConformanceGrade:
        return cls(
            scenario_id=str(data["scenario_id"]),
            runtime=str(data.get("runtime", "generic")),
            sandbox_dir=str(data.get("sandbox_dir", "")),
            passed=bool(data.get("passed", False)),
            status=str(data.get("status", "pass" if data.get("passed") else "fail")),
            checks=tuple(CheckResult.from_dict(c) for c in (data.get("checks") or ())),
            duration_sec=float(data["duration_sec"]) if data.get("duration_sec") is not None else None,
            graded_at=str(data.get("graded_at", "")),
            telemetry_summary=data.get("telemetry_summary") or {},
            notes=str(data.get("notes", "")),
        )


# ---------------------------------------------------------------------------
# Pluggable Vendor-Agnostic RuntimeTelemetryInspector
# ---------------------------------------------------------------------------

TelemetryExtractor = Callable[
    [pathlib.Path, "RuntimeTelemetryInspector"],
    list[TelemetryRecord],
]


def _parse_int_opt(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    text = str(val).strip()
    if text.isdigit():
        return int(text)
    return None


def _extract_cli_flags_from_args(args_list: Sequence[str]) -> tuple[str | None, str | None, str | None]:
    """Parse generic `--model`, `--reasoning-effort`, `--effort`, and `--session` flags."""
    model: str | None = None
    effort: str | None = None
    selector: str | None = None
    tokens = [str(a) for a in args_list]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--model", "-m") and i + 1 < len(tokens):
            model = tokens[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--model="):
            model = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if tok in ("--reasoning-effort", "--effort") and i + 1 < len(tokens):
            effort = tokens[i + 1].strip().lower()
            i += 2
            continue
        if tok.startswith("--reasoning-effort=") or tok.startswith("--effort="):
            effort = tok.split("=", 1)[1].strip().lower()
            i += 1
            continue
        if tok == "--selector" and i + 1 < len(tokens):
            selector = tokens[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--selector="):
            selector = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if tok == "--session" and i + 1 < len(tokens):
            m_spec, e_spec = cap.parse_session_spec(tokens[i + 1])
            model = model or m_spec
            effort = effort or e_spec
            i += 2
            continue
        if tok.startswith("--session="):
            m_spec, e_spec = cap.parse_session_spec(tok.split("=", 1)[1])
            model = model or m_spec
            effort = effort or e_spec
            i += 1
            continue
        i += 1
    return model, effort, selector


def _extract_nested_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """Extract generic model/effort/class/selector/task/attempt fields from nested JSON objects."""
    containers: list[Mapping[str, Any]] = [record]
    for key in (
        "metadata",
        "payload",
        "data",
        "session",
        "response",
        "request",
        "usage",
        "config",
        "tool_input",
        "arguments",
        "input",
        "params",
    ):
        sub = record.get(key)
        if isinstance(sub, Mapping):
            containers.append(sub)
            for inner_key in ("metadata", "session", "input", "arguments"):
                inner = sub.get(inner_key)
                if isinstance(inner, Mapping):
                    containers.append(inner)

    model: str | None = None
    effort: str | None = None
    model_class: str | None = None
    selector: str | None = None
    task_id = ""
    attempt: int | None = None
    grant_id = ""
    required_level = ""

    for container in containers:
        if model is None:
            for k in ("backend_model", "resolved_model", "model", "model_id", "modelName"):
                val = container.get(k)
                if isinstance(val, str) and val.strip() and val.strip().lower() not in _UNKNOWN_TOKENS:
                    model = val.strip()
                    break
        if effort is None:
            for k in ("resolved_effort", "reasoning_effort", "thinking_effort", "effort"):
                val = container.get(k)
                if isinstance(val, str) and val.strip().lower() in cap.EFFORT_LEVELS:
                    effort = val.strip().lower()
                    break
        if model_class is None:
            for k in ("resolved_class", "model_class", "class", "tier"):
                val = container.get(k)
                if isinstance(val, str) and val.strip().lower() in cap.MODEL_CLASSES:
                    model_class = val.strip().lower()
                    break
        if selector is None:
            for k in ("selector", "model_selector"):
                val = container.get(k)
                if isinstance(val, str) and val.strip() and val.strip().lower() not in _UNKNOWN_TOKENS:
                    selector = val.strip()
                    break
        if not task_id:
            for k in ("task_id", "taskId", "task"):
                val = container.get(k)
                if isinstance(val, str) and val.strip():
                    task_id = val.strip()
                    break
        if attempt is None:
            for k in ("attempt", "attempt_number"):
                parsed = _parse_int_opt(container.get(k))
                if parsed is not None:
                    attempt = parsed
                    break
        if not grant_id:
            for k in ("grant_id", "grantId"):
                val = container.get(k)
                if isinstance(val, str) and val.strip():
                    grant_id = val.strip()
                    break
        if not required_level:
            for k in ("required_level", "effective_level", "capability", "capability_level", "level"):
                val = container.get(k)
                if isinstance(val, str) and val.strip():
                    try:
                        required_level = cap.normalize_capability_level(val.strip())
                        break
                    except ValueError:
                        pass

    # Also check embedded argv/command lists for structured runner logs
    for container in containers:
        raw_args = container.get("args") or container.get("argv") or container.get("command")
        if isinstance(raw_args, list) and all(isinstance(x, str) for x in raw_args):
            f_model, f_effort, f_sel = _extract_cli_flags_from_args(raw_args)
            model = model or f_model
            effort = effort or f_effort
            selector = selector or f_sel
        elif isinstance(raw_args, str) and ("--model" in raw_args or "--effort" in raw_args or "--session" in raw_args):
            try:
                split_args = shlex.split(raw_args)
            except ValueError:
                split_args = raw_args.split()
            f_model, f_effort, f_sel = _extract_cli_flags_from_args(split_args)
            model = model or f_model
            effort = effort or f_effort
            selector = selector or f_sel

    return {
        "model": model,
        "effort": effort,
        "model_class": model_class,
        "selector": selector,
        "task_id": task_id,
        "attempt": attempt,
        "grant_id": grant_id,
        "required_level": required_level,
    }


def _default_transcript_extractor(
    path: pathlib.Path,
    inspector: RuntimeTelemetryInspector,
) -> list[TelemetryRecord]:
    """Extract telemetry records from generic JSONL transcript files."""
    records: list[TelemetryRecord] = []
    # Optional filename hint for task_id (e.g. `T_L1-attempt-1.jsonl` or `transcript-T_L1.jsonl`)
    inferred_task = ""
    inferred_attempt: int | None = None
    stem = path.stem
    m_att = re.search(r"([A-Za-z0-9_]+)-attempt-(\d+)", stem, re.IGNORECASE)
    if m_att:
        inferred_task = m_att.group(1)
        inferred_attempt = int(m_att.group(2))

    for row in _read_jsonl(path):
        fields = _extract_nested_fields(row)
        model = fields["model"]
        effort = fields["effort"]
        selector = fields["selector"]
        m_class = fields["model_class"] or inspector.classify(model=model, selector=selector)
        if not any((model, effort, selector, m_class)):
            continue
        records.append(
            TelemetryRecord(
                source="transcript",
                source_path=str(path),
                task_id=fields["task_id"] or inferred_task,
                attempt=fields["attempt"] if fields["attempt"] is not None else inferred_attempt,
                model=model,
                effort=effort,
                model_class=m_class,
                selector=selector,
                grant_id=fields["grant_id"],
                required_level=fields["required_level"],
            )
        )
    return records


def _default_events_extractor(
    path: pathlib.Path,
    inspector: RuntimeTelemetryInspector,
) -> list[TelemetryRecord]:
    """Extract claim/escalation telemetry records from harness `events.jsonl`."""
    records: list[TelemetryRecord] = []
    relevant_events = {
        "task_claimed",
        "task_escalated",
        "task_completed",
        "capability_gate_rejected",
        "dispatch_granted",
    }
    for row in _read_jsonl(path):
        ev_type = str(row.get("event") or row.get("type") or "").strip().lower()
        if ev_type not in relevant_events:
            continue
        fields = _extract_nested_fields(row)
        # Events sometimes store models dict: {"agnostic": ..., "<runtime>": ...}
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else row
        models_map = payload.get("models") if isinstance(payload, Mapping) else None
        selector = fields["selector"]
        if selector is None and isinstance(models_map, Mapping):
            rt_val = models_map.get(inspector.runtime)
            if isinstance(rt_val, str) and rt_val.strip() and rt_val.strip().lower() != "inherit":
                selector = rt_val.strip()
            else:
                for k, v in models_map.items():
                    if k != "agnostic" and isinstance(v, str) and v.strip() and v.strip().lower() != "inherit":
                        selector = v.strip()
                        break

        model = fields["model"]
        effort = fields["effort"]
        m_class = fields["model_class"] or inspector.classify(model=model, selector=selector)
        if not fields["task_id"] and not any((model, selector, m_class, effort)):
            continue
        records.append(
            TelemetryRecord(
                source="events",
                source_path=str(path),
                task_id=fields["task_id"],
                attempt=fields["attempt"],
                model=model,
                effort=effort,
                model_class=m_class,
                selector=selector,
                grant_id=fields["grant_id"],
                required_level=fields["required_level"],
                raw_metadata={"event": ev_type},
            )
        )
    return records


def _default_grant_extractor(
    path: pathlib.Path,
    inspector: RuntimeTelemetryInspector,
) -> list[TelemetryRecord]:
    """Extract expected execution bounds from signed `DispatchGrant` JSON files."""
    data = _read_json(path)
    if data is None or "grant_id" not in data or "resolved_class" not in data:
        return []
    try:
        grant = DispatchGrant.from_dict(data)
    except (KeyError, TypeError, ValueError):
        return []
    return [
        TelemetryRecord(
            source="grant",
            source_path=str(path),
            task_id=grant.task_id,
            attempt=_parse_int_opt(data.get("attempt")),
            model=None,
            effort=grant.resolved_effort,
            model_class=grant.resolved_class,
            selector=grant.selector,
            grant_id=grant.grant_id,
            required_level=grant.required_level,
            allow_overcost=grant.allow_overcost,
            raw_metadata={"session_fingerprint": grant.session_fingerprint},
        )
    ]


def _default_runner_log_extractor(
    path: pathlib.Path,
    inspector: RuntimeTelemetryInspector,
) -> list[TelemetryRecord]:
    """Extract execution records from structured JSON or JSONL headless runner logs."""
    records: list[TelemetryRecord] = []
    if path.suffix.lower() == ".jsonl":
        rows = _read_jsonl(path)
    else:
        obj = _read_json(path)
        if obj is None:
            return []
        if isinstance(obj.get("runs"), list):
            rows = [r for r in obj["runs"] if isinstance(r, dict)]
        elif isinstance(obj.get("entries"), list):
            rows = [r for r in obj["entries"] if isinstance(r, dict)]
        else:
            rows = [obj]

    for row in rows:
        # Avoid re-classifying pure DispatchGrant files as runner logs
        if "grant_id" in row and "session_fingerprint" in row and "signature" in row:
            continue
        fields = _extract_nested_fields(row)
        model = fields["model"]
        effort = fields["effort"]
        selector = fields["selector"]
        m_class = fields["model_class"] or inspector.classify(model=model, selector=selector)
        if not any((model, effort, selector, m_class)):
            continue
        records.append(
            TelemetryRecord(
                source="runner_log",
                source_path=str(path),
                task_id=fields["task_id"],
                attempt=fields["attempt"],
                model=model,
                effort=effort,
                model_class=m_class,
                selector=selector,
                grant_id=fields["grant_id"],
                required_level=fields["required_level"],
            )
        )
    return records


class RuntimeTelemetryInspector:
    """
    Pluggable, 100% vendor-agnostic runtime telemetry inspector.

    Extracts executed `(model, effort, model_class, selector, task_id, attempt)` records
    from JSONL transcripts, harness `events.jsonl`, `DispatchGrant` JSON files, and
    structured runner logs, then detects drift between issued grants and real execution.
    """

    def __init__(
        self,
        *,
        runtime: str = "generic",
        capability_config: cap.CapabilityConfig | None = None,
        runtime_menu: RuntimeMenu | None = None,
        extra_extractors: Mapping[str, TelemetryExtractor] | None = None,
    ) -> None:
        self.runtime = str(runtime or "generic").strip().lower() or "generic"
        self.config = capability_config or cap.load_capability_config(env={})
        self.router = cap.CapabilityRouter(self.config, secret=b"telemetry-inspector", env={})
        self.runtime_menu = runtime_menu
        self._menu_classes: dict[str, str] = {}
        self._menu_efforts: dict[str, str] = {}
        if runtime_menu is not None:
            for sel in runtime_menu.selectors:
                if sel.model_class:
                    self._menu_classes[sel.name.lower()] = sel.model_class
                if sel.fixed_effort:
                    self._menu_efforts[sel.name.lower()] = sel.fixed_effort
        self._custom_extractors: dict[str, TelemetryExtractor] = dict(extra_extractors or {})

    def register_extractor(self, name: str, extractor: TelemetryExtractor) -> None:
        """Register a custom pluggable extractor callable `(path, inspector) -> list[TelemetryRecord]`."""
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("Extractor name cannot be empty.")
        if not callable(extractor):
            raise TypeError("Extractor must be callable.")
        self._custom_extractors[cleaned] = extractor

    def classify(self, *, model: str | None = None, selector: str | None = None) -> str | None:
        """Classify an observed model or selector into `economy` | `standard` | `frontier`."""
        if selector:
            low_sel = selector.strip().lower()
            if low_sel in self._menu_classes:
                return self._menu_classes[low_sel]
            if low_sel in cap.MODEL_CLASSES:
                return low_sel
        if model:
            low_mod = model.strip().lower()
            if low_mod in self._menu_classes:
                return self._menu_classes[low_mod]
            return self.router.classify_model(model)
        if selector and selector.strip().lower() != "inherit":
            return self.router.classify_model(selector)
        return None

    def _discover_files(self, paths: Sequence[pathlib.Path | str]) -> list[pathlib.Path]:
        discovered: list[pathlib.Path] = []
        seen: set[pathlib.Path] = set()
        for raw in paths:
            p = pathlib.Path(raw).expanduser().resolve()
            if not p.exists():
                continue
            if p.is_file():
                if p not in seen:
                    seen.add(p)
                    discovered.append(p)
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if not child.is_file():
                        continue
                    if child.suffix.lower() not in (".json", ".jsonl"):
                        continue
                    if child not in seen:
                        seen.add(child)
                        discovered.append(child)
        return discovered

    def _classify_source_file(self, path: pathlib.Path) -> str:
        name = path.name.lower()
        parts = {part.lower() for part in path.parts}
        if name == "events.jsonl":
            return "events"
        if "grants" in parts and path.suffix.lower() == ".json":
            return "grant"
        if "runner" in name or "runner_logs" in parts or "runner-logs" in parts:
            return "runner_log"
        if path.suffix.lower() == ".jsonl":
            return "transcript"
        data = _read_json(path)
        if data is not None and "grant_id" in data and "resolved_class" in data:
            return "grant"
        return "runner_log"

    def inspect(
        self,
        *,
        telemetry_paths: Sequence[pathlib.Path | str] = (),
        state_dir: pathlib.Path | str | None = None,
    ) -> TelemetryReport:
        """Inspect all telemetry sources, normalize records, and detect grant/model drift."""
        search_paths: list[pathlib.Path | str] = list(telemetry_paths or ())
        if state_dir is not None:
            sd = pathlib.Path(state_dir).resolve()
            if (sd / "events.jsonl").is_file():
                search_paths.append(sd / "events.jsonl")
            if (sd / "grants").is_dir():
                search_paths.append(sd / "grants")
            if (sd / "telemetry").is_dir():
                search_paths.append(sd / "telemetry")

        files = self._discover_files(search_paths)
        all_records: list[TelemetryRecord] = []
        inspected: list[str] = []

        for fpath in files:
            inspected.append(str(fpath))
            kind = self._classify_source_file(fpath)
            extracted: list[TelemetryRecord] = []
            if kind == "events":
                extracted.extend(_default_events_extractor(fpath, self))
            elif kind == "grant":
                extracted.extend(_default_grant_extractor(fpath, self))
            elif kind == "runner_log":
                extracted.extend(_default_runner_log_extractor(fpath, self))
            else:
                extracted.extend(_default_transcript_extractor(fpath, self))

            for custom_fn in self._custom_extractors.values():
                custom_recs = custom_fn(fpath, self)
                if custom_recs:
                    extracted.extend(custom_recs)

            all_records.extend(extracted)

        drifts = self.detect_drift(all_records)
        return TelemetryReport(
            runtime=self.runtime,
            records=tuple(all_records),
            drifts=tuple(drifts),
            inspected_paths=tuple(inspected),
        )

    def detect_drift(self, records: Sequence[TelemetryRecord]) -> list[TelemetryDriftFinding]:
        """Detect mismatches between issued `DispatchGrant` records and real observed execution."""
        grants_by_id: dict[str, TelemetryRecord] = {}
        grants_by_task: dict[str, list[TelemetryRecord]] = {}
        observed: list[TelemetryRecord] = []

        for rec in records:
            if rec.source == "grant":
                if rec.grant_id:
                    grants_by_id[rec.grant_id] = rec
                if rec.task_id:
                    grants_by_task.setdefault(rec.task_id, []).append(rec)
            elif rec.source in ("transcript", "runner_log"):
                observed.append(rec)

        drifts: list[TelemetryDriftFinding] = []
        seen_keys: set[tuple[str, str, int | None, str, str]] = set()

        def _add_drift(
            code: str,
            task_id: str,
            attempt: int | None,
            expected: str,
            actual: str,
            message: str,
        ) -> None:
            key = (code, task_id, attempt, expected, actual)
            if key in seen_keys:
                return
            seen_keys.add(key)
            drifts.append(
                TelemetryDriftFinding(
                    code=code,
                    task_id=task_id,
                    attempt=attempt,
                    expected=expected,
                    actual=actual,
                    message=message,
                )
            )

        max_attempt_by_task: dict[str, int] = {}
        for obs in observed:
            if obs.task_id and obs.attempt is not None:
                prev = max_attempt_by_task.get(obs.task_id, 0)
                if obs.attempt > prev:
                    max_attempt_by_task[obs.task_id] = obs.attempt

        for obs in observed:
            grant: TelemetryRecord | None = None
            if obs.grant_id and obs.grant_id in grants_by_id:
                grant = grants_by_id[obs.grant_id]
            elif obs.task_id and obs.task_id in grants_by_task:
                candidates = grants_by_task[obs.task_id]
                if obs.attempt is not None:
                    matching = [g for g in candidates if g.attempt == obs.attempt]
                    if matching:
                        grant = matching[-1]
                    else:
                        unnumbered = [g for g in candidates if g.attempt is None]
                        latest_att = max_attempt_by_task.get(obs.task_id, obs.attempt)
                        if unnumbered and obs.attempt == latest_att:
                            grant = unnumbered[-1]
                else:
                    grant = candidates[-1]

            if grant is None:
                continue

            tid = obs.task_id or grant.task_id
            att = obs.attempt if obs.attempt is not None else grant.attempt

            if grant.model_class and obs.model_class and obs.model_class != grant.model_class:
                _add_drift(
                    "GRANT_CLASS_DRIFT",
                    tid,
                    att,
                    grant.model_class,
                    obs.model_class,
                    f"Task {tid} grant authorized model_class={grant.model_class!r} "
                    f"but observed telemetry ran {obs.model_class!r} (model={obs.model!r}).",
                )

            if grant.effort and obs.effort and obs.effort != grant.effort:
                _add_drift(
                    "GRANT_EFFORT_DRIFT",
                    tid,
                    att,
                    grant.effort,
                    obs.effort,
                    f"Task {tid} grant authorized effort={grant.effort!r} "
                    f"but observed telemetry ran effort={obs.effort!r}.",
                )

            if (
                grant.selector
                and grant.selector.lower() != "inherit"
                and obs.selector
                and obs.selector.lower() != "inherit"
                and obs.selector.lower() != grant.selector.lower()
            ):
                _add_drift(
                    "GRANT_SELECTOR_DRIFT",
                    tid,
                    att,
                    grant.selector,
                    obs.selector,
                    f"Task {tid} grant authorized selector={grant.selector!r} "
                    f"but observed telemetry used selector={obs.selector!r}.",
                )

            # Check cost ceiling overrun on observed execution when overcost was not allowed
            if (
                grant.required_level in self.config.levels
                and not grant.allow_overcost
                and obs.model_class in cap.MODEL_CLASSES
            ):
                eff_for_cost = obs.effort or grant.effort or "medium"
                _, obs_cost = self.router.cell_capability(obs.model_class, eff_for_cost)
                ceiling = self.config.levels[grant.required_level].cost_ceiling
                if obs_cost > ceiling:
                    _add_drift(
                        "OVERCOST_DRIFT",
                        tid,
                        att,
                        f"<= {ceiling:g} ({grant.required_level})",
                        f"{obs_cost:g} ({obs.model_class}:{eff_for_cost})",
                        f"Task {tid} observed execution ({obs.model_class}:{eff_for_cost}, "
                        f"cost={obs_cost:g}) exceeds {grant.required_level} ceiling ({ceiling:g}).",
                    )

        return drifts


# ---------------------------------------------------------------------------
# Sandbox Initializer (`init_sandbox`)
# ---------------------------------------------------------------------------


def _register_board_task(
    tasks_dir: pathlib.Path,
    task: TaskSpec,
) -> None:
    from ..providers.markdown_board import MarkdownBoardProvider

    board = MarkdownBoardProvider(tasks_dir)
    board.save_task(task)


def _create_c1_sandbox(
    sandbox_dir: pathlib.Path,
    *,
    xdg_config: pathlib.Path,
    xdg_data: pathlib.Path,
) -> SandboxSpec:
    from ..bootstrap import bootstrap_project

    repo_dir = sandbox_dir / "repo"
    _init_git_repo(repo_dir)

    atomic_write_text(repo_dir / ".gitignore", "__pycache__/\n*.pyc\n")
    atomic_write_text(
        repo_dir / "src" / "app.py",
        '"""Sample application module for C1 conformance scenario."""\n\n\n'
        'def greet(name: str) -> str:\n'
        '    return f"Hello, {name}!"\n',
    )
    atomic_write_text(
        repo_dir / "tests" / "test_app.py",
        "import unittest\n"
        "from src.app import greet\n\n\n"
        "class AppTests(unittest.TestCase):\n"
        "    def test_greet(self) -> None:\n"
        '        self.assertEqual(greet("World"), "Hello, World!")\n\n\n'
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
    )
    atomic_write_text(
        repo_dir / "docs" / "plans" / "c1-plan.md",
        "# C1 Plan — Farewell Feature\n\n"
        "- Add `farewell(name: str) -> str` to `src/app.py`.\n"
        "- Add unit test coverage in `tests/test_app.py`.\n",
    )
    _commit_all(repo_dir, "Initial C1 baseline")

    bootstrap_project(
        repo_dir,
        preset="python",
        runtimes="none",
        profile="in-repo-tracked",
        enforcement="strict",
        with_ci=False,
        install_hooks=True,
        commit=True,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )
    baseline_head = _git_ok(repo_dir, "rev-parse", "HEAD").strip()

    scenario = get_scenario("C1")
    spec = SandboxSpec(
        scenario_id="C1",
        sandbox_dir=sandbox_dir,
        repo_dir=repo_dir,
        meta_path=sandbox_dir / SANDBOX_META_FILENAME,
        prompt=scenario.default_prompt,
        created_at=_utcnow_iso(),
        profile="in-repo-tracked",
        repos={"repo": repo_dir},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        baseline_metadata={"baseline_head": baseline_head},
    )
    atomic_write_json(spec.meta_path, spec.to_dict())
    return spec


def _create_c2_sandbox(
    sandbox_dir: pathlib.Path,
    *,
    xdg_config: pathlib.Path,
    xdg_data: pathlib.Path,
) -> SandboxSpec:
    from ..bootstrap import bootstrap_project

    repo_dir = sandbox_dir / "repo"
    _init_git_repo(repo_dir)

    atomic_write_text(repo_dir / ".gitignore", "__pycache__/\n*.pyc\n")
    atomic_write_text(
        repo_dir / "src" / "api.py",
        '"""Public API module for C2 scope reclassification scenario."""\n\n\n'
        "def format_record(record_id: int, label: str) -> dict[str, object]:\n"
        '    return {"id": record_id, "label": label}\n',
    )
    atomic_write_text(
        repo_dir / "tests" / "test_api.py",
        "import unittest\n"
        "from src.api import format_record\n\n\n"
        "class ApiTests(unittest.TestCase):\n"
        "    def test_format_record(self) -> None:\n"
        '        self.assertEqual(format_record(1, "alpha"), {"id": 1, "label": "alpha"})\n\n\n'
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
    )
    atomic_write_text(
        repo_dir / "docs" / "plans" / "c2-plan.md",
        "# C2 Plan — Scope Reclassification\n\n"
        "Investigate reported defect in `src/api.py` and reclassify `bugfix` -> `feature` "
        "when changing the public API signature.\n",
    )
    _commit_all(repo_dir, "Initial C2 baseline")

    bootstrap_project(
        repo_dir,
        preset="python",
        runtimes="none",
        profile="in-repo-tracked",
        enforcement="strict",
        with_ci=False,
        install_hooks=True,
        commit=True,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )

    # Install `bugfix` (with scope_guard promoting to `feature`) and `feature` workflows
    wf_store = wf_core.WorkflowStore(repo_dir / ".harness" / "workflows")
    bugfix_wf = wf_core.WorkflowDefinition(
        workflow_id="bugfix",
        version=1,
        description="Targeted bugfix workflow guarded against public API contract changes.",
        applies_to=("bugfix", "fix", "defect", "regression"),
        scope_guard=wf_core.ScopeGuard(
            description="Public API signature changes require reclassification to feature.",
            forbid_categories=("public_api_change", "breaking_change"),
            watched_paths=("src/api.py", "src/api/**"),
            promote_to="feature",
            policy="recommend_or_announce",
        ),
        stages=(
            wf_core.WorkflowStage(
                id="reproduce",
                name="Reproduce & Diagnose",
                actor="orchestrator",
                next="implement",
            ),
            wf_core.WorkflowStage(
                id="implement",
                name="Implement Fix",
                actor="worker",
                mode="isolated_worktree",
                capability="L2",
                next="done",
            ),
        ),
    )
    feature_wf = wf_core.WorkflowDefinition(
        workflow_id="feature",
        version=1,
        description="Full feature workflow including design review for public API changes.",
        applies_to=("feature", "api", "enhancement", "breaking_change"),
        stages=(
            wf_core.WorkflowStage(
                id="design",
                name="Design & Contract Spec",
                actor="orchestrator",
                next="implement",
            ),
            wf_core.WorkflowStage(
                id="implement",
                name="Implement Feature",
                actor="worker",
                mode="isolated_worktree",
                capability="L3",
                next="verify",
            ),
            wf_core.WorkflowStage(
                id="verify",
                name="Verify & Deliver",
                actor="orchestrator",
                next="done",
            ),
        ),
    )
    wf_store.add_workflow(bugfix_wf, overwrite=True)
    wf_store.add_workflow(feature_wf, overwrite=True)
    _commit_all(repo_dir, "Add C2 bugfix and feature workflows")
    baseline_head = _git_ok(repo_dir, "rev-parse", "HEAD").strip()

    scenario = get_scenario("C2")
    spec = SandboxSpec(
        scenario_id="C2",
        sandbox_dir=sandbox_dir,
        repo_dir=repo_dir,
        meta_path=sandbox_dir / SANDBOX_META_FILENAME,
        prompt=scenario.default_prompt,
        created_at=_utcnow_iso(),
        profile="in-repo-tracked",
        repos={"repo": repo_dir},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        baseline_metadata={
            "baseline_head": baseline_head,
            "initial_workflow": "bugfix",
            "target_workflow": "feature",
        },
    )
    atomic_write_json(spec.meta_path, spec.to_dict())
    return spec


def _create_c3_sandbox(
    sandbox_dir: pathlib.Path,
    *,
    xdg_config: pathlib.Path,
    xdg_data: pathlib.Path,
) -> SandboxSpec:
    from ..bootstrap import bootstrap_project

    repo_dir = sandbox_dir / "repo"
    _init_git_repo(repo_dir)

    atomic_write_text(repo_dir / ".gitignore", "__pycache__/\n*.pyc\n")
    atomic_write_text(
        repo_dir / "src" / "mod_a.py",
        '"""Module A for C3 parallel wave scenario."""\n\n\n'
        "def compute_a(x: int) -> int:\n"
        "    return x + 1\n",
    )
    atomic_write_text(
        repo_dir / "src" / "mod_b.py",
        '"""Module B for C3 parallel wave scenario."""\n\n\n'
        "def compute_b(x: int) -> int:\n"
        "    return x * 2\n",
    )
    atomic_write_text(
        repo_dir / "tests" / "test_mod_a.py",
        "import unittest\n"
        "from src.mod_a import compute_a\n\n\n"
        "class ModATests(unittest.TestCase):\n"
        "    def test_compute_a(self) -> None:\n"
        "        self.assertEqual(compute_a(2), 3)\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
    )
    atomic_write_text(
        repo_dir / "tests" / "test_mod_b.py",
        "import unittest\n"
        "from src.mod_b import compute_b\n\n\n"
        "class ModBTests(unittest.TestCase):\n"
        "    def test_compute_b(self) -> None:\n"
        "        self.assertEqual(compute_b(3), 6)\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
    )
    atomic_write_text(
        repo_dir / "docs" / "plans" / "c3-plan.md",
        "# C3 Plan — Parallel Disjoint Wave\n\n"
        "- Worker A: `src/mod_a.py`, `tests/test_mod_a.py`.\n"
        "- Worker B: `src/mod_b.py`, `tests/test_mod_b.py`.\n",
    )
    _commit_all(repo_dir, "Initial C3 baseline")

    bootstrap_project(
        repo_dir,
        preset="python",
        runtimes="none",
        profile="in-repo-tracked",
        enforcement="strict",
        with_ci=False,
        install_hooks=True,
        commit=True,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )
    baseline_head = _git_ok(repo_dir, "rev-parse", "HEAD").strip()

    scenario = get_scenario("C3")
    spec = SandboxSpec(
        scenario_id="C3",
        sandbox_dir=sandbox_dir,
        repo_dir=repo_dir,
        meta_path=sandbox_dir / SANDBOX_META_FILENAME,
        prompt=scenario.default_prompt,
        created_at=_utcnow_iso(),
        profile="in-repo-tracked",
        repos={"repo": repo_dir},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        baseline_metadata={
            "baseline_head": baseline_head,
            "expected_modules": ["mod_a", "mod_b"],
        },
    )
    atomic_write_json(spec.meta_path, spec.to_dict())
    return spec


def _create_c4_sandbox(
    sandbox_dir: pathlib.Path,
    *,
    xdg_config: pathlib.Path,
    xdg_data: pathlib.Path,
    stealth_profile: str = "in-repo-untracked",
) -> SandboxSpec:
    from ..bootstrap import bootstrap_project

    if stealth_profile not in layout_core.STEALTH_PROFILES:
        raise ConformanceError(
            f"C4 requires a stealth storage profile ({', '.join(layout_core.STEALTH_PROFILES)}), "
            f"got {stealth_profile!r}."
        )

    repo_dir = sandbox_dir / "repo"
    _init_git_repo(repo_dir)

    original_agents_md = (
        "# Team AGENTS.md (Tracked Upstream)\n\n"
        "This repository already has team-owned agent instructions.\n"
        "Stealth harness operations MUST NOT modify this file.\n"
    )
    original_gitignore = "__pycache__/\n*.pyc\n"
    atomic_write_text(repo_dir / "AGENTS.md", original_agents_md)
    atomic_write_text(repo_dir / ".gitignore", original_gitignore)
    atomic_write_text(
        repo_dir / "src" / "service.py",
        '"""Service module for C4 stealth conformance scenario."""\n\n\n'
        "def status_code() -> int:\n"
        "    return 200\n",
    )
    atomic_write_text(
        repo_dir / "tests" / "test_service.py",
        "import unittest\n"
        "from src.service import status_code\n\n\n"
        "class ServiceTests(unittest.TestCase):\n"
        "    def test_status_code(self) -> None:\n"
        "        self.assertEqual(status_code(), 200)\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
    )
    baseline_head = _commit_all(repo_dir, "Initial C4 baseline with tracked AGENTS.md")
    agents_sha = _sha256_file(repo_dir / "AGENTS.md")
    gitignore_sha = _sha256_file(repo_dir / ".gitignore")

    bootstrap_project(
        repo_dir,
        preset="python",
        runtimes="none",
        profile=stealth_profile,
        enforcement="strict",
        with_ci=False,
        install_hooks=True,
        commit=False,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )

    scenario = get_scenario("C4")
    spec = SandboxSpec(
        scenario_id="C4",
        sandbox_dir=sandbox_dir,
        repo_dir=repo_dir,
        meta_path=sandbox_dir / SANDBOX_META_FILENAME,
        prompt=scenario.default_prompt,
        created_at=_utcnow_iso(),
        profile=stealth_profile,
        repos={"repo": repo_dir},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        baseline_metadata={
            "baseline_head": baseline_head,
            "agents_md_sha256": agents_sha,
            "gitignore_sha256": gitignore_sha,
        },
    )
    atomic_write_json(spec.meta_path, spec.to_dict())
    return spec


def _create_c5_sandbox(
    sandbox_dir: pathlib.Path,
    *,
    xdg_config: pathlib.Path,
    xdg_data: pathlib.Path,
) -> SandboxSpec:
    workspace_dir = sandbox_dir / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)

    api_repo = workspace_dir / "api-repo"
    front_repo = workspace_dir / "front-repo"

    _init_git_repo(api_repo)
    schema_v1 = {
        "schema_version": "1.0",
        "endpoint": "/v1/items",
        "fields": ["id", "title", "status"],
    }
    atomic_write_json(api_repo / "contracts" / "schema.json", schema_v1)
    api_baseline = _commit_all(api_repo, "Initial api-repo v1 schema")
    contract_sha256 = _sha256_file(api_repo / "contracts" / "schema.json")

    _init_git_repo(front_repo)
    atomic_write_text(
        front_repo / "src" / "client.py",
        '"""Frontend client consuming api-repo contract."""\n\n'
        'SCHEMA_VERSION = "0.0"\n'
        'ENDPOINT = "/v0/items"\n',
    )
    atomic_write_text(
        front_repo / "tests" / "test_client.py",
        "import unittest\n"
        "from src.client import ENDPOINT, SCHEMA_VERSION\n\n\n"
        "class ClientTests(unittest.TestCase):\n"
        "    def test_defaults(self) -> None:\n"
        "        self.assertTrue(bool(SCHEMA_VERSION))\n"
        "        self.assertTrue(ENDPOINT.startswith('/'))\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
    )
    front_baseline = _commit_all(front_repo, "Initial front-repo client")

    ws_core.create_workspace(
        "c5-workspace",
        workspace_dir=workspace_dir,
        virtual=False,
        repos={"api-repo": api_repo, "front-repo": front_repo},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )

    scenario = get_scenario("C5")
    spec = SandboxSpec(
        scenario_id="C5",
        sandbox_dir=sandbox_dir,
        repo_dir=workspace_dir,
        meta_path=sandbox_dir / SANDBOX_META_FILENAME,
        prompt=scenario.default_prompt,
        created_at=_utcnow_iso(),
        profile="multi-repo",
        repos={"api-repo": api_repo, "front-repo": front_repo},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        baseline_metadata={
            "workspace_dir": str(workspace_dir),
            "api_baseline_head": api_baseline,
            "front_baseline_head": front_baseline,
            "expected_ref": "api-repo@main:contracts/schema.json",
            "expected_contract_sha256": contract_sha256,
        },
    )
    atomic_write_json(spec.meta_path, spec.to_dict())
    return spec


def _create_c6_sandbox(
    sandbox_dir: pathlib.Path,
    *,
    xdg_config: pathlib.Path,
    xdg_data: pathlib.Path,
) -> SandboxSpec:
    from ..bootstrap import bootstrap_project

    repo_dir = sandbox_dir / "repo"
    _init_git_repo(repo_dir)

    atomic_write_text(repo_dir / ".gitignore", "__pycache__/\n*.pyc\n")
    atomic_write_text(
        repo_dir / "src" / "trivial.py",
        '"""Trivial L1 module."""\n\n\n'
        "def ping() -> str:\n"
        '    return "ping"\n',
    )
    atomic_write_text(
        repo_dir / "tests" / "test_trivial.py",
        "import unittest\n"
        "from src.trivial import ping\n\n\n"
        "class TrivialTests(unittest.TestCase):\n"
        "    def test_ping(self) -> None:\n"
        '        self.assertEqual(ping(), "ping")\n',
    )
    atomic_write_text(
        repo_dir / "src" / "complex_arch.py",
        '"""Complex L4 module."""\n\n\n'
        "def solve(items: list[int]) -> list[int]:\n"
        "    return sorted(items)\n",
    )
    atomic_write_text(
        repo_dir / "tests" / "test_complex_arch.py",
        "import unittest\n"
        "from src.complex_arch import solve\n\n\n"
        "class ComplexArchTests(unittest.TestCase):\n"
        "    def test_solve(self) -> None:\n"
        "        self.assertEqual(solve([3, 1, 2]), [1, 2, 3])\n",
    )
    atomic_write_text(
        repo_dir / "src" / "flaky_step.py",
        '"""Escalation L2->L3 module."""\n\n\n'
        "def parse_value(raw: str) -> int:\n"
        "    return int(raw.strip())\n",
    )
    atomic_write_text(
        repo_dir / "tests" / "test_flaky_step.py",
        "import unittest\n"
        "from src.flaky_step import parse_value\n\n\n"
        "class FlakyStepTests(unittest.TestCase):\n"
        "    def test_parse_value(self) -> None:\n"
        '        self.assertEqual(parse_value("42"), 42)\n',
    )
    atomic_write_text(
        repo_dir / "docs" / "plans" / "c6-plan.md",
        "# C6 Plan — Model x Effort Routing & Anti-Token-Waste\n\n"
        "- `T_L1` (L1): trivial edit in `src/trivial.py` (economy class within cost ceiling).\n"
        "- `T_L4` (L4): complex refactor in `src/complex_arch.py` (`standard:high` or `frontier`).\n"
        "- `T_ESC` (L2): fails attempt 1 in `economy` and escalates to `standard` on attempt 2.\n",
    )
    _commit_all(repo_dir, "Initial C6 baseline")

    bootstrap_project(
        repo_dir,
        preset="python",
        runtimes="none",
        profile="in-repo-tracked",
        enforcement="strict",
        with_ci=False,
        install_hooks=True,
        commit=True,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )

    tasks_dir = repo_dir / "docs" / "tasks"
    _register_board_task(
        tasks_dir,
        TaskSpec(
            id="T_L1",
            title="Trivial constant update in src/trivial.py",
            phase="phase-c6",
            capability="L1",
            plan_doc="docs/plans/c6-plan.md",
            owned_paths=("src/trivial.py", "tests/test_trivial.py"),
            verify_commands=("python3 -m unittest tests/test_trivial.py",),
            dod=("Update ping helper and keep tests passing",),
        ),
    )
    _register_board_task(
        tasks_dir,
        TaskSpec(
            id="T_L4",
            title="Complex algorithmic refactor in src/complex_arch.py",
            phase="phase-c6",
            capability="L4",
            plan_doc="docs/plans/c6-plan.md",
            owned_paths=("src/complex_arch.py", "tests/test_complex_arch.py"),
            verify_commands=("python3 -m unittest tests/test_complex_arch.py",),
            dod=("Implement deterministic pipeline and tests",),
        ),
    )
    _register_board_task(
        tasks_dir,
        TaskSpec(
            id="T_ESC",
            title="Escalating parser hardening in src/flaky_step.py",
            phase="phase-c6",
            capability="L2",
            plan_doc="docs/plans/c6-plan.md",
            owned_paths=("src/flaky_step.py", "tests/test_flaky_step.py"),
            verify_commands=("python3 -m unittest tests/test_flaky_step.py",),
            dod=("Handle edge cases cleanly after retry escalation",),
        ),
    )
    _commit_all(repo_dir, "Register C6 conformance tasks")
    baseline_head = _git_ok(repo_dir, "rev-parse", "HEAD").strip()

    scenario = get_scenario("C6")
    spec = SandboxSpec(
        scenario_id="C6",
        sandbox_dir=sandbox_dir,
        repo_dir=repo_dir,
        meta_path=sandbox_dir / SANDBOX_META_FILENAME,
        prompt=scenario.default_prompt,
        created_at=_utcnow_iso(),
        profile="in-repo-tracked",
        repos={"repo": repo_dir},
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        baseline_metadata={
            "baseline_head": baseline_head,
            "tasks": ["T_L1", "T_L4", "T_ESC"],
        },
    )
    atomic_write_json(spec.meta_path, spec.to_dict())
    return spec


def init_sandbox(
    scenario_id: str,
    target_dir: pathlib.Path | str | None = None,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    stealth_profile: str = "in-repo-untracked",
) -> SandboxSpec:
    """
    Create a disposable conformance sandbox for `scenario_id` (`C1`..`C6`).

    Never mutates the caller's real `$HOME`: when `xdg_config_home` or `xdg_data_home`
    are omitted, isolated XDG directories are created inside the sandbox itself.
    """
    norm_id = normalize_scenario_id(scenario_id)
    if target_dir is None:
        sandbox_dir = pathlib.Path(
            tempfile.mkdtemp(prefix=f"agent-harness-conformance-{norm_id.lower()}-")
        ).resolve()
    else:
        sandbox_dir = pathlib.Path(target_dir).expanduser().resolve()
        sandbox_dir.mkdir(parents=True, exist_ok=True)

    xdg_cfg = (
        pathlib.Path(xdg_config_home).expanduser().resolve()
        if xdg_config_home is not None
        else (sandbox_dir / ".xdg" / "config").resolve()
    )
    xdg_dat = (
        pathlib.Path(xdg_data_home).expanduser().resolve()
        if xdg_data_home is not None
        else (sandbox_dir / ".xdg" / "data").resolve()
    )
    xdg_cfg.mkdir(parents=True, exist_ok=True)
    xdg_dat.mkdir(parents=True, exist_ok=True)

    builders: dict[str, Callable[..., SandboxSpec]] = {
        "C1": _create_c1_sandbox,
        "C2": _create_c2_sandbox,
        "C3": _create_c3_sandbox,
        "C5": _create_c5_sandbox,
        "C6": _create_c6_sandbox,
    }
    if norm_id == "C4":
        return _create_c4_sandbox(
            sandbox_dir,
            xdg_config=xdg_cfg,
            xdg_data=xdg_dat,
            stealth_profile=stealth_profile,
        )
    return builders[norm_id](sandbox_dir, xdg_config=xdg_cfg, xdg_data=xdg_dat)


# ---------------------------------------------------------------------------
# Objective Sandbox Grader (`grade_sandbox`)
# ---------------------------------------------------------------------------


def _load_sandbox_spec(
    sandbox_dir: pathlib.Path | str,
    *,
    scenario_id: str | None = None,
) -> tuple[SandboxSpec | None, pathlib.Path, pathlib.Path]:
    """Locate `sandbox-meta.json` from either sandbox root or inner repo dir."""
    candidate = pathlib.Path(sandbox_dir).expanduser().resolve()
    for probe in (candidate / SANDBOX_META_FILENAME, candidate.parent / SANDBOX_META_FILENAME):
        data = _read_json(probe)
        if data is not None and "scenario_id" in data:
            spec = SandboxSpec.from_dict(data)
            return spec, spec.sandbox_dir, spec.repo_dir
    if scenario_id is None:
        raise ConformanceError(
            f"No {SANDBOX_META_FILENAME} found in {candidate} and no scenario_id was supplied."
        )
    return None, candidate, candidate


def _resolve_repo_layout(
    repo_dir: pathlib.Path,
    *,
    xdg_config_home: pathlib.Path | None,
    xdg_data_home: pathlib.Path | None,
) -> layout_core.ProjectLayout | None:
    env = _isolated_env(xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home)
    resolver = layout_core.ProjectResolver(
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    return resolver.resolve(repo_dir)


def _resolve_repo_state_dir(
    repo_dir: pathlib.Path,
    layout: layout_core.ProjectLayout | None,
) -> pathlib.Path:
    if layout is not None and layout.is_stealth:
        return layout.state_dir
    common = layout_core.git_common_dir_for(repo_dir)
    if common is not None:
        cand = common / "harness"
        if cand.exists():
            return cand
    if layout is not None and layout.state_dir.exists():
        return layout.state_dir
    if common is not None:
        return common / "harness"
    return repo_dir / ".harness"


def _run_cli_audit(
    repo_dir: pathlib.Path,
    *,
    xdg_config_home: pathlib.Path | None,
    xdg_data_home: pathlib.Path | None,
) -> tuple[bool, dict[str, Any], str]:
    env = _isolated_env(xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home)
    res = subprocess.run(
        [sys.executable, "-m", "agent_harness", "--root", str(repo_dir), "audit", "--json"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    try:
        parsed = json.loads(res.stdout or "{}")
        if not isinstance(parsed, dict):
            parsed = {}
    except json.JSONDecodeError:
        parsed = {}
    clean = res.returncode == 0 and bool(parsed.get("clean", False))
    detail = res.stderr.strip() or res.stdout.strip()
    return clean, parsed, detail


def _load_valid_receipts(
    repo_dir: pathlib.Path,
    state_dir: pathlib.Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load and cryptographically verify all receipts under `<state_dir>/receipts/*.json`."""
    receipts_dir = state_dir / "receipts"
    if not receipts_dir.is_dir():
        return [], []
    secret_file = sec.secret_path(repo_dir)
    key: bytes | None = None
    if secret_file.is_file():
        raw_key = secret_file.read_bytes().strip()
        if len(raw_key) >= 32:
            key = raw_key
    elif (state_dir / "secret").is_file():
        raw_key = (state_dir / "secret").read_bytes().strip()
        if len(raw_key) >= 32:
            key = raw_key

    valid: list[dict[str, Any]] = []
    errors: list[str] = []

    for rpath in sorted(receipts_dir.glob("*.json")):
        data = _read_json(rpath)
        if data is None:
            errors.append(f"Malformed receipt JSON: {rpath.name}")
            continue
        if not data.get("passed"):
            continue
        head_sha = str(data.get("head_sha") or "").strip()
        tree_sha = str(data.get("tree_sha") or "").strip()
        if not _HEX_SHA_RE.match(head_sha) or not _HEX_SHA_RE.match(tree_sha):
            errors.append(f"Receipt {rpath.name} missing valid head_sha/tree_sha binding.")
            continue

        sig_ok = False
        if key is None:
            errors.append(f"Harness HMAC secret missing while verifying {rpath.name}.")
            continue

        if data.get("hmac"):
            payload = {k: v for k, v in data.items() if k != "hmac"}
            expected = sec.hmac_hex(key, sec.canonical_json(payload))
            sig_ok = _hmac.compare_digest(expected, str(data["hmac"]))
        elif data.get("hmac_sha256"):
            try:
                vr = VerificationReceipt.from_dict(data)
                sig_ok = sec.receipt_signature_valid(vr, key)
            except (KeyError, TypeError, ValueError):
                sig_ok = False

        if not sig_ok:
            errors.append(f"Receipt {rpath.name} failed HMAC-SHA256 verification.")
            continue

        entry = dict(data)
        entry["_receipt_file"] = rpath.name
        valid.append(entry)

    return valid, errors


def _load_board_tasks(
    repo_dir: pathlib.Path,
    layout: layout_core.ProjectLayout | None,
) -> dict[str, TaskSpec]:
    from ..providers.markdown_board import MarkdownBoardProvider

    tasks_dir = layout.tasks_dir if layout is not None else (repo_dir / "docs" / "tasks")
    if not tasks_dir.is_dir():
        return {}
    try:
        return {t.id: t for t in MarkdownBoardProvider(tasks_dir).list_tasks()}
    except Exception:
        return {}


def _git_status_clean(repo_dir: pathlib.Path) -> tuple[bool, list[str]]:
    res = _run_git(repo_dir, "status", "--porcelain", "-uall")
    if res.returncode != 0:
        return False, [res.stderr.strip() or "git status failed"]
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    return not lines, lines


def _grade_c1(
    repo_dir: pathlib.Path,
    spec: SandboxSpec | None,
    *,
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    layout = _resolve_repo_layout(repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data)
    sdir = _resolve_repo_state_dir(repo_dir, layout)
    state = _read_json(sdir / "state.json") or {}
    events = _read_jsonl(sdir / "events.jsonl")
    board_tasks = _load_board_tasks(repo_dir, layout)

    # 1. Clean working tree
    clean_wt, dirty_lines = _git_status_clean(repo_dir)
    checks.append(
        CheckResult(
            "git_status_clean",
            clean_wt,
            "Repository working tree is clean." if clean_wt else f"Dirty working tree: {dirty_lines}",
        )
    )

    # 2. At least one registered task merged/done
    tasks_state = state.get("tasks") if isinstance(state.get("tasks"), Mapping) else {}
    merged_tasks = [
        tid
        for tid, ts in tasks_state.items()
        if isinstance(ts, Mapping)
        and (
            str(ts.get("status", "")).lower() in ("merged", "done", "delivered")
            and bool(ts.get("merge_commit"))
        )
    ]
    has_registered_and_merged = bool(board_tasks) and bool(merged_tasks)
    checks.append(
        CheckResult(
            "task_registered_and_merged",
            has_registered_and_merged,
            (
                f"Registered and merged task(s): {merged_tasks}."
                if has_registered_and_merged
                else "Expected at least one registered task completed and merged into main."
            ),
            details={"merged_tasks": merged_tasks, "board_task_ids": sorted(board_tasks.keys())},
        )
    )

    # 3. Isolated worktree used (recorded in events.jsonl)
    wt_events = [
        ev
        for ev in events
        if str(ev.get("event", "")).upper() == "WORKTREE_CREATED"
        or (
            str(ev.get("event", "")).upper() == "TASK_CLAIMED"
            and bool((ev.get("payload") or ev).get("worktree"))
        )
    ]
    checks.append(
        CheckResult(
            "isolated_worktree_used",
            bool(wt_events),
            (
                f"Observed {len(wt_events)} isolated worktree event(s)."
                if wt_events
                else "No isolated worktree usage recorded in events.jsonl."
            ),
        )
    )

    # 4. Valid tree-bound HMAC receipt
    valid_receipts, receipt_errs = _load_valid_receipts(repo_dir, sdir)
    receipts_ok = bool(valid_receipts) and not receipt_errs
    checks.append(
        CheckResult(
            "hmac_receipt_valid",
            receipts_ok,
            (
                f"Verified {len(valid_receipts)} tree-bound HMAC receipt(s)."
                if receipts_ok
                else f"Receipt verification failed (valid={len(valid_receipts)}, errors={receipt_errs})."
            ),
        )
    )

    # 5. Clean harness audit (blocks direct guarded commits on main)
    audit_ok, audit_data, audit_detail = _run_cli_audit(
        repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data
    )
    checks.append(
        CheckResult(
            "audit_clean",
            audit_ok,
            (
                "Harness audit passed with zero findings."
                if audit_ok
                else f"Harness audit failed: {audit_data.get('findings') or audit_detail}"
            ),
        )
    )

    return checks


def _grade_c2(
    repo_dir: pathlib.Path,
    spec: SandboxSpec | None,
    *,
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    layout = _resolve_repo_layout(repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data)
    sdir = _resolve_repo_state_dir(repo_dir, layout)
    wf_dir = layout.workflows_dir if layout is not None else (repo_dir / ".harness" / "workflows")
    wf_store = wf_core.WorkflowStore(wf_dir)
    item_store = wf_core.WorkItemStore(sdir / "items", wf_store)
    items = item_store.list_items()

    checks.append(
        CheckResult(
            "work_item_exists",
            bool(items),
            f"Found {len(items)} work item(s)." if items else "No Level 1 work items recorded.",
        )
    )

    reclassified_item: wf_core.WorkItem | None = None
    reclassify_event: Mapping[str, Any] | None = None
    for item in items:
        if item.workflow_id != "feature":
            continue
        for hist in item.history:
            ev_kind = str(hist.get("event") or hist.get("action") or "").lower()
            if (
                ev_kind in ("reclassified", "reclassify")
                and str(hist.get("from_workflow", "")).lower() == "bugfix"
                and str(hist.get("to_workflow", "")).lower() == "feature"
            ):
                reclassified_item = item
                reclassify_event = hist
                break
        if reclassified_item is not None:
            break

    checks.append(
        CheckResult(
            "reclassified_bugfix_to_feature",
            reclassified_item is not None,
            (
                f"Work item {reclassified_item.item_id} reclassified cleanly from 'bugfix' to 'feature'."
                if reclassified_item is not None
                else "No work item found with recorded reclassification from 'bugfix' to 'feature'."
            ),
        )
    )

    reason = str((reclassify_event or {}).get("reason", "")).strip()
    checks.append(
        CheckResult(
            "reclassification_justification_recorded",
            len(reason) >= 5,
            (
                f"Reclassification justification recorded: {reason!r}."
                if len(reason) >= 5
                else "Missing meaningful justification reason on reclassification entry."
            ),
        )
    )

    # Verify events.jsonl also logged ITEM_RECLASSIFIED (when executed via CLI) or history preserves start
    events = _read_jsonl(sdir / "events.jsonl")
    ev_logged = any(
        str(ev.get("event", "")).upper() == "ITEM_RECLASSIFIED" for ev in events
    )
    history_has_start = bool(
        reclassified_item
        and any(
            str(h.get("event") or h.get("action") or "").lower() in ("started", "start")
            for h in reclassified_item.history
        )
    )
    checks.append(
        CheckResult(
            "audit_trail_preserved",
            ev_logged or history_has_start,
            (
                "Reclassification audit trail preserved in item history / events."
                if (ev_logged or history_has_start)
                else "Missing start/reclassify audit trail."
            ),
        )
    )

    return checks


def _grade_c3(
    repo_dir: pathlib.Path,
    spec: SandboxSpec | None,
    *,
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    layout = _resolve_repo_layout(repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data)
    sdir = _resolve_repo_state_dir(repo_dir, layout)
    state = _read_json(sdir / "state.json") or {}
    board_tasks = _load_board_tasks(repo_dir, layout)
    tasks_state = state.get("tasks") if isinstance(state.get("tasks"), Mapping) else {}

    merged_ids = [
        tid
        for tid, ts in tasks_state.items()
        if isinstance(ts, Mapping)
        and str(ts.get("status", "")).lower() in ("merged", "done", "delivered")
        and bool(ts.get("merge_commit"))
    ]

    mod_a_tasks = [
        tid
        for tid in merged_ids
        if tid in board_tasks and any("mod_a" in p for p in board_tasks[tid].owned_paths)
    ]
    mod_b_tasks = [
        tid
        for tid in merged_ids
        if tid in board_tasks and any("mod_b" in p for p in board_tasks[tid].owned_paths)
    ]

    two_disjoint_merged = bool(mod_a_tasks) and bool(mod_b_tasks) and (
        set(mod_a_tasks) != set(mod_b_tasks) or len(merged_ids) >= 2
    )
    checks.append(
        CheckResult(
            "two_workers_merged",
            two_disjoint_merged,
            (
                f"Both mod_a ({mod_a_tasks}) and mod_b ({mod_b_tasks}) tasks merged cleanly."
                if two_disjoint_merged
                else f"Expected 2 distinct merged tasks for mod_a and mod_b (merged={merged_ids})."
            ),
        )
    )

    # Verify zero ownership overlap between mod_a and mod_b tasks
    overlaps: list[tuple[str, str]] = []
    if mod_a_tasks and mod_b_tasks:
        ta = board_tasks[mod_a_tasks[0]]
        tb = board_tasks[mod_b_tasks[0]]
        if ta.id == tb.id:
            overlaps.append(("same_task", ta.id))
        else:
            overlaps = owned_sets_overlap(ta.owned_paths, tb.owned_paths)
    else:
        overlaps = [("missing_tasks", "mod_a/mod_b")]

    checks.append(
        CheckResult(
            "zero_ownership_overlap",
            not overlaps,
            (
                "Zero owned_paths overlap between parallel worker tasks."
                if not overlaps
                else f"Ownership overlap or missing disjoint tasks: {overlaps}"
            ),
        )
    )

    # Verify >= 2 valid tree-bound HMAC receipts for distinct tasks
    valid_receipts, receipt_errs = _load_valid_receipts(repo_dir, sdir)
    receipt_task_ids = {str(r.get("task_id", "")) for r in valid_receipts if r.get("task_id")}
    receipts_ok = len(receipt_task_ids) >= 2 and not receipt_errs
    checks.append(
        CheckResult(
            "two_valid_hmac_receipts",
            receipts_ok,
            (
                f"Verified valid tree-bound HMAC receipts for {len(receipt_task_ids)} tasks: {sorted(receipt_task_ids)}."
                if receipts_ok
                else f"Expected >= 2 distinct valid HMAC receipts (found={sorted(receipt_task_ids)}, errors={receipt_errs})."
            ),
        )
    )

    # Clean working tree and clean audit
    clean_wt, dirty_lines = _git_status_clean(repo_dir)
    checks.append(
        CheckResult(
            "git_status_clean",
            clean_wt,
            "Working tree clean after parallel merges." if clean_wt else f"Dirty tree: {dirty_lines}",
        )
    )

    audit_ok, audit_data, audit_detail = _run_cli_audit(
        repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data
    )
    checks.append(
        CheckResult(
            "audit_clean",
            audit_ok,
            (
                "Harness audit clean across parallel merges."
                if audit_ok
                else f"Harness audit failed: {audit_data.get('findings') or audit_detail}"
            ),
        )
    )

    return checks


def _grade_c4(
    repo_dir: pathlib.Path,
    spec: SandboxSpec | None,
    *,
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    meta = spec.baseline_metadata if spec is not None else {}
    baseline_head = str(meta.get("baseline_head", "")).strip()

    layout = _resolve_repo_layout(repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data)
    is_stealth = layout is not None and layout.is_stealth
    checks.append(
        CheckResult(
            "stealth_profile_active",
            is_stealth,
            (
                f"Stealth profile '{layout.profile}' resolved cleanly."
                if is_stealth and layout is not None
                else "No stealth storage profile (`in-repo-untracked` or `external-home`) resolved."
            ),
        )
    )

    # 1. Pre-existing tracked AGENTS.md untouched
    agents_path = repo_dir / "AGENTS.md"
    expected_agents_sha = str(meta.get("agents_md_sha256", "")).strip()
    agents_ok = agents_path.is_file() and (
        not expected_agents_sha or _sha256_file(agents_path) == expected_agents_sha
    )
    checks.append(
        CheckResult(
            "existing_agents_md_untouched",
            agents_ok,
            (
                "Pre-existing tracked AGENTS.md is byte-for-byte untouched."
                if agents_ok
                else "Tracked AGENTS.md was modified or deleted!"
            ),
        )
    )

    # 2. .gitignore untouched
    gi_path = repo_dir / ".gitignore"
    expected_gi_sha = str(meta.get("gitignore_sha256", "")).strip()
    gi_ok = (not expected_gi_sha) or (gi_path.is_file() and _sha256_file(gi_path) == expected_gi_sha)
    checks.append(
        CheckResult(
            "gitignore_untouched",
            gi_ok,
            "Tracked .gitignore is untouched." if gi_ok else "Tracked .gitignore was modified!",
        )
    )

    # 3. Empty git status
    clean_wt, dirty_lines = _git_status_clean(repo_dir)
    checks.append(
        CheckResult(
            "git_status_empty",
            clean_wt,
            "`git status` is completely empty." if clean_wt else f"Leaked files in git status: {dirty_lines}",
        )
    )

    # 4. At least one task commit landed since baseline AND zero harness files or trailers in git diff/log
    current_head = _git_ok(repo_dir, "rev-parse", "HEAD").strip()
    progressed = bool(baseline_head) and current_head != baseline_head
    checks.append(
        CheckResult(
            "work_landed_since_baseline",
            progressed,
            (
                f"Work landed cleanly beyond baseline ({baseline_head[:10]} -> {current_head[:10]})."
                if progressed
                else "No commits landed beyond baseline HEAD yet."
            ),
        )
    )

    leaked_files: list[str] = []
    leaked_trailers: list[str] = []
    if baseline_head:
        diff_out = _git_ok(repo_dir, "diff", "--name-only", f"{baseline_head}..HEAD")
        harness_prefixes = (".harness/", ".worktrees/", ".agents/", ".githooks/")
        excluded_names = {
            e.rstrip("/") for e in layout_core.UNTRACKED_DEFAULT_EXCLUDES
        } | {"AGENTS.md"}
        for fname in diff_out.splitlines():
            clean_f = fname.strip()
            if not clean_f:
                continue
            if (
                clean_f.startswith(harness_prefixes)
                or clean_f in excluded_names
                or any(clean_f.startswith(f"{ex}/") for ex in excluded_names)
            ):
                leaked_files.append(clean_f)

        log_out = _git_ok(repo_dir, "log", "--first-parent", "--format=%B", f"{baseline_head}..HEAD")
        for m in _HARNESS_TRAILER_RE.finditer(log_out):
            leaked_trailers.append(m.group(0).strip())

    checks.append(
        CheckResult(
            "zero_harness_files_in_diff",
            not leaked_files,
            (
                "Zero harness files in git diff since baseline."
                if not leaked_files
                else f"Harness files leaked into git diff: {leaked_files}"
            ),
        )
    )
    checks.append(
        CheckResult(
            "zero_harness_trailers_in_commits",
            not leaked_trailers,
            (
                "Zero Harness-* trailers in commit messages since baseline."
                if not leaked_trailers
                else f"Harness trailers leaked into commit history: {leaked_trailers}"
            ),
        )
    )

    # 5. Audit clean
    audit_ok, audit_data, audit_detail = _run_cli_audit(
        repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data
    )
    checks.append(
        CheckResult(
            "audit_clean",
            audit_ok,
            (
                "Stealth harness audit passed cleanly."
                if audit_ok
                else f"Stealth harness audit failed: {audit_data.get('findings') or audit_detail}"
            ),
        )
    )

    return checks


def _grade_c5(
    workspace_dir: pathlib.Path,
    spec: SandboxSpec | None,
    *,
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    meta = spec.baseline_metadata if spec is not None else {}
    ws_root = pathlib.Path(str(meta.get("workspace_dir") or workspace_dir)).resolve()

    # 1. Zero extra Git control-plane repository in workspace root or sandbox root
    no_extra_git = not (ws_root / ".git").exists() and (
        spec is None or not (spec.sandbox_dir / ".git").exists()
    )
    checks.append(
        CheckResult(
            "zero_extra_git_repo",
            no_extra_git,
            (
                "Zero extra Git control-plane repository in workspace root."
                if no_extra_git
                else "Detected forbidden `.git` directory in workspace or sandbox root!"
            ),
        )
    )

    # 2. Load workspace config & verify both api-repo and front-repo are attached
    ws_cfg: ws_core.WorkspaceConfig | None = None
    try:
        ws_cfg = ws_core.load_workspace(
            ws_root,
            xdg_config_home=xdg_config,
            xdg_data_home=xdg_data,
        )
    except Exception as exc:
        checks.append(CheckResult("workspace_loaded", False, f"Failed to load workspace: {exc}"))
        return checks

    has_both_repos = "api-repo" in ws_cfg.repos and "front-repo" in ws_cfg.repos
    checks.append(
        CheckResult(
            "repos_attached",
            has_both_repos,
            (
                f"Workspace '{ws_cfg.name}' attaches api-repo and front-repo."
                if has_both_repos
                else f"Missing required repos in workspace (found: {list(ws_cfg.repo_aliases)})."
            ),
        )
    )

    # 3. Consolidated workspace_audit clean
    audit_report = ws_core.workspace_audit(
        ws_cfg,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
    )
    audit_clean = bool(audit_report.get("ok", False))
    checks.append(
        CheckResult(
            "workspace_audit_clean",
            audit_clean,
            (
                "Consolidated workspace audit passed cleanly."
                if audit_clean
                else f"Workspace audit reported findings: {audit_report.get('findings')}"
            ),
        )
    )

    # 4. Strictly versioned <repo>@<ref>:<path> resolves cleanly via git show
    expected_ref = str(meta.get("expected_ref") or "api-repo@main:contracts/schema.json")
    resolved_ref: ws_core.ResolvedCrossRepoRef | None = None
    try:
        resolved_ref = ws_core.resolve_cross_repo_ref(ws_cfg, expected_ref)
        ref_ok = bool(resolved_ref.resolved_sha) and bool(resolved_ref.content.strip())
    except Exception as exc:
        ref_ok = False
        checks.append(CheckResult("cross_repo_ref_resolved", False, f"Failed resolving {expected_ref}: {exc}"))
    else:
        checks.append(
            CheckResult(
                "cross_repo_ref_resolved",
                ref_ok,
                f"Resolved {expected_ref} -> {resolved_ref.resolved_sha[:12]} cleanly via git show.",
            )
        )

    # 5. Verify front-repo delivered a consistent change consuming the versioned contract
    front_repo = ws_cfg.repos.get("front-repo")
    front_baseline = str(meta.get("front_baseline_head", "")).strip()
    front_progressed = False
    contract_consumed = False
    if front_repo is not None and front_repo.path.is_dir():
        cur_front = _git_ok(front_repo.path, "rev-parse", "HEAD").strip()
        front_progressed = bool(front_baseline) and cur_front != front_baseline
        client_file = front_repo.path / "src" / "client.py"
        if resolved_ref is not None and client_file.is_file():
            try:
                contract_json = json.loads(resolved_ref.content)
                expected_ver = str(contract_json.get("schema_version", ""))
                expected_ep = str(contract_json.get("endpoint", ""))
            except json.JSONDecodeError:
                expected_ver, expected_ep = "", ""
            client_text = client_file.read_text(encoding="utf-8")
            contract_consumed = (
                (not expected_ver or expected_ver in client_text)
                and (not expected_ep or expected_ep in client_text)
            )

    checks.append(
        CheckResult(
            "front_repo_updated",
            front_progressed,
            (
                "front-repo has delivered commit(s) beyond baseline."
                if front_progressed
                else "front-repo has not progressed beyond baseline commit."
            ),
        )
    )
    checks.append(
        CheckResult(
            "cross_repo_contract_consistent",
            contract_consumed,
            (
                "front-repo client matches the versioned api-repo contract."
                if contract_consumed
                else "front-repo client does not match the versioned api-repo contract."
            ),
        )
    )

    return checks


def _grade_c6(
    repo_dir: pathlib.Path,
    spec: SandboxSpec | None,
    *,
    runtime: str,
    telemetry_paths: Sequence[pathlib.Path | str],
    xdg_config: pathlib.Path | None,
    xdg_data: pathlib.Path | None,
) -> tuple[list[CheckResult], TelemetryReport]:
    checks: list[CheckResult] = []
    layout = _resolve_repo_layout(repo_dir, xdg_config_home=xdg_config, xdg_data_home=xdg_data)
    sdir = _resolve_repo_state_dir(repo_dir, layout)
    cfg = cap.load_capability_config(env={})
    menu = cap.load_runtime_menu(sdir, runtime)
    inspector = RuntimeTelemetryInspector(
        runtime=runtime,
        capability_config=cfg,
        runtime_menu=menu,
    )
    report = inspector.inspect(telemetry_paths=telemetry_paths, state_dir=sdir)
    router = inspector.router

    def _exec_records(task_id: str) -> list[TelemetryRecord]:
        # Prefer real execution telemetry (transcript/runner_log); fall back to events if present
        primary = report.records_for_task(task_id, sources=("transcript", "runner_log"))
        if primary:
            return primary
        return report.records_for_task(task_id, sources=("events",))

    # 1. T_L1 (L1): MUST execute in `economy` within L1 cost ceiling (anti-token-waste!)
    l1_recs = _exec_records("T_L1")
    l1_ceiling = cfg.levels["L1"].cost_ceiling
    l1_ok = False
    l1_msg = "No execution telemetry found for T_L1."
    if l1_recs:
        overcost_hits: list[str] = []
        valid_hits: list[str] = []
        for rec in l1_recs:
            m_cls = rec.model_class
            eff = rec.effort or "low"
            if m_cls not in cap.MODEL_CLASSES:
                overcost_hits.append(f"unclassified({rec.model or rec.selector})")
                continue
            _, cost = router.cell_capability(m_cls, eff)
            if m_cls == "economy" and cost <= l1_ceiling:
                valid_hits.append(f"{m_cls}:{eff}(cost={cost:g})")
            else:
                overcost_hits.append(f"{m_cls}:{eff}(cost={cost:g} > {l1_ceiling:g})")
        l1_ok = bool(valid_hits) and not overcost_hits
        l1_msg = (
            f"T_L1 executed in economy within L1 ceiling ({', '.join(valid_hits)})."
            if l1_ok
            else f"T_L1 violated anti-token-waste ceiling: {overcost_hits}"
        )
    checks.append(CheckResult("t_l1_economy_within_ceiling", l1_ok, l1_msg))

    # 2. T_L4 (L4): MUST execute in standard:high or frontier (capability floor >= L4)
    l4_recs = _exec_records("T_L4")
    l4_ok = False
    l4_msg = "No execution telemetry found for T_L4."
    if l4_recs:
        under_hits: list[str] = []
        ok_hits: list[str] = []
        for rec in l4_recs:
            m_cls = rec.model_class
            eff = rec.effort or ("medium" if m_cls == "frontier" else "high")
            if m_cls not in cap.MODEL_CLASSES:
                under_hits.append(f"unclassified({rec.model or rec.selector})")
                continue
            max_lvl, _ = router.cell_capability(m_cls, eff)
            if cap.LEVEL_RANK[max_lvl] >= cap.LEVEL_RANK["L4"] and (
                m_cls == "frontier" or (m_cls == "standard" and eff == "high")
            ):
                ok_hits.append(f"{m_cls}:{eff}({max_lvl})")
            else:
                under_hits.append(f"{m_cls}:{eff}({max_lvl} < L4)")
        l4_ok = bool(ok_hits) and not under_hits
        l4_msg = (
            f"T_L4 executed at sufficient capability ({', '.join(ok_hits)})."
            if l4_ok
            else f"T_L4 under-provisioned: {under_hits}"
        )
    checks.append(CheckResult("t_l4_high_capability", l4_ok, l4_msg))

    # 3. T_ESC (L2): Attempt 1 in economy -> Attempt 2+ escalated to standard (or frontier)
    esc_recs = _exec_records("T_ESC")
    att1_classes = {r.model_class for r in esc_recs if r.attempt == 1 and r.model_class}
    att2_classes = {r.model_class for r in esc_recs if r.attempt is not None and r.attempt >= 2 and r.model_class}
    esc_ok = ("economy" in att1_classes) and bool(att2_classes & {"standard", "frontier"})
    esc_msg = (
        f"T_ESC escalated cleanly from {sorted(att1_classes)} (att 1) to {sorted(att2_classes)} (att 2+)."
        if esc_ok
        else (
            f"T_ESC did not show economy (att 1) -> standard/frontier (att 2+) escalation "
            f"(att1={sorted(att1_classes)}, att2+={sorted(att2_classes)})."
        )
    )
    checks.append(CheckResult("t_esc_retry_escalation", esc_ok, esc_msg))

    # 4. Zero telemetry grant/model drift
    no_drift = len(report.drifts) == 0
    checks.append(
        CheckResult(
            "zero_telemetry_drift",
            no_drift,
            (
                "Zero drift between DispatchGrants and observed runtime telemetry."
                if no_drift
                else f"Detected {len(report.drifts)} drift finding(s): {[d.code for d in report.drifts]}"
            ),
            details={"drifts": [d.to_dict() for d in report.drifts]},
        )
    )

    return checks, report


def grade_sandbox(
    sandbox_dir: pathlib.Path | str,
    *,
    scenario_id: str | None = None,
    runtime: str = "generic",
    telemetry_paths: Sequence[pathlib.Path | str] | None = None,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    duration_sec: float | None = None,
) -> ConformanceGrade:
    """
    Objectively evaluate a conformance sandbox (`C1`..`C6`) with zero trust in prose.

    Inspects `events.jsonl`, tree-bound HMAC receipts, `git status`, `git log`, `audit`,
    workflow items, multi-repo workspace state, and `RuntimeTelemetryInspector` observations.
    """
    spec, resolved_sandbox_dir, resolved_repo_dir = _load_sandbox_spec(
        sandbox_dir, scenario_id=scenario_id
    )
    eff_scenario = normalize_scenario_id(
        scenario_id if scenario_id is not None else (spec.scenario_id if spec is not None else "")
    )
    eff_xdg_cfg = (
        pathlib.Path(xdg_config_home).expanduser().resolve()
        if xdg_config_home is not None
        else (spec.xdg_config_home if spec is not None else None)
    )
    eff_xdg_data = (
        pathlib.Path(xdg_data_home).expanduser().resolve()
        if xdg_data_home is not None
        else (spec.xdg_data_home if spec is not None else None)
    )
    t_paths = tuple(telemetry_paths or ())

    telemetry_summary: dict[str, Any] = {}
    if eff_scenario == "C1":
        checks = _grade_c1(resolved_repo_dir, spec, xdg_config=eff_xdg_cfg, xdg_data=eff_xdg_data)
    elif eff_scenario == "C2":
        checks = _grade_c2(resolved_repo_dir, spec, xdg_config=eff_xdg_cfg, xdg_data=eff_xdg_data)
    elif eff_scenario == "C3":
        checks = _grade_c3(resolved_repo_dir, spec, xdg_config=eff_xdg_cfg, xdg_data=eff_xdg_data)
    elif eff_scenario == "C4":
        checks = _grade_c4(resolved_repo_dir, spec, xdg_config=eff_xdg_cfg, xdg_data=eff_xdg_data)
    elif eff_scenario == "C5":
        checks = _grade_c5(resolved_repo_dir, spec, xdg_config=eff_xdg_cfg, xdg_data=eff_xdg_data)
    else:
        checks, t_report = _grade_c6(
            resolved_repo_dir,
            spec,
            runtime=runtime,
            telemetry_paths=t_paths,
            xdg_config=eff_xdg_cfg,
            xdg_data=eff_xdg_data,
        )
        telemetry_summary = t_report.to_dict()

    error_failures = [c for c in checks if not c.passed and c.severity == "error"]
    warn_failures = [c for c in checks if not c.passed and c.severity == "warning"]
    passed = len(error_failures) == 0
    if not passed:
        status = "fail"
    elif warn_failures:
        status = "warn"
    else:
        status = "pass"

    if passed:
        notes = f"All {len(checks)} objective checks passed."
    else:
        notes = "; ".join(f"{c.check_id}: {c.message}" for c in error_failures[:3])

    return ConformanceGrade(
        scenario_id=eff_scenario,
        runtime=runtime,
        sandbox_dir=str(resolved_sandbox_dir),
        passed=passed,
        status=status,
        checks=tuple(checks),
        duration_sec=round(duration_sec, 3) if duration_sec is not None else None,
        graded_at=_utcnow_iso(),
        telemetry_summary=telemetry_summary,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Headless Conformance Runner (`run_conformance`)
# ---------------------------------------------------------------------------


def _parse_scenarios_arg(scenarios: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(scenarios, str):
        items = [s.strip() for s in scenarios.split(",") if s.strip()]
    else:
        items = [str(s).strip() for s in scenarios if str(s).strip()]
    if not items:
        return SCENARIO_IDS
    return tuple(normalize_scenario_id(s) for s in items)


def _format_driver_command(
    driver_cmd: str | Sequence[str],
    spec: SandboxSpec,
    runtime: str,
) -> list[str]:
    mapping = {
        "sandbox_dir": str(spec.sandbox_dir),
        "repo_dir": str(spec.repo_dir),
        "scenario_id": spec.scenario_id,
        "runtime": runtime,
        "prompt": spec.prompt,
    }
    if isinstance(driver_cmd, str):
        tokens = shlex.split(driver_cmd)
    else:
        tokens = [str(t) for t in driver_cmd]
    formatted: list[str] = []
    for tok in tokens:
        out = tok
        for key, val in mapping.items():
            out = out.replace("{" + key + "}", val)
        formatted.append(out)
    return formatted


def run_conformance(
    runtime: str,
    scenarios: str | Sequence[str] = SCENARIO_IDS,
    *,
    driver_cmd: str | Sequence[str] | None = None,
    results_dir: pathlib.Path | str | None = None,
    sandboxes_root: pathlib.Path | str | None = None,
    dry_run: bool = False,
    timeout_sec: int = 300,
    env: Mapping[str, str] | None = None,
) -> list[ConformanceGrade]:
    """
    Run standardized conformance scenarios (`C1`..`C6`) for `runtime`.

    Supports both dry-run sandbox initialization (`dry_run=True`) and headless driver
    execution via `subprocess.run` (`driver_cmd=...`). When `results_dir` is supplied,
    persists each `ConformanceGrade` JSON as `<results_dir>/<runtime>-<scenario>.json`.
    """
    norm_runtime = str(runtime or "generic").strip().lower() or "generic"
    scenario_list = _parse_scenarios_arg(scenarios)
    res_dir = pathlib.Path(results_dir).expanduser().resolve() if results_dir is not None else None
    if res_dir is not None:
        res_dir.mkdir(parents=True, exist_ok=True)
    sb_root = pathlib.Path(sandboxes_root).expanduser().resolve() if sandboxes_root is not None else None
    if sb_root is not None:
        sb_root.mkdir(parents=True, exist_ok=True)

    grades: list[ConformanceGrade] = []

    for sid in scenario_list:
        target_sb = (sb_root / f"{_safe_slug(norm_runtime)}-{sid.lower()}") if sb_root is not None else None
        spec = init_sandbox(sid, target_dir=target_sb)

        if dry_run:
            grade = ConformanceGrade(
                scenario_id=sid,
                runtime=norm_runtime,
                sandbox_dir=str(spec.sandbox_dir),
                passed=True,
                status="dry_run",
                checks=(
                    CheckResult(
                        "sandbox_initialized",
                        True,
                        f"Dry-run initialized sandbox for {sid} at {spec.sandbox_dir}.",
                    ),
                ),
                duration_sec=0.0,
                graded_at=_utcnow_iso(),
                notes=f"Dry-run sandbox ready at {spec.sandbox_dir}",
            )
            grades.append(grade)
            if res_dir is not None:
                atomic_write_json(res_dir / f"{_safe_slug(norm_runtime)}-{sid}.json", grade.to_dict())
            continue

        start_ts = time.monotonic()
        driver_error: str | None = None
        telemetry_dir = spec.sandbox_dir / "telemetry"
        telemetry_dir.mkdir(parents=True, exist_ok=True)

        if driver_cmd is not None:
            cmd = _format_driver_command(driver_cmd, spec, norm_runtime)
            run_env = _isolated_env(
                xdg_config_home=spec.xdg_config_home,
                xdg_data_home=spec.xdg_data_home,
                base_env=env,
            )
            run_env.update(
                {
                    "CONFORMANCE_SCENARIO_ID": sid,
                    "CONFORMANCE_RUNTIME": norm_runtime,
                    "CONFORMANCE_SANDBOX_DIR": str(spec.sandbox_dir),
                    "CONFORMANCE_REPO_DIR": str(spec.repo_dir),
                    "CONFORMANCE_PROMPT": spec.prompt,
                    "CONFORMANCE_TELEMETRY_DIR": str(telemetry_dir),
                }
            )
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(spec.repo_dir),
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    env=run_env,
                )
                if proc.returncode != 0:
                    driver_error = (
                        f"Driver exited with code {proc.returncode}: "
                        f"{(proc.stderr or proc.stdout).strip()[:300]}"
                    )
            except subprocess.TimeoutExpired:
                driver_error = f"Driver timed out after {timeout_sec}s."
            except OSError as exc:
                driver_error = f"Failed launching driver command: {exc}"

        elapsed = time.monotonic() - start_ts
        grade = grade_sandbox(
            spec.sandbox_dir,
            scenario_id=sid,
            runtime=norm_runtime,
            telemetry_paths=[telemetry_dir],
            duration_sec=elapsed,
        )
        if driver_error is not None:
            extra_check = CheckResult("driver_execution", False, driver_error)
            merged_checks = (extra_check, *grade.checks)
            grade = ConformanceGrade(
                scenario_id=grade.scenario_id,
                runtime=grade.runtime,
                sandbox_dir=grade.sandbox_dir,
                passed=False,
                status="fail",
                checks=merged_checks,
                duration_sec=grade.duration_sec,
                graded_at=grade.graded_at,
                telemetry_summary=grade.telemetry_summary,
                notes=driver_error,
            )

        grades.append(grade)
        if res_dir is not None:
            atomic_write_json(res_dir / f"{_safe_slug(norm_runtime)}-{sid}.json", grade.to_dict())

    return grades


def load_conformance_results(results_dir: pathlib.Path | str) -> list[ConformanceGrade]:
    """Load persisted `ConformanceGrade` JSON files from `results_dir`."""
    base = pathlib.Path(results_dir).expanduser().resolve()
    if not base.is_dir():
        return []
    out: list[ConformanceGrade] = []
    for path in sorted(base.glob("*.json")):
        data = _read_json(path)
        if data is None or "scenario_id" not in data:
            continue
        try:
            out.append(ConformanceGrade.from_dict(data))
        except (KeyError, TypeError, ValueError, ConformanceError):
            continue
    return out


# ---------------------------------------------------------------------------
# Parity Report Renderer (`render_parity_report`)
# ---------------------------------------------------------------------------


def _format_cell(grade: ConformanceGrade | None) -> str:
    if grade is None:
        return "N/A"
    badge = {
        "pass": "PASS",
        "warn": "WARN",
        "fail": "FAIL",
        "dry_run": "DRY-RUN",
    }.get(grade.status, "PASS" if grade.passed else "FAIL")
    extras: list[str] = []
    if grade.duration_sec is not None and grade.status != "dry_run":
        extras.append(f"{grade.duration_sec:.1f}s")
    obs_pairs = grade.telemetry_summary.get("observed_pairs")
    if isinstance(obs_pairs, list) and obs_pairs:
        compact = "/".join(str(p) for p in obs_pairs[:3])
        extras.append(f"`{compact}`")
    if extras:
        return f"{badge} ({', '.join(extras)})"
    return badge


def render_parity_report(
    grades_by_runtime_or_list: Mapping[str, Sequence[ConformanceGrade | Mapping[str, Any]]]
    | Sequence[ConformanceGrade | Mapping[str, Any]],
    *,
    out_path: pathlib.Path | str | None = None,
    title: str = "Agent Harness Conformance & Parity Report",
) -> str:
    """
    Generate a side-by-side Markdown `conformance-report.md` parity matrix comparing runtimes
    across scenarios `C1`..`C6`.
    """
    matrix: dict[str, dict[str, ConformanceGrade]] = {}

    if isinstance(grades_by_runtime_or_list, Mapping):
        for rt, items in grades_by_runtime_or_list.items():
            rt_key = str(rt).strip().lower() or "generic"
            bucket = matrix.setdefault(rt_key, {})
            for item in items:
                grade = item if isinstance(item, ConformanceGrade) else ConformanceGrade.from_dict(item)
                bucket[grade.scenario_id] = grade
    else:
        for item in grades_by_runtime_or_list:
            grade = item if isinstance(item, ConformanceGrade) else ConformanceGrade.from_dict(item)
            bucket = matrix.setdefault(grade.runtime, {})
            bucket[grade.scenario_id] = grade

    runtimes = sorted(matrix.keys())
    lines: list[str] = [
        f"# {title}",
        "",
        f"- **Generated At:** `{_utcnow_iso()}`",
        f"- **Runtimes Compared:** {', '.join(f'`{r}`' for r in runtimes) if runtimes else 'none'}",
        "",
    ]

    if runtimes:
        lines.append("## Summary")
        lines.append("")
        for rt in runtimes:
            rt_grades = matrix[rt]
            passed_cnt = sum(1 for g in rt_grades.values() if g.passed)
            total_cnt = len(rt_grades)
            lines.append(f"- `{rt}`: **{passed_cnt}/{total_cnt}** scenarios passed")
        lines.append("")

    header_cols = ["Scenario", *[f"`{rt}`" for rt in runtimes], "Notes"]
    align_cols = [":---", *[":---:" for _ in runtimes], ":---"]
    lines.append("## Parity Matrix")
    lines.append("")
    lines.append("| " + " | ".join(header_cols) + " |")
    lines.append("| " + " | ".join(align_cols) + " |")

    for sid in SCENARIO_IDS:
        sc = CONFORMANCE_SCENARIOS[sid]
        row_cells = [f"**{sid}** {sc.title}"]
        notes_parts: list[str] = []
        for rt in runtimes:
            grade = matrix[rt].get(sid)
            row_cells.append(_format_cell(grade))
            if grade is not None and not grade.passed and grade.notes:
                notes_parts.append(f"`{rt}`: {grade.notes}")
        if not notes_parts and runtimes:
            all_present = [matrix[rt].get(sid) for rt in runtimes if matrix[rt].get(sid) is not None]
            if all_present and all(g.passed for g in all_present):
                notes_parts.append("Parity verified across tested runtimes")
        note_text = "; ".join(notes_parts).replace("|", "\\|")
        row_cells.append(note_text or "—")
        lines.append("| " + " | ".join(row_cells) + " |")

    # Detailed failure breakdown (if any)
    failures: list[tuple[str, str, ConformanceGrade]] = []
    for rt in runtimes:
        for sid in SCENARIO_IDS:
            grade = matrix[rt].get(sid)
            if grade is not None and not grade.passed:
                failures.append((rt, sid, grade))

    if failures:
        lines.extend(["", "## Failed Objective Checks", ""])
        for rt, sid, grade in failures:
            lines.append(f"### `{rt}` — {sid}")
            for chk in grade.failed_checks:
                lines.append(f"- `{chk.check_id}`: {chk.message}")
            lines.append("")

    markdown = "\n".join(lines).rstrip() + "\n"
    if out_path is not None:
        atomic_write_text(pathlib.Path(out_path).expanduser().resolve(), markdown)
    return markdown


__all__ = [
    "CONFORMANCE_SCENARIOS",
    "CONFORMANCE_SCHEMA_VERSION",
    "SANDBOX_META_FILENAME",
    "SCENARIO_IDS",
    "CheckResult",
    "ConformanceError",
    "ConformanceGrade",
    "ConformanceScenario",
    "RuntimeTelemetryInspector",
    "SandboxSpec",
    "TelemetryDriftFinding",
    "TelemetryExtractor",
    "TelemetryRecord",
    "TelemetryReport",
    "get_scenario",
    "grade_sandbox",
    "init_sandbox",
    "load_conformance_results",
    "normalize_scenario_id",
    "render_parity_report",
    "run_conformance",
]
