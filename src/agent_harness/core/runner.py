"""
Universal Agent Execution Runner, Auto-Heartbeat, Fast Worktrees & Resource Isolation.

Supports all 3 Harness v2 execution modes with Python 3 stdlib only:
  1. Native Subagent Mode: compact, vendor-neutral `render_dispatch_prompt` + runtime auto-detection
  2. Headless CLI Runner Mode: `run_task` and parallel `run_wave` spawning any external AI CLI
     (`HARNESS_RUNNER_CMD` or `.harness/local.json`) with automatic background Python heartbeats
     and optional WIP checkpointing
  3. Sequential Single-Agent Mode: `exec_with_heartbeat` wrapper for long synchronous commands

Also provides:
  - Fast git worktree provisioning (`provision_worktree`) with non-destructive branch reuse
    and automatic `node_modules` symlinking when `package.json` & `package-lock.json` are unowned
  - `exclusive_resources` + `owned_paths` conflict enforcement across wave selection & claiming
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import AbstractSet, Any, Callable, Iterable, Iterator, Mapping, Sequence

from .glob_match import (
    atomic_write_json,
    glob_base_prefix,
    is_glob,
    normalize_pattern,
    owned_sets_overlap,
    path_matches_any,
)
from .ports import (
    DispatchGrant,
    HarnessError,
    LeaseConflictError,
    LeaseCoordinator,
    LeaseRecord,
    TaskBoardProvider,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)


# ---------------------------------------------------------------------------
# Constants & Exceptions
# ---------------------------------------------------------------------------

ENV_RUNTIME = "HARNESS_RUNTIME"
ENV_RUNNER_CMD = "HARNESS_RUNNER_CMD"
ENV_RUNNER_PROFILE = "HARNESS_RUNNER_PROFILE"
LOCAL_CONFIG_REL = pathlib.Path(".harness") / "local.json"
DEFAULT_WORKTREES_DIR = ".worktrees"
DEFAULT_SPARSE_FILE_THRESHOLD = 5000
DEFAULT_SPARSE_SIZE_MB_THRESHOLD = 250.0
WORKTREE_MODES: tuple[str, ...] = ("auto", "full", "sparse")
REPO_METRICS_FILENAME = "repo-metrics.json"
DEPS_SNAPSHOTS_DIRNAME = "deps"
SHARED_CACHE_ENV_VARS: tuple[str, ...] = (
    "NPM_CONFIG_CACHE",
    "UV_CACHE_DIR",
    "CARGO_TARGET_DIR",
    "GOMODCACHE",
)
_LFS_FILTER_RE = re.compile(r"(?:^|\s)filter=lfs(?:\s|$)")
_GIT_LFS_SKIP_ENV: Mapping[str, str] = MappingProxyType({"GIT_LFS_SKIP_SMUDGE": "1"})

# Paths whose ownership forbids symlinking root node_modules / .venv into a task worktree.
LOCKFILE_OWNERSHIP_SENTINELS: tuple[str, ...] = (
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "node_modules",
)
VENV_OWNERSHIP_SENTINELS: tuple[str, ...] = (
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    ".venv",
)
DEP_SNAPSHOT_SPECS: Mapping[str, Mapping[str, Any]] = MappingProxyType(
    {
        "node_modules": MappingProxyType(
            {
                "lockfiles": ("package-lock.json", "pnpm-lock.yaml", "yarn.lock"),
                "manifests": ("package.json",),
                "sentinels": LOCKFILE_OWNERSHIP_SENTINELS,
            }
        ),
        ".venv": MappingProxyType(
            {
                "lockfiles": ("uv.lock", "poetry.lock", "requirements.txt"),
                "manifests": ("pyproject.toml",),
                "sentinels": VENV_OWNERSHIP_SENTINELS,
            }
        ),
    }
)

# Declarative env-var auto-detection order for popular agent runtimes.
RUNTIME_ENV_DETECTORS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("opencode", ("OPENCODE", "OPENCODE_SESSION", "OPENCODE_PID", "OPENCODE_CLIENT")),
    (
        "antigravity",
        ("ANTIGRAVITY", "ANTIGRAVITY_CLI", "ANTIGRAVITY_CONVERSATION_ID", "AGY_SESSION", "AGY_CONVERSATION_ID"),
    ),
    ("claude-code", ("CLAUDECODE", "CLAUDE_CODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_SESSION_ID")),
    ("codex", ("CODEX_CLI", "CODEX_SANDBOX", "CODEX_THREAD_ID", "OPENAI_CODEX")),
    ("aider", ("AIDER", "AIDER_MODEL", "AIDER_SESSION")),
    ("cursor", ("CURSOR_TRACE_ID", "CURSOR_AGENT", "CURSOR_CLI", "CURSOR_SESSION_ID")),
    ("goose", ("GOOSE_SESSION", "GOOSE_PROVIDER", "GOOSE_CLI")),
    ("deepseek", ("DEEPSEEK_CLI", "DEEPSEEK_AGENT")),
)

_RUNTIME_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "claude": "claude-code",
        "claude_code": "claude-code",
        "claudecode": "claude-code",
        "agy": "antigravity",
        "opencode-cli": "opencode",
        "opencode_cli": "opencode",
        "codex-cli": "codex",
        "codex_cli": "codex",
        "deepseek-cli": "deepseek",
        "deepseek_cli": "deepseek",
    }
)

_GIT_WORKTREE_LOCK = threading.Lock()
_DEP_SNAPSHOT_LOCK = threading.Lock()


class RunnerConfigError(HarnessError):
    """Raised when no valid headless runner command or profile is configured."""


class WorktreeError(HarnessError):
    """Raised when git worktree provisioning or cleanup fails."""


# ---------------------------------------------------------------------------
# Time & Git Utilities
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_git(
    cwd: pathlib.Path,
    *args: str,
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    proc_env: dict[str, str] | None = None
    if env is not None:
        proc_env = os.environ.copy()
        proc_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=proc_env,
    )


def git_available_with_head(repo_root: pathlib.Path | str) -> bool:
    """Return True iff `git` is installed and `repo_root` has a valid `HEAD` commit."""
    if not shutil.which("git"):
        return False
    try:
        res = _run_git(pathlib.Path(repo_root), "rev-parse", "--verify", "HEAD", timeout=5.0)
        return res.returncode == 0
    except Exception:
        return False


def _git_head_and_tree(cwd: pathlib.Path) -> tuple[str, str]:
    """Return `(head_sha, tree_sha)` for `cwd`, or `('', '')` if unavailable."""
    if not shutil.which("git"):
        return "", ""
    try:
        head = _run_git(cwd, "rev-parse", "HEAD", timeout=5.0)
        tree = _run_git(cwd, "rev-parse", "HEAD^{tree}", timeout=5.0)
        if head.returncode == 0 and tree.returncode == 0:
            return head.stdout.strip(), tree.stdout.strip()
    except Exception:
        pass
    return "", ""


def _terminate_process_tree(proc: subprocess.Popen[Any], grace_sec: float = 1.0) -> None:
    """Terminate a subprocess and its process group cleanly."""
    if proc.poll() is not None:
        return
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
    else:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=grace_sec)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=2.0)


# ---------------------------------------------------------------------------
# Runtime Auto-Detection & Compact Dispatch Prompt Rendering
# ---------------------------------------------------------------------------


def normalize_runtime(runtime: str | None) -> str:
    """Normalize a runtime string while allowing arbitrary free-form agent names."""
    if not runtime:
        return "generic"
    cleaned = runtime.strip().lower()
    if not cleaned or cleaned == "auto":
        return "generic"
    return _RUNTIME_ALIASES.get(cleaned, cleaned)


def detect_runtime(
    explicit: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """
    Resolve the active agent runtime name (open free-form string).

    Precedence:
      1. Explicit non-empty `explicit` argument (unless `'auto'`)
      2. `HARNESS_RUNTIME` environment variable (unless `'auto'`)
      3. Environment auto-detection (OpenCode, Antigravity, Claude Code, Codex,
         Aider, Cursor, Goose, DeepSeek)
      4. Fallback: `'generic'`
    """
    if explicit and explicit.strip().lower() != "auto":
        return normalize_runtime(explicit)

    environ = os.environ if env is None else env
    env_rt = environ.get(ENV_RUNTIME, "").strip()
    if env_rt and env_rt.lower() != "auto":
        return normalize_runtime(env_rt)

    for runtime_name, var_names in RUNTIME_ENV_DETECTORS:
        for var in var_names:
            if environ.get(var):
                return runtime_name

    return "generic"


def render_dispatch_prompt(
    task: TaskSpec,
    agent_id: str,
    *,
    runtime: str | None = None,
    attempt: int = 1,
    max_attempts: int = 3,
    grant: DispatchGrant | None = None,
    worktree_path: str | None = None,
    branch: str | None = None,
    mode: str = "native",
    error_history: Sequence[Mapping[str, Any]] = (),
    escalation_hint: str = "",
    auto_heartbeat: bool = False,
    cli_cmd: str = "agent-harness",
    env: Mapping[str, str] | None = None,
) -> str:
    """
    Render a compact, low-token, vendor-neutral execution brief for any runtime.

    Works across Native Subagent (`mode='native'`), Headless CLI Runner
    (`mode='headless'`), and Sequential Single-Agent (`mode='single'`) modes.
    Zero commercial model SKUs are ever embedded.
    """
    resolved_rt = detect_runtime(runtime, env=env)
    headless = mode == "headless" or auto_heartbeat

    meta_parts = [
        f"runtime={resolved_rt}",
        f"mode={mode}",
        f"agent={agent_id}",
        f"attempt={attempt}/{max_attempts}",
        f"kind={task.kind}",
        f"capability={task.capability}",
        f"timeout={task.timeout_sec}s",
        f"ttl={task.heartbeat_ttl_sec}s",
        f"max_iter={task.max_iterations}",
    ]
    if grant is not None:
        meta_parts.append(f"profile={grant.resolved_class}:{grant.resolved_effort}")
        meta_parts.append(f"selector={grant.selector}")
        meta_parts.append(f"grant={grant.grant_id}")

    lines: list[str] = [
        f"# Task {task.id}: {task.title}",
        " | ".join(meta_parts),
    ]

    if task.request:
        lines.append(f"Request: {task.request}")
    if task.plan_doc:
        lines.append(f"Spec: `{task.plan_doc}`")
    if worktree_path:
        branch_part = f" (branch `{branch}`)" if branch else ""
        lines.append(f"Worktree: `{worktree_path}`{branch_part}")

    lines.append("")
    lines.append("## Scope & Boundaries")
    owned = ", ".join(f"`{p}`" for p in task.owned_paths) if task.owned_paths else "(none)"
    lines.append(f"- Owned (writable ONLY): {owned}")
    if task.readonly_paths:
        ro = ", ".join(f"`{p}`" for p in task.readonly_paths)
        lines.append(f"- Read-only refs: {ro}")
    if task.exclusive_resources:
        res = ", ".join(f"`{r}`" for r in task.exclusive_resources)
        lines.append(f"- Exclusive resources: {res}")

    if task.dod:
        lines.append("")
        lines.append("## Definition of Done")
        lines.extend(f"- [ ] {item}" for item in task.dod)

    if task.verify_commands:
        lines.append("")
        lines.append("## Verification Commands")
        lines.extend(f"- `{cmd}`" for cmd in task.verify_commands)

    if task.body.strip():
        lines.append("")
        lines.append("## Notes")
        lines.append(task.body.strip())

    if error_history or escalation_hint:
        lines.append("")
        lines.append("## Escalation Context")
        if escalation_hint:
            lines.append(escalation_hint.strip())
        for err in error_history:
            err_att = err.get("attempt", "?")
            err_reason = err.get("reason", "unknown")
            err_sig = err.get("error_sig") or "NONE"
            lines.append(f"- Attempt {err_att}: `{err_reason}` (sig: `{err_sig}`)")

    lines.append("")
    lines.append("## Protocol")
    if headless:
        lines.extend(
            [
                "1. Lease and automatic background heartbeats are managed by the runner (do NOT call `claim` or `heartbeat`).",
                "2. Edit strictly within Owned paths inside the assigned worktree.",
                "3. Run verification commands locally, commit all changes on the task branch, and exit `0` (runner verifies & finalizes).",
            ]
        )
    else:
        grant_flag = f" --grant {grant.grant_id}" if grant is not None else ""
        lines.extend(
            [
                f"1. Claim: `{cli_cmd} claim {task.id} --agent {agent_id} --runtime {resolved_rt}{grant_flag}`",
                "2. Work strictly inside the returned `worktree_path` and Owned paths only.",
                f"3. Renew lease (or wrap slow commands with `{cli_cmd} exec {task.id} --agent {agent_id} -- <cmd>`): "
                f"`{cli_cmd} heartbeat {task.id} --agent {agent_id} --iteration --note \"<progress>\"`",
                f"4. Commit changes on the task branch, then verify: `{cli_cmd} verify {task.id} --agent {agent_id}`",
                f"5. On exit `0`: `{cli_cmd} complete {task.id} --agent {agent_id} --summary \"<summary>\"`; "
                f"if blocked: `{cli_cmd} fail {task.id} --agent {agent_id} --reason \"<cause>\" --error-sig \"<code>\"`",
            ]
        )

    return "\n".join(lines) + "\n"


def render_session_brief(
    tasks: Sequence[TaskSpec],
    leases: Sequence[LeaseRecord],
    *,
    runtime: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Render a one-line, low-token session status summary for hooks and CLI entrypoints."""
    resolved_rt = detect_runtime(runtime, env=env)
    total = len(tasks)
    done_count = sum(1 for t in tasks if t.status.is_terminal)
    active = [
        l.task_id
        for l in leases
        if l.status in (TaskStatus.RESERVED, TaskStatus.IN_PROGRESS)
    ]
    blocked = [t.id for t in tasks if t.status == TaskStatus.BLOCKED]
    active_str = ",".join(sorted(active)) if active else "none"
    blocked_str = ",".join(sorted(blocked)) if blocked else "none"
    return (
        f"[Harness v2 | runtime={resolved_rt}] Progress: {done_count}/{total} merged | "
        f"active: {active_str} | blocked: {blocked_str}"
    )


# ---------------------------------------------------------------------------
# Exclusive Resources & Conflict-Free Wave Selection
# ---------------------------------------------------------------------------


def _normalize_resource_tag(tag: str) -> str:
    return tag.strip().lower()


def resources_overlap(res_a: Iterable[str], res_b: Iterable[str]) -> list[str]:
    """Return sorted shared `exclusive_resources` tags (case-insensitive)."""
    set_a = {_normalize_resource_tag(r) for r in res_a if r and r.strip()}
    set_b = {_normalize_resource_tag(r) for r in res_b if r and r.strip()}
    return sorted(set_a & set_b)


@dataclass(frozen=True)
class TaskConflict:
    """Structured conflict report between two tasks or a task and an active lease."""

    other_task_id: str
    path_conflicts: tuple[tuple[str, str], ...] = ()
    resource_conflicts: tuple[str, ...] = ()

    @property
    def has_conflict(self) -> bool:
        return bool(self.path_conflicts or self.resource_conflicts)

    def describe(self, task_id: str) -> str:
        parts: list[str] = []
        if self.path_conflicts:
            parts.append(f"owned_paths={list(self.path_conflicts)}")
        if self.resource_conflicts:
            parts.append(f"exclusive_resources={list(self.resource_conflicts)}")
        return f"Conflict between {task_id} and {self.other_task_id}: {', '.join(parts)}"


def tasks_conflict(task_a: TaskSpec, task_b: TaskSpec) -> TaskConflict:
    """Check whether two tasks conflict on either `owned_paths` or `exclusive_resources`."""
    path_overlaps = tuple(owned_sets_overlap(task_a.owned_paths, task_b.owned_paths))
    res_overlaps = tuple(resources_overlap(task_a.exclusive_resources, task_b.exclusive_resources))
    return TaskConflict(
        other_task_id=task_b.id,
        path_conflicts=path_overlaps,
        resource_conflicts=res_overlaps,
    )


def check_claim_conflicts(
    task: TaskSpec,
    active_leases: Sequence[LeaseRecord],
    *,
    ignore_agent_id: str | None = None,
) -> list[TaskConflict]:
    """
    Return all path and `exclusive_resources` conflicts between `task` and active leases.

    Active leases include both `RESERVED` and `IN_PROGRESS` leases belonging to other tasks.
    """
    conflicts: list[TaskConflict] = []
    for lease in active_leases:
        if lease.task_id == task.id:
            if (
                lease.status in (TaskStatus.RESERVED, TaskStatus.IN_PROGRESS)
                and ignore_agent_id is not None
                and lease.agent_id != ignore_agent_id
            ):
                conflicts.append(
                    TaskConflict(
                        other_task_id=lease.task_id,
                        resource_conflicts=(f"already_leased_by:{lease.agent_id}",),
                    )
                )
            continue
        if lease.status not in (TaskStatus.RESERVED, TaskStatus.IN_PROGRESS):
            continue
        path_overlaps = tuple(owned_sets_overlap(task.owned_paths, lease.owned_paths))
        res_overlaps = tuple(resources_overlap(task.exclusive_resources, lease.exclusive_resources))
        if path_overlaps or res_overlaps:
            conflicts.append(
                TaskConflict(
                    other_task_id=lease.task_id,
                    path_conflicts=path_overlaps,
                    resource_conflicts=res_overlaps,
                )
            )
    return conflicts


def assert_claim_conflict_free(
    task: TaskSpec,
    active_leases: Sequence[LeaseRecord],
    *,
    ignore_agent_id: str | None = None,
) -> None:
    """Raise `LeaseConflictError` if `task` conflicts with any active lease."""
    conflicts = check_claim_conflicts(task, active_leases, ignore_agent_id=ignore_agent_id)
    if conflicts:
        details = "; ".join(c.describe(task.id) for c in conflicts)
        raise LeaseConflictError(details)


def select_conflict_free_wave(
    tasks: Sequence[TaskSpec],
    *,
    active_leases: Sequence[LeaseRecord] = (),
    merged_task_ids: AbstractSet[str] | None = None,
    max_tasks: int | None = None,
) -> list[TaskSpec]:
    """
    Compute the next 100% conflict-free parallel wave.

    Guarantees:
      - Only `PENDING` tasks without an active or verified lease are eligible.
      - Dependencies unlock strictly when merged (`merged_task_ids` or `status.unlocks_dependents`);
        a parent task in `VERIFIED` (unmerged) state does NOT unlock its dependents.
      - Neither `owned_paths` nor `exclusive_resources` overlap with any active lease
        or with any other task selected into the same wave.
    """
    tasks_by_id = {t.id: t for t in tasks}
    leases_by_task = {l.task_id: l for l in active_leases}

    if merged_task_ids is not None:
        unlocked_ids = set(merged_task_ids)
    else:
        unlocked_ids = {t.id for t in tasks if t.status.unlocks_dependents}

    non_dispatchable_lease_states = {
        TaskStatus.RESERVED,
        TaskStatus.IN_PROGRESS,
        TaskStatus.VERIFIED,
        TaskStatus.MERGED,
        TaskStatus.DONE,
        TaskStatus.BLOCKED,
    }

    wave: list[TaskSpec] = []
    for task in tasks:
        if max_tasks is not None and len(wave) >= max_tasks:
            break
        if task.status != TaskStatus.PENDING:
            continue
        existing_lease = leases_by_task.get(task.id)
        if existing_lease and existing_lease.status in non_dispatchable_lease_states:
            continue
        if any(dep not in unlocked_ids for dep in task.depends_on):
            continue
        if check_claim_conflicts(task, active_leases):
            continue
        if any(tasks_conflict(task, chosen).has_conflict for chosen in wave):
            continue
        # Guard against unknown dependencies silently unlocking
        if any(dep not in tasks_by_id and dep not in unlocked_ids for dep in task.depends_on):
            continue
        wave.append(task)

    return wave


# ---------------------------------------------------------------------------
# Adaptive Isolation Engine: Dynamic HEAD Metrics, Sparse-Worktrees & Deps
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoMetrics:
    """Dynamic repository size and Git LFS metrics cached per `HEAD` SHA."""

    head_sha: str
    tracked_files: int
    estimated_size_bytes: int
    estimated_size_mb: float
    has_git_lfs: bool
    lfs_patterns: tuple[str, ...] = ()
    measured_at: str = ""
    from_cache: bool = False
    worktree_mode_override: str = "auto"
    recommended_mode: str = "full"
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "head_sha": self.head_sha,
            "tracked_files": self.tracked_files,
            "estimated_size_bytes": self.estimated_size_bytes,
            "estimated_size_mb": self.estimated_size_mb,
            "has_git_lfs": self.has_git_lfs,
            "lfs_patterns": list(self.lfs_patterns),
            "measured_at": self.measured_at,
            "from_cache": self.from_cache,
            "worktree_mode_override": self.worktree_mode_override,
            "recommended_mode": self.recommended_mode,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class DepSnapshotInfo:
    """Metadata describing an immutable lockfile-hash dependency snapshot."""

    kind: str
    lock_hash: str
    lockfiles: tuple[str, ...]
    snapshot_dir: pathlib.Path
    content_dir: pathlib.Path
    meta_path: pathlib.Path
    head_sha: str = ""
    created_at: str = ""
    reused: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "lock_hash": self.lock_hash,
            "lockfiles": list(self.lockfiles),
            "snapshot_dir": str(self.snapshot_dir),
            "content_dir": str(self.content_dir),
            "meta_path": str(self.meta_path),
            "head_sha": self.head_sha,
            "created_at": self.created_at,
            "reused": self.reused,
        }


@dataclass(frozen=True)
class WorktreeInfo:
    """Metadata describing a provisioned task git worktree."""

    task_id: str
    worktree_path: pathlib.Path
    relative_path: str
    branch: str
    node_modules_symlinked: bool = False
    reused_branch: bool = False
    worktree_mode: str = "full"
    sparse_paths: tuple[str, ...] = ()
    venv_symlinked: bool = False
    dep_isolation: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    dep_snapshots: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    cache_env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    repo_metrics: RepoMetrics | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sparse_paths, tuple):
            object.__setattr__(self, "sparse_paths", tuple(self.sparse_paths))
        if not isinstance(self.dep_isolation, MappingProxyType):
            object.__setattr__(self, "dep_isolation", MappingProxyType(dict(self.dep_isolation)))
        if not isinstance(self.dep_snapshots, MappingProxyType):
            object.__setattr__(self, "dep_snapshots", MappingProxyType(dict(self.dep_snapshots)))
        if not isinstance(self.cache_env, MappingProxyType):
            object.__setattr__(self, "cache_env", MappingProxyType(dict(self.cache_env)))


def _resolve_state_dir(
    repo_root: pathlib.Path,
    state_dir: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Resolve the persistent local harness state directory for `repo_root`."""
    if state_dir is not None:
        return pathlib.Path(state_dir).expanduser().resolve()
    source_env = os.environ if env is None else env
    env_state = source_env.get("HARNESS_STATE_DIR", "").strip()
    if env_state:
        return pathlib.Path(env_state).expanduser().resolve()
    try:
        from . import layout as _layout

        resolved = _layout.ProjectResolver(env=source_env).resolve(repo_root)
        if resolved is not None:
            return resolved.state_dir
        common = _layout.git_common_dir_for(repo_root)
        if common is not None:
            return (common / "harness").resolve()
    except Exception:
        pass
    return (repo_root / ".harness" / "state").resolve()


def _read_local_worktree_settings(repo_root: pathlib.Path) -> dict[str, Any]:
    """Safely read worktree override settings from `.harness/local.json`."""
    cfg_path = repo_root / LOCAL_CONFIG_REL
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    settings: dict[str, Any] = {}
    wt_cfg = raw.get("worktree") if isinstance(raw.get("worktree"), dict) else {}

    mode = raw.get("worktree_mode") or wt_cfg.get("mode")
    if isinstance(mode, str) and mode.strip():
        settings["worktree_mode"] = mode.strip().lower()

    file_thr = raw.get("sparse_file_threshold")
    if file_thr is None:
        file_thr = wt_cfg.get("file_threshold")
    if isinstance(file_thr, (int, float)) and not isinstance(file_thr, bool):
        settings["file_threshold"] = int(file_thr)

    size_thr = raw.get("sparse_size_mb_threshold")
    if size_thr is None:
        size_thr = wt_cfg.get("size_mb_threshold")
    if isinstance(size_thr, (int, float)) and not isinstance(size_thr, bool):
        settings["size_mb_threshold"] = float(size_thr)

    return settings


def _extract_lfs_patterns(text: str) -> list[str]:
    patterns: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if _LFS_FILTER_RE.search(line):
            token = line.split()[0]
            if token and token not in patterns:
                patterns.append(token)
    return patterns


def _scan_head_metrics(repo_root: pathlib.Path, head_sha: str) -> tuple[int, int, tuple[str, ...]]:
    """Measure tracked files, estimated byte size, and Git LFS patterns at `HEAD`."""
    if not head_sha or not shutil.which("git"):
        return 0, 0, ()

    res = _run_git(
        repo_root,
        "-c",
        "core.quotePath=false",
        "ls-tree",
        "-r",
        "-l",
        "-z",
        "HEAD",
        timeout=30.0,
    )
    tracked_files = 0
    total_bytes = 0
    gitattributes_paths: list[str] = []

    if res.returncode == 0 and res.stdout:
        for entry in res.stdout.split("\0"):
            if not entry:
                continue
            if "\t" not in entry:
                continue
            meta, rel_path = entry.split("\t", 1)
            tracked_files += 1
            parts = meta.split()
            if len(parts) >= 4 and parts[1] == "blob" and parts[3].isdigit():
                total_bytes += int(parts[3])
            norm = normalize_pattern(rel_path)
            if norm == ".gitattributes" or norm.endswith("/.gitattributes"):
                gitattributes_paths.append(norm)
    else:
        # Fallback to `git ls-tree -r --name-only HEAD` if `-l` fails.
        fallback = _run_git(repo_root, "ls-tree", "-r", "--name-only", "HEAD", timeout=30.0)
        if fallback.returncode == 0:
            for line in fallback.stdout.splitlines():
                norm = normalize_pattern(line)
                if not norm:
                    continue
                tracked_files += 1
                if norm == ".gitattributes" or norm.endswith("/.gitattributes"):
                    gitattributes_paths.append(norm)
                candidate = repo_root / norm
                with contextlib.suppress(OSError):
                    if candidate.is_file():
                        total_bytes += candidate.stat().st_size

    lfs_patterns: list[str] = []
    for attr_rel in gitattributes_paths:
        show_res = _run_git(repo_root, "show", f"HEAD:{attr_rel}", timeout=10.0)
        if show_res.returncode == 0 and show_res.stdout:
            for pat in _extract_lfs_patterns(show_res.stdout):
                if pat not in lfs_patterns:
                    lfs_patterns.append(pat)

    # Also check root `.gitattributes` on disk in case it exists but is not yet committed.
    root_attrs = repo_root / ".gitattributes"
    if ".gitattributes" not in gitattributes_paths and root_attrs.is_file():
        with contextlib.suppress(OSError):
            for pat in _extract_lfs_patterns(root_attrs.read_text(encoding="utf-8", errors="replace")):
                if pat not in lfs_patterns:
                    lfs_patterns.append(pat)

    return tracked_files, total_bytes, tuple(lfs_patterns)


def _decide_worktree_mode(
    *,
    tracked_files: int,
    estimated_size_mb: float,
    has_git_lfs: bool,
    file_threshold: int,
    size_mb_threshold: float,
    mode_override: str,
) -> tuple[str, tuple[str, ...]]:
    if mode_override == "full":
        return "full", ("manual_override:full",)
    if mode_override == "sparse":
        return "sparse", ("manual_override:sparse",)

    reasons: list[str] = []
    if tracked_files >= file_threshold:
        reasons.append(f"tracked_files({tracked_files})>=threshold({file_threshold})")
    if estimated_size_mb >= size_mb_threshold:
        reasons.append(f"estimated_size_mb({estimated_size_mb:.2f})>=threshold({size_mb_threshold})")
    if has_git_lfs:
        reasons.append("git_lfs_detected")

    if reasons:
        return "sparse", tuple(reasons)
    return "full", ()


def measure_repo_metrics(
    repo_root: pathlib.Path | str,
    *,
    state_dir: pathlib.Path | str | None = None,
    file_threshold: int = DEFAULT_SPARSE_FILE_THRESHOLD,
    size_mb_threshold: float = DEFAULT_SPARSE_SIZE_MB_THRESHOLD,
    worktree_mode: str | None = None,
    force_refresh: bool = False,
) -> RepoMetrics:
    """
    Dynamically measure repository scale and Git LFS presence, cached by `HEAD` SHA.

    Raw metrics (`tracked_files`, `estimated_size_bytes`, `has_git_lfs`) are cached in
    `<state_dir>/repo-metrics.json` keyed by `HEAD` SHA so repeated claims on the same
    commit avoid rescanning, while any new `HEAD` commit triggers automatic re-measurement.
    Respects manual `worktree_mode` (`"full"` | `"sparse"` | `"auto"`) passed explicitly
    or configured in `.harness/local.json`.
    """
    root = pathlib.Path(repo_root).resolve()
    resolved_state = _resolve_state_dir(root, state_dir)
    local_settings = _read_local_worktree_settings(root)

    mode_override = (
        worktree_mode.strip().lower()
        if isinstance(worktree_mode, str) and worktree_mode.strip()
        else str(local_settings.get("worktree_mode", "auto")).strip().lower()
    )
    if mode_override not in WORKTREE_MODES:
        raise ValueError(f"Unsupported worktree_mode: {mode_override!r} (expected one of {WORKTREE_MODES})")

    head_sha, _ = _git_head_and_tree(root)
    cache_path = resolved_state / REPO_METRICS_FILENAME

    from_cache = False
    tracked_files = 0
    estimated_size_bytes = 0
    lfs_patterns: tuple[str, ...] = ()
    measured_at = ""

    if head_sha and not force_refresh and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cached = None
        if isinstance(cached, dict) and cached.get("head_sha") == head_sha:
            tracked_files = int(cached.get("tracked_files", 0))
            estimated_size_bytes = int(cached.get("estimated_size_bytes", 0))
            raw_pats = cached.get("lfs_patterns") or ()
            lfs_patterns = tuple(str(p) for p in raw_pats) if isinstance(raw_pats, list) else ()
            measured_at = str(cached.get("measured_at", ""))
            from_cache = True

    if not from_cache:
        tracked_files, estimated_size_bytes, lfs_patterns = _scan_head_metrics(root, head_sha)
        measured_at = _utc_now_iso()
        if head_sha:
            payload = {
                "schema_version": 1,
                "head_sha": head_sha,
                "tracked_files": tracked_files,
                "estimated_size_bytes": estimated_size_bytes,
                "estimated_size_mb": round(estimated_size_bytes / (1024.0 * 1024.0), 4),
                "has_git_lfs": bool(lfs_patterns),
                "lfs_patterns": list(lfs_patterns),
                "measured_at": measured_at,
            }
            with contextlib.suppress(OSError):
                atomic_write_json(cache_path, payload)

    estimated_size_mb = round(estimated_size_bytes / (1024.0 * 1024.0), 4)
    has_git_lfs = bool(lfs_patterns)
    recommended_mode, reasons = _decide_worktree_mode(
        tracked_files=tracked_files,
        estimated_size_mb=estimated_size_mb,
        has_git_lfs=has_git_lfs,
        file_threshold=file_threshold,
        size_mb_threshold=size_mb_threshold,
        mode_override=mode_override,
    )
    return RepoMetrics(
        head_sha=head_sha,
        tracked_files=tracked_files,
        estimated_size_bytes=estimated_size_bytes,
        estimated_size_mb=estimated_size_mb,
        has_git_lfs=has_git_lfs,
        lfs_patterns=lfs_patterns,
        measured_at=measured_at,
        from_cache=from_cache,
        worktree_mode_override=mode_override,
        recommended_mode=recommended_mode,
        reasons=reasons,
    )


def _git_object_type(repo_root: pathlib.Path, ref: str, rel_path: str) -> str | None:
    res = _run_git(repo_root, "cat-file", "-t", f"{ref}:{rel_path}", timeout=5.0)
    if res.returncode == 0:
        return res.stdout.strip()
    return None


def _cone_dir_for_pattern(repo_root: pathlib.Path, pattern: str, *, ref: str = "HEAD") -> str:
    """Resolve a single owned/readonly path or glob pattern to its sparse-checkout cone directory."""
    norm = normalize_pattern(pattern)
    if not norm or norm in (".", "/", "**"):
        return ""
    if is_glob(norm):
        return glob_base_prefix(norm)

    # Literal path: determine whether it refers to a directory (tree) or a file (blob).
    candidate = repo_root / norm
    if candidate.is_dir():
        return norm
    if candidate.is_file():
        return norm.rsplit("/", 1)[0] if "/" in norm else ""

    obj_type = _git_object_type(repo_root, ref, norm)
    if obj_type == "tree":
        return norm
    if obj_type == "blob":
        return norm.rsplit("/", 1)[0] if "/" in norm else ""

    # New path not yet in HEAD or on disk: files inside subdirs map to parent dir.
    if "/" not in norm:
        return ""
    parent, leaf = norm.rsplit("/", 1)
    if "." in leaf:
        return parent
    return norm


def _dedupe_cone_dirs(dirs: Iterable[str]) -> tuple[str, ...]:
    """Deduplicate and remove nested cone directories already covered by an ancestor."""
    cleaned = sorted({normalize_pattern(d) for d in dirs if normalize_pattern(d) and normalize_pattern(d) != "."})
    result: list[str] = []
    for d in cleaned:
        if any(d == existing or d.startswith(existing + "/") for existing in result):
            continue
        result.append(d)
    return tuple(result)


def compute_sparse_cone_dirs(
    repo_root: pathlib.Path | str,
    owned_paths: Iterable[str],
    readonly_paths: Iterable[str] = (),
    *,
    ref: str = "HEAD",
) -> tuple[str, ...]:
    """Compute minimal sparse-checkout `--cone` directories covering owned + readonly paths."""
    root = pathlib.Path(repo_root).resolve()
    dirs: list[str] = []
    for pat in (*owned_paths, *readonly_paths):
        cone_dir = _cone_dir_for_pattern(root, pat, ref=ref)
        if cone_dir:
            dirs.append(cone_dir)
    return _dedupe_cone_dirs(dirs)


def _is_sparse_worktree(worktree_path: pathlib.Path) -> bool:
    res = _run_git(worktree_path, "config", "--bool", "core.sparseCheckout", timeout=5.0)
    return res.returncode == 0 and res.stdout.strip().lower() == "true"


def _list_sparse_paths(worktree_path: pathlib.Path) -> tuple[str, ...]:
    res = _run_git(worktree_path, "sparse-checkout", "list", timeout=10.0)
    if res.returncode != 0:
        return ()
    return tuple(line.strip() for line in res.stdout.splitlines() if line.strip())


def expand_worktree_readonly(
    worktree_path: pathlib.Path | str,
    rel_path: str,
) -> dict[str, Any]:
    """
    Materialize an extra directory read-only inside a sparse worktree via `git sparse-checkout add`.

    Does NOT alter `owned_paths` enforcement; verification and commit guards continue rejecting
    any edits outside `owned_paths`.
    """
    wt = pathlib.Path(worktree_path).resolve()
    if not wt.is_dir():
        raise WorktreeError(f"Worktree directory does not exist: {wt}")
    if not shutil.which("git"):
        raise WorktreeError("git is unavailable")
    chk = _run_git(wt, "rev-parse", "--is-inside-work-tree", timeout=5.0)
    if chk.returncode != 0 or chk.stdout.strip() != "true":
        raise WorktreeError(f"Not a valid git worktree: {wt}")

    raw = (rel_path or "").strip()
    if not raw:
        raise WorktreeError("Path to include in worktree cannot be empty")
    if pathlib.Path(raw).is_absolute():
        raise WorktreeError(f"Worktree include path must be relative: {rel_path!r}")
    norm = normalize_pattern(raw)
    if not norm or norm == "." or ".." in norm.split("/"):
        raise WorktreeError(f"Invalid relative worktree include path: {rel_path!r}")

    target_dir = _cone_dir_for_pattern(wt, norm, ref="HEAD")
    if not _is_sparse_worktree(wt):
        return {
            "worktree_path": str(wt),
            "requested_path": norm,
            "added_path": target_dir,
            "sparse_enabled": False,
            "already_full": True,
            "sparse_paths": [],
        }

    with _GIT_WORKTREE_LOCK:
        if target_dir:
            res = _run_git(
                wt,
                "sparse-checkout",
                "add",
                "--",
                target_dir,
                timeout=30.0,
                env=_GIT_LFS_SKIP_ENV,
            )
            if res.returncode != 0:
                raise WorktreeError(
                    f"git sparse-checkout add failed for {target_dir!r}: "
                    f"{res.stderr.strip() or res.stdout.strip()}"
                )
        sparse_paths = list(_list_sparse_paths(wt))

    return {
        "worktree_path": str(wt),
        "requested_path": norm,
        "added_path": target_dir,
        "sparse_enabled": True,
        "already_full": False,
        "sparse_paths": sparse_paths,
    }


def should_symlink_node_modules(owned_paths: Iterable[str]) -> bool:
    """
    Return True iff root `node_modules` should be symlinked into the worktree.

    Symlinking is enabled whenever `package.json`, `package-lock.json`, and
    `node_modules` are all outside `owned_paths` (checked with exact glob overlap).
    """
    owned = list(owned_paths)
    if not owned:
        return True
    return not bool(owned_sets_overlap(owned, LOCKFILE_OWNERSHIP_SENTINELS))


def should_symlink_venv(owned_paths: Iterable[str]) -> bool:
    """Return True iff Python `.venv` can be safely shared read-only into the worktree."""
    owned = list(owned_paths)
    if not owned:
        return True
    return not bool(owned_sets_overlap(owned, VENV_OWNERSHIP_SENTINELS))


def shared_cache_env(
    repo_root: pathlib.Path | str,
    *,
    state_dir: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    Return shared package-manager cache environment variables under `<state_dir>/caches/`.

    Provides defaults for `NPM_CONFIG_CACHE`, `UV_CACHE_DIR`, `CARGO_TARGET_DIR`,
    and `GOMODCACHE` while preserving any values already explicitly set in `env`.
    """
    root = pathlib.Path(repo_root).resolve()
    resolved_state = _resolve_state_dir(root, state_dir, env=env)
    caches_root = resolved_state / "caches"
    defaults = {
        "NPM_CONFIG_CACHE": str(caches_root / "npm"),
        "UV_CACHE_DIR": str(caches_root / "uv"),
        "CARGO_TARGET_DIR": str(caches_root / "cargo-target"),
        "GOMODCACHE": str(caches_root / "gomod"),
    }
    source_env = os.environ if env is None else env
    resolved: dict[str, str] = {}
    for key, default_val in defaults.items():
        existing = source_env.get(key, "").strip()
        resolved[key] = existing if existing else default_val
    return resolved


def _read_git_head_bytes(repo_root: pathlib.Path, rel_path: str) -> bytes | None:
    if not shutil.which("git"):
        return None
    res = subprocess.run(
        ["git", "show", f"HEAD:{rel_path}"],
        cwd=str(repo_root),
        capture_output=True,
        timeout=10.0,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def compute_lockfile_hash(
    repo_root: pathlib.Path | str,
    kind: str = "node_modules",
    *,
    from_head: bool = False,
) -> tuple[tuple[str, ...], str] | None:
    """
    Compute a deterministic lockfile/manifest hash for dependency kind (`node_modules` or `.venv`).

    Returns `(matched_files, short_sha256)` or `None` when no relevant lockfile/manifest exists.
    """
    if kind not in DEP_SNAPSHOT_SPECS:
        raise ValueError(f"Unsupported dependency kind: {kind!r} (expected one of {sorted(DEP_SNAPSHOT_SPECS)})")
    root = pathlib.Path(repo_root).resolve()
    spec = DEP_SNAPSHOT_SPECS[kind]
    candidates: tuple[str, ...] = (*spec["lockfiles"], *spec["manifests"])

    found: list[tuple[str, bytes]] = []
    for rel in candidates:
        raw_bytes: bytes | None = None
        if from_head:
            raw_bytes = _read_git_head_bytes(root, rel)
        else:
            p = root / rel
            if p.is_file():
                with contextlib.suppress(OSError):
                    raw_bytes = p.read_bytes()
        if raw_bytes is not None:
            found.append((rel, raw_bytes))

    if not found:
        return None

    hasher = hashlib.sha256()
    matched: list[str] = []
    for rel, raw_bytes in found:
        matched.append(rel)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        hasher.update(f"{rel}:{digest}\n".encode("utf-8"))
    return tuple(matched), hasher.hexdigest()[:16]


def clone_dep_dir(
    source_dir: pathlib.Path | str,
    target_dir: pathlib.Path | str,
) -> str:
    """
    Clone a dependency directory using Copy-on-Write `reflink` when supported,
    falling back gracefully to an isolated copy without ever mutating `source_dir`.

    Returns `"cow_reflink"` when `cp --reflink=auto` (Linux) or `cp -cR` (macOS) succeeds,
    or `"isolated_copy"` when falling back to `shutil.copytree`.
    """
    src = pathlib.Path(source_dir).resolve()
    dst = pathlib.Path(target_dir)
    if not src.is_dir():
        raise WorktreeError(f"Dependency source directory does not exist: {src}")
    if dst.exists() or dst.is_symlink():
        raise WorktreeError(f"Dependency target already exists: {dst}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    cp_bin = shutil.which("cp")
    if cp_bin:
        if sys.platform.startswith("linux"):
            res = subprocess.run(
                [cp_bin, "-a", "--reflink=auto", "--", str(src), str(dst)],
                capture_output=True,
                text=True,
                timeout=300.0,
            )
            if res.returncode == 0:
                return "cow_reflink"
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)
        elif sys.platform == "darwin":
            res = subprocess.run(
                [cp_bin, "-cR", str(src), str(dst)],
                capture_output=True,
                text=True,
                timeout=300.0,
            )
            if res.returncode == 0:
                return "cow_reflink"
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)

    shutil.copytree(src, dst, symlinks=True)
    return "isolated_copy"


def _snapshot_paths(deps_dir: pathlib.Path, kind: str, lock_hash: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    snap_dir = deps_dir / f"{kind}-{lock_hash}"
    return snap_dir, snap_dir / "content", snap_dir / "meta.json"


def _find_existing_dep_snapshot(
    repo_root: pathlib.Path,
    kind: str,
    *,
    state_dir: pathlib.Path | str | None = None,
) -> DepSnapshotInfo | None:
    lock_info = compute_lockfile_hash(repo_root, kind, from_head=False)
    if lock_info is None:
        return None
    matched, lock_hash = lock_info
    resolved_state = _resolve_state_dir(repo_root, state_dir)
    deps_dir = resolved_state / DEPS_SNAPSHOTS_DIRNAME
    snap_dir, content_dir, meta_path = _snapshot_paths(deps_dir, kind, lock_hash)
    if not content_dir.is_dir():
        return None

    head_sha = ""
    created_at = ""
    if meta_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                head_sha = str(meta.get("head_sha", ""))
                created_at = str(meta.get("created_at", ""))
    return DepSnapshotInfo(
        kind=kind,
        lock_hash=lock_hash,
        lockfiles=matched,
        snapshot_dir=snap_dir,
        content_dir=content_dir,
        meta_path=meta_path,
        head_sha=head_sha,
        created_at=created_at,
        reused=True,
    )


def create_dep_snapshot(
    repo_root: pathlib.Path | str,
    kind: str = "node_modules",
    *,
    state_dir: pathlib.Path | str | None = None,
    source_dir: pathlib.Path | str | None = None,
    force: bool = False,
) -> DepSnapshotInfo | None:
    """
    Create (or reuse) an immutable lockfile-hash dependency snapshot under
    `<state_dir>/deps/<kind>-<hash>/` with a `meta.json` record.

    Returns `None` if no matching lockfile/manifest or source dependency directory exists.
    """
    root = pathlib.Path(repo_root).resolve()
    lock_info = compute_lockfile_hash(root, kind, from_head=False)
    if lock_info is None:
        return None
    matched, lock_hash = lock_info

    src = pathlib.Path(source_dir).resolve() if source_dir is not None else (root / kind)
    if not src.is_dir():
        return None

    resolved_state = _resolve_state_dir(root, state_dir)
    deps_dir = resolved_state / DEPS_SNAPSHOTS_DIRNAME
    snap_dir, content_dir, meta_path = _snapshot_paths(deps_dir, kind, lock_hash)

    with _DEP_SNAPSHOT_LOCK:
        if content_dir.is_dir() and meta_path.is_file() and not force:
            existing = _find_existing_dep_snapshot(root, kind, state_dir=resolved_state)
            if existing is not None:
                return existing

        deps_dir.mkdir(parents=True, exist_ok=True)
        stage_dir = pathlib.Path(
            tempfile.mkdtemp(prefix=f".{kind}-{lock_hash}.", suffix=".tmp", dir=str(deps_dir))
        )
        try:
            stage_content = stage_dir / "content"
            clone_mode = clone_dep_dir(src, stage_content)
            head_sha, _ = _git_head_and_tree(root)
            created_at = _utc_now_iso()
            meta = {
                "schema_version": 1,
                "kind": kind,
                "lock_hash": lock_hash,
                "lockfiles": list(matched),
                "head_sha": head_sha,
                "created_at": created_at,
                "source_path": str(src),
                "content_dir": "content",
                "clone_mode": clone_mode,
                "immutable": True,
            }
            atomic_write_json(stage_dir / "meta.json", meta)
            if snap_dir.exists():
                shutil.rmtree(snap_dir)
            os.replace(stage_dir, snap_dir)
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    return DepSnapshotInfo(
        kind=kind,
        lock_hash=lock_hash,
        lockfiles=matched,
        snapshot_dir=snap_dir,
        content_dir=content_dir,
        meta_path=meta_path,
        head_sha=head_sha,
        created_at=created_at,
        reused=False,
    )


def _provision_dep_kind(
    repo_root: pathlib.Path,
    worktree_path: pathlib.Path,
    owned_paths: Iterable[str],
    kind: str,
    *,
    state_dir: pathlib.Path,
    snapshot_deps: bool = False,
) -> tuple[bool, str, str]:
    """
    Provision a single dependency directory (`node_modules` or `.venv`) for a worktree.

    Returns `(symlinked, isolation_mode, snapshot_dir_str)`.
    Preserves 100% legacy root-symlink behavior when no snapshot exists and `snapshot_deps=False`.
    """
    is_unowned = (
        should_symlink_node_modules(owned_paths)
        if kind == "node_modules"
        else should_symlink_venv(owned_paths)
    )
    root_dep = repo_root / kind
    target = worktree_path / kind

    snap = _find_existing_dep_snapshot(repo_root, kind, state_dir=state_dir)
    if snap is None and snapshot_deps and root_dep.is_dir():
        snap = create_dep_snapshot(repo_root, kind, state_dir=state_dir)

    if is_unowned:
        if snap is not None:
            if target.is_symlink():
                with contextlib.suppress(OSError):
                    if target.resolve() == snap.content_dir.resolve():
                        return True, "snapshot_symlink", str(snap.snapshot_dir)
                return False, "existing_symlink", str(snap.snapshot_dir)
            if target.exists():
                return False, "existing_dir", str(snap.snapshot_dir)
            os.symlink(str(snap.content_dir), str(target), target_is_directory=True)
            return True, "snapshot_symlink", str(snap.snapshot_dir)

        # Backwards-compatible fallback to root symlink when no snapshot exists yet.
        if kind == "node_modules":
            linked = link_shared_node_modules(repo_root, worktree_path, owned_paths)
        else:
            linked = _link_shared_venv(repo_root, worktree_path, owned_paths)
        if linked:
            return True, "root_symlink", ""
        return False, "none", ""

    # Task owns manifests/lockfiles: NEVER symlink shared dependencies!
    if target.is_symlink():
        with contextlib.suppress(OSError):
            target.unlink()
    if target.exists():
        return False, "isolated_existing", str(snap.snapshot_dir) if snap else ""

    if snap is not None:
        clone_mode = clone_dep_dir(snap.content_dir, target)
        return False, clone_mode, str(snap.snapshot_dir)
    return False, "isolated_empty", ""


def _dir_size_bytes(path: pathlib.Path) -> int:
    total = 0
    for root_str, _dirs, files in os.walk(path):
        for fname in files:
            fpath = pathlib.Path(root_str) / fname
            with contextlib.suppress(OSError):
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
    return total


def _list_active_worktrees(repo_root: pathlib.Path) -> list[pathlib.Path]:
    """Return all existing git worktree checkout paths for `repo_root`."""
    paths: list[pathlib.Path] = []
    if shutil.which("git"):
        res = _run_git(repo_root, "worktree", "list", "--porcelain", timeout=15.0)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.startswith("worktree "):
                    wt_path = pathlib.Path(line[len("worktree "):].strip()).resolve()
                    if wt_path.is_dir() and wt_path not in paths:
                        paths.append(wt_path)
    return paths


def gc_dep_snapshots(
    repo_root: pathlib.Path | str,
    *,
    state_dir: pathlib.Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Garbage-collect unused lockfile-hash dependency snapshots under `<state_dir>/deps/`.

    Retains any snapshot that is:
      1. Referenced by an active git worktree (`node_modules` or `.venv` symlink), OR
      2. Matches the current `HEAD` lockfile hash (falling back to working tree if HEAD has none).
    """
    root = pathlib.Path(repo_root).resolve()
    resolved_state = _resolve_state_dir(root, state_dir)
    deps_dir = resolved_state / DEPS_SNAPSHOTS_DIRNAME

    if not deps_dir.is_dir():
        return {
            "deps_dir": str(deps_dir),
            "dry_run": bool(dry_run),
            "kept": [],
            "removed": [],
            "kept_count": 0,
            "removed_count": 0,
            "freed_bytes": 0,
        }

    # 1. Identify current HEAD lockfile snapshot names.
    head_snapshot_names: set[str] = set()
    for kind in DEP_SNAPSHOT_SPECS:
        head_lock = compute_lockfile_hash(root, kind, from_head=True)
        if head_lock is None:
            head_lock = compute_lockfile_hash(root, kind, from_head=False)
        if head_lock is not None:
            head_snapshot_names.add(f"{kind}-{head_lock[1]}")

    # 2. Identify snapshots referenced by any active worktree symlink.
    active_refs: dict[str, list[str]] = {}
    resolved_deps_dir = deps_dir.resolve()
    for wt in _list_active_worktrees(root):
        for kind in DEP_SNAPSHOT_SPECS:
            link = wt / kind
            if not link.is_symlink():
                continue
            try:
                target = link.resolve()
            except OSError:
                continue
            try:
                rel_to_deps = target.relative_to(resolved_deps_dir)
            except ValueError:
                continue
            if rel_to_deps.parts:
                snap_name = rel_to_deps.parts[0]
                active_refs.setdefault(snap_name, []).append(str(wt))

    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    freed_bytes = 0

    with _DEP_SNAPSHOT_LOCK:
        for entry in sorted(deps_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            if entry.name.startswith(".") and entry.name.endswith(".tmp"):
                continue

            reasons: list[str] = []
            ref_wts = active_refs.get(entry.name, [])
            if ref_wts:
                reasons.append("active_worktree")
            if entry.name in head_snapshot_names:
                reasons.append("current_head")

            if reasons:
                kept.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "reasons": reasons,
                        "worktrees": ref_wts,
                    }
                )
            else:
                size_bytes = _dir_size_bytes(entry)
                freed_bytes += size_bytes
                removed.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "size_bytes": size_bytes,
                    }
                )
                if not dry_run:
                    shutil.rmtree(entry)

    return {
        "deps_dir": str(deps_dir),
        "dry_run": bool(dry_run),
        "kept": kept,
        "removed": removed,
        "kept_count": len(kept),
        "removed_count": len(removed),
        "freed_bytes": freed_bytes,
    }


def link_shared_node_modules(
    repo_root: pathlib.Path | str,
    worktree_path: pathlib.Path | str,
    owned_paths: Iterable[str],
) -> bool:
    """
    Symlink `<repo_root>/node_modules` into `<worktree_path>/node_modules` when safe.

    Returns True if the symlink was created or already points to root `node_modules`,
    False when skipped (lockfiles owned, root `node_modules` missing, or real dir exists).
    """
    if not should_symlink_node_modules(owned_paths):
        return False

    root = pathlib.Path(repo_root).resolve()
    wt = pathlib.Path(worktree_path).resolve()
    root_nm = root / "node_modules"
    if not root_nm.is_dir():
        return False

    target_nm = wt / "node_modules"
    if target_nm.is_symlink():
        try:
            if target_nm.resolve() == root_nm.resolve():
                return True
        except OSError:
            pass
        return False
    if target_nm.exists():
        return False

    os.symlink(str(root_nm), str(target_nm), target_is_directory=True)
    return True


def task_branch_name(task_id: str) -> str:
    """Canonical task branch name (`task/<lowercase-id>`)."""
    return f"task/{task_id.strip().lower()}"


def _git_branch_exists(repo_root: pathlib.Path, branch: str) -> bool:
    res = _run_git(repo_root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", timeout=5.0)
    return res.returncode == 0


def provision_worktree(
    repo_root: pathlib.Path | str,
    task: TaskSpec,
    *,
    base_ref: str = "HEAD",
    worktrees_dir: str = DEFAULT_WORKTREES_DIR,
    preserve_branch: bool = True,
    state_dir: pathlib.Path | str | None = None,
    worktree_mode: str | None = None,
    file_threshold: int | None = None,
    size_mb_threshold: float | None = None,
    snapshot_deps: bool = False,
) -> WorktreeInfo:
    """
    Provision an isolated git worktree for `task` using the single adaptive isolation engine.

    - Dynamically measures repository metrics (cached by `HEAD` SHA in `<state_dir>/repo-metrics.json`).
    - Automatically activates `sparse-worktree` (`--no-checkout` + `GIT_LFS_SKIP_SMUDGE=1` +
      `sparse-checkout init --cone` + `set`) when repository scale or Git LFS exceeds thresholds,
      while preserving 100% full-checkout behavior on lightweight repositories.
    - Provisions dependency isolation (`node_modules` and `.venv`) using lockfile-hash snapshots
      and CoW `reflink` (`cp --reflink=auto`) when snapshots are enabled/present, falling back
      cleanly to root symlinking for full backwards compatibility.
    - When `preserve_branch=True` (Harness v2 default), an existing `task/<id>` branch
      is checked out non-destructively so escalated retries keep prior WIP commits.
    """
    root = pathlib.Path(repo_root).resolve()
    if not git_available_with_head(root):
        raise WorktreeError(f"Git repository with valid HEAD is unavailable at {root}")

    resolved_state = _resolve_state_dir(root, state_dir)
    local_settings = _read_local_worktree_settings(root)
    eff_file_threshold = (
        file_threshold
        if file_threshold is not None
        else int(local_settings.get("file_threshold", DEFAULT_SPARSE_FILE_THRESHOLD))
    )
    eff_size_threshold = (
        size_mb_threshold
        if size_mb_threshold is not None
        else float(local_settings.get("size_mb_threshold", DEFAULT_SPARSE_SIZE_MB_THRESHOLD))
    )
    metrics = measure_repo_metrics(
        root,
        state_dir=resolved_state,
        file_threshold=eff_file_threshold,
        size_mb_threshold=eff_size_threshold,
        worktree_mode=worktree_mode,
    )

    owns_entire_repo = any(normalize_pattern(p) == "**" for p in task.owned_paths)
    use_sparse = metrics.recommended_mode == "sparse" and (
        not owns_entire_repo or metrics.worktree_mode_override == "sparse"
    )

    wt_parent = root / worktrees_dir
    wt_dir = wt_parent / task.id
    branch = task_branch_name(task.id)
    reused_branch = False
    sparse_paths: tuple[str, ...] = ()
    effective_mode = "sparse" if use_sparse else "full"

    with _GIT_WORKTREE_LOCK:
        wt_parent.mkdir(parents=True, exist_ok=True)
        branch_exists = _git_branch_exists(root, branch)

        if wt_dir.exists():
            # Verify whether existing dir is already a valid worktree for this branch.
            chk = _run_git(wt_dir, "rev-parse", "--abbrev-ref", "HEAD", timeout=5.0)
            if chk.returncode == 0 and chk.stdout.strip() == branch:
                reused_branch = True
                if _is_sparse_worktree(wt_dir):
                    effective_mode = "sparse"
                    sparse_paths = _list_sparse_paths(wt_dir)
                else:
                    effective_mode = "full"
            else:
                _remove_symlink_node_modules(wt_dir)
                _run_git(root, "worktree", "remove", "--force", str(wt_dir), timeout=30.0)
                if wt_dir.exists():
                    shutil.rmtree(wt_dir)

        if not wt_dir.exists():
            _run_git(root, "worktree", "prune", timeout=15.0)
            if use_sparse:
                target_ref = branch if (branch_exists and preserve_branch) else base_ref
                cone_dirs = compute_sparse_cone_dirs(
                    root,
                    task.owned_paths,
                    task.readonly_paths,
                    ref=target_ref,
                )
                if branch_exists and preserve_branch:
                    res = _run_git(
                        root,
                        "worktree",
                        "add",
                        "--no-checkout",
                        str(wt_dir),
                        branch,
                        timeout=30.0,
                        env=_GIT_LFS_SKIP_ENV,
                    )
                    reused_branch = True
                else:
                    if branch_exists and not preserve_branch:
                        _run_git(root, "branch", "-D", branch, timeout=15.0)
                    res = _run_git(
                        root,
                        "worktree",
                        "add",
                        "--no-checkout",
                        "-b",
                        branch,
                        str(wt_dir),
                        base_ref,
                        timeout=30.0,
                        env=_GIT_LFS_SKIP_ENV,
                    )
                if res.returncode != 0:
                    raise WorktreeError(
                        f"git worktree add (--no-checkout) failed for {task.id}: "
                        f"{res.stderr.strip() or res.stdout.strip()}"
                    )
                try:
                    init_res = _run_git(
                        wt_dir,
                        "sparse-checkout",
                        "init",
                        "--cone",
                        timeout=30.0,
                        env=_GIT_LFS_SKIP_ENV,
                    )
                    if init_res.returncode != 0:
                        raise WorktreeError(
                            f"git sparse-checkout init failed for {task.id}: "
                            f"{init_res.stderr.strip() or init_res.stdout.strip()}"
                        )
                    set_args = (
                        ("sparse-checkout", "set", "--", *cone_dirs)
                        if cone_dirs
                        else ("sparse-checkout", "set")
                    )
                    set_res = _run_git(
                        wt_dir,
                        *set_args,
                        timeout=30.0,
                        env=_GIT_LFS_SKIP_ENV,
                    )
                    if set_res.returncode != 0:
                        raise WorktreeError(
                            f"git sparse-checkout set failed for {task.id}: "
                            f"{set_res.stderr.strip() or set_res.stdout.strip()}"
                        )
                    co_res = _run_git(
                        wt_dir,
                        "checkout",
                        "-q",
                        "HEAD",
                        timeout=30.0,
                        env=_GIT_LFS_SKIP_ENV,
                    )
                    if co_res.returncode != 0:
                        raise WorktreeError(
                            f"git checkout failed in sparse worktree for {task.id}: "
                            f"{co_res.stderr.strip() or co_res.stdout.strip()}"
                        )
                except Exception:
                    _run_git(root, "worktree", "remove", "--force", str(wt_dir), timeout=30.0)
                    if wt_dir.exists():
                        shutil.rmtree(wt_dir, ignore_errors=True)
                    raise
                sparse_paths = _list_sparse_paths(wt_dir)
                effective_mode = "sparse"
            else:
                if branch_exists and preserve_branch:
                    res = _run_git(root, "worktree", "add", str(wt_dir), branch, timeout=30.0)
                    reused_branch = True
                else:
                    if branch_exists and not preserve_branch:
                        _run_git(root, "branch", "-D", branch, timeout=15.0)
                    res = _run_git(root, "worktree", "add", "-b", branch, str(wt_dir), base_ref, timeout=30.0)
                if res.returncode != 0:
                    raise WorktreeError(
                        f"git worktree add failed for {task.id}: {res.stderr.strip() or res.stdout.strip()}"
                    )
                effective_mode = "full"

    nm_linked, nm_mode, nm_snap = _provision_dep_kind(
        root,
        wt_dir,
        task.owned_paths,
        "node_modules",
        state_dir=resolved_state,
        snapshot_deps=snapshot_deps,
    )
    venv_linked, venv_mode, venv_snap = _provision_dep_kind(
        root,
        wt_dir,
        task.owned_paths,
        ".venv",
        state_dir=resolved_state,
        snapshot_deps=snapshot_deps,
    )
    dep_isolation: dict[str, str] = {"node_modules": nm_mode, ".venv": venv_mode}
    dep_snapshots: dict[str, str] = {}
    if nm_snap:
        dep_snapshots["node_modules"] = nm_snap
    if venv_snap:
        dep_snapshots[".venv"] = venv_snap
    caches = shared_cache_env(root, state_dir=resolved_state)

    try:
        rel_path = str(wt_dir.relative_to(root))
    except ValueError:
        rel_path = str(wt_dir)

    return WorktreeInfo(
        task_id=task.id,
        worktree_path=wt_dir,
        relative_path=rel_path,
        branch=branch,
        node_modules_symlinked=nm_linked,
        reused_branch=reused_branch,
        worktree_mode=effective_mode,
        sparse_paths=sparse_paths,
        venv_symlinked=venv_linked,
        dep_isolation=dep_isolation,
        dep_snapshots=dep_snapshots,
        cache_env=caches,
        repo_metrics=metrics,
    )


def _link_shared_venv(
    repo_root: pathlib.Path,
    worktree_path: pathlib.Path,
    owned_paths: Iterable[str],
) -> bool:
    """Symlink `<repo_root>/.venv` into `<worktree_path>/.venv` when Python manifests are unowned."""
    if owned_sets_overlap(owned_paths, VENV_OWNERSHIP_SENTINELS):
        return False
    root_venv = repo_root / ".venv"
    if not root_venv.exists():
        return False
    target = worktree_path / ".venv"
    if target.is_symlink():
        try:
            if target.resolve() == root_venv.resolve():
                return True
        except OSError:
            pass
        return False
    if target.exists():
        return False
    try:
        os.symlink(str(root_venv), str(target), target_is_directory=True)
        return True
    except OSError:
        return False


def _remove_symlink_node_modules(worktree_path: pathlib.Path) -> None:
    for dep_dir in ("node_modules", ".venv"):
        p = worktree_path / dep_dir
        if p.is_symlink():
            with contextlib.suppress(OSError):
                p.unlink()


def cleanup_worktree(
    repo_root: pathlib.Path | str,
    worktree_path: pathlib.Path | str | None,
    *,
    remove_branch: bool = False,
    branch: str | None = None,
) -> None:
    """Safely remove a git worktree without following a symlinked `node_modules`."""
    if not worktree_path or not shutil.which("git"):
        return
    root = pathlib.Path(repo_root).resolve()
    wt = pathlib.Path(worktree_path)
    if not wt.is_absolute():
        wt = (root / wt).resolve()

    with _GIT_WORKTREE_LOCK:
        if wt.exists() or wt.is_symlink():
            _remove_symlink_node_modules(wt)
            _run_git(root, "worktree", "remove", "--force", str(wt), timeout=30.0)
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
        _run_git(root, "worktree", "prune", timeout=15.0)
        if remove_branch and branch:
            _run_git(root, "branch", "-D", branch, timeout=15.0)


# ---------------------------------------------------------------------------
# Automatic Background Python Lease Heartbeat & WIP Checkpointing
# ---------------------------------------------------------------------------


class AutoHeartbeat:
    """
    Background Python lease keeper for headless CLI agents and long commands.

    Periodically renews `coordinator.heartbeat(...)` in a daemon thread so LLMs
    never spend inference turns issuing manual heartbeat calls. Optionally creates
    non-destructive WIP git commits for owned files on the task branch.
    """

    def __init__(
        self,
        coordinator: LeaseCoordinator,
        task_id: str,
        agent_id: str,
        *,
        ttl_sec: int = 240,
        interval_sec: float | None = None,
        note: str = "auto-heartbeat",
        worktree_path: pathlib.Path | str | None = None,
        owned_paths: Iterable[str] = (),
        wip_checkpoint: bool = False,
        on_heartbeat: Callable[[LeaseRecord], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._coordinator = coordinator
        self.task_id = task_id
        self.agent_id = agent_id
        self.ttl_sec = ttl_sec
        if interval_sec is not None:
            self.interval_sec = max(0.01, float(interval_sec))
        else:
            self.interval_sec = min(60.0, max(1.0, ttl_sec / 3.0))
        self.note = note
        self.worktree_path = pathlib.Path(worktree_path) if worktree_path is not None else None
        self.owned_paths = tuple(owned_paths)
        self.wip_checkpoint = wip_checkpoint
        self._on_heartbeat = on_heartbeat
        self._on_error = on_error

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._beat_count = 0
        self._checkpoint_count = 0
        self._last_heartbeat_at: str | None = None
        self._errors: list[str] = []

    @property
    def beat_count(self) -> int:
        with self._lock:
            return self._beat_count

    @property
    def checkpoint_count(self) -> int:
        with self._lock:
            return self._checkpoint_count

    @property
    def last_heartbeat_at(self) -> str | None:
        with self._lock:
            return self._last_heartbeat_at

    @property
    def errors(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._errors)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> AutoHeartbeat:
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"harness-heartbeat-{self.task_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self, join_timeout: float = 5.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=join_timeout)

    def __enter__(self) -> AutoHeartbeat:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _try_wip_checkpoint(self) -> bool:
        """Create a WIP commit on the task branch for dirty files within `owned_paths`."""
        if not self.wip_checkpoint or self.worktree_path is None or not self.worktree_path.is_dir():
            return False
        if not shutil.which("git"):
            return False
        try:
            status = _run_git(self.worktree_path, "status", "--porcelain", "-uall", timeout=10.0)
            if status.returncode != 0 or not status.stdout.strip():
                return False

            candidate_paths: list[str] = []
            for line in status.stdout.splitlines():
                if len(line) < 4:
                    continue
                raw = line[3:].strip()
                if " -> " in raw:
                    raw = raw.split(" -> ", 1)[1].strip()
                raw = raw.strip('"')
                norm = normalize_pattern(raw)
                if (
                    not norm
                    or norm in ("node_modules", ".venv")
                    or norm.startswith("node_modules/")
                    or norm.startswith(".venv/")
                ):
                    continue
                if self.owned_paths and not path_matches_any(norm, self.owned_paths):
                    continue
                candidate_paths.append(norm)

            if not candidate_paths:
                return False

            add_res = _run_git(self.worktree_path, "add", "--", *candidate_paths, timeout=10.0)
            if add_res.returncode != 0:
                return False

            diff_chk = _run_git(self.worktree_path, "diff", "--cached", "--quiet", timeout=5.0)
            if diff_chk.returncode == 0:
                return False

            commit_res = _run_git(
                self.worktree_path,
                "commit",
                "--no-verify",
                "-m",
                f"wip({self.task_id}): auto-checkpoint",
                timeout=15.0,
            )
            return commit_res.returncode == 0
        except Exception:
            return False

    def _tick(self) -> None:
        checkpointed = self._try_wip_checkpoint()
        note = f"{self.note} (wip-checkpoint)" if checkpointed else self.note
        try:
            record = self._coordinator.heartbeat(
                self.task_id,
                self.agent_id,
                ttl_sec=self.ttl_sec,
                increment_iteration=False,
                note=note,
            )
            with self._lock:
                self._beat_count += 1
                if checkpointed:
                    self._checkpoint_count += 1
                self._last_heartbeat_at = record.last_heartbeat or _utc_now_iso()
            if self._on_heartbeat is not None:
                self._on_heartbeat(record)
        except Exception as exc:
            with self._lock:
                self._errors.append(str(exc))
            if self._on_error is not None:
                self._on_error(exc)

    def _run_loop(self) -> None:
        while not self._stop_event.wait(timeout=self.interval_sec):
            if self._stop_event.is_set():
                break
            self._tick()


# ---------------------------------------------------------------------------
# Synchronous Command Wrapper (`exec_with_heartbeat`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecResult:
    """Result returned by `exec_with_heartbeat`."""

    command: str | tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    duration_sec: float = 0.0
    timed_out: bool = False
    heartbeat_count: int = 0
    heartbeat_errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def exec_with_heartbeat(
    command: str | Sequence[str],
    coordinator: LeaseCoordinator,
    task_id: str,
    agent_id: str,
    *,
    cwd: pathlib.Path | str | None = None,
    ttl_sec: int = 240,
    heartbeat_interval_sec: float | None = None,
    timeout_sec: float | None = None,
    env: Mapping[str, str] | None = None,
    shell: bool | None = None,
    note: str = "exec-heartbeat",
    capture_output: bool = True,
    stdin_text: str | None = None,
) -> ExecResult:
    """
    Execute a synchronous command while automatically renewing the task lease in Python.

    Designed for long-running verification or build commands (e.g., Playwright E2E)
    in single-agent or native-subagent mode.
    """
    use_shell = isinstance(command, str) if shell is None else shell
    exec_cmd: Any = command if use_shell else list(command)
    recorded_cmd: str | tuple[str, ...] = command if isinstance(command, str) else tuple(str(x) for x in command)
    proc_env = os.environ.copy() if env is None else dict(env)

    started = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    returncode = 1

    with AutoHeartbeat(
        coordinator,
        task_id,
        agent_id,
        ttl_sec=ttl_sec,
        interval_sec=heartbeat_interval_sec,
        note=note,
    ) as hb:
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd) if cwd is not None else None,
            "env": proc_env,
            "shell": use_shell,
            "text": True,
            "stdin": subprocess.PIPE if stdin_text is not None else None,
            "stdout": subprocess.PIPE if capture_output else None,
            "stderr": subprocess.PIPE if capture_output else None,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(exec_cmd, **popen_kwargs)
        try:
            out, err = proc.communicate(input=stdin_text, timeout=timeout_sec)
            stdout = out or ""
            stderr = err or ""
            returncode = proc.returncode if proc.returncode is not None else 1
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(proc)
            with contextlib.suppress(Exception):
                out, err = proc.communicate(timeout=2.0)
                stdout = out or ""
                stderr = err or ""
            returncode = 124

    return ExecResult(
        command=recorded_cmd,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        duration_sec=round(time.monotonic() - started, 4),
        timed_out=timed_out,
        heartbeat_count=hb.beat_count,
        heartbeat_errors=hb.errors,
    )


# ---------------------------------------------------------------------------
# Runner Profile Resolution & Command Template Expansion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunnerProfile:
    """Resolved headless CLI runner configuration."""

    command: str | tuple[str, ...]
    name: str = "default"
    runtime: str = "generic"
    pass_prompt_stdin: bool = True
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.command, str):
            object.__setattr__(self, "command", tuple(str(x) for x in self.command))
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))


def _load_local_config(root: pathlib.Path | str | None) -> dict[str, Any]:
    if root is None:
        return {}
    cfg_path = pathlib.Path(root) / LOCAL_CONFIG_REL
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RunnerConfigError(f"Failed to parse {cfg_path}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def resolve_runner_profile(
    explicit_cmd: str | Sequence[str] | RunnerProfile | None = None,
    *,
    root: pathlib.Path | str | None = None,
    profile_name: str | None = None,
    runtime: str | None = None,
    env: Mapping[str, str] | None = None,
) -> RunnerProfile:
    """
    Resolve the headless CLI runner command using canonical precedence:
      1. Explicit `explicit_cmd` argument (`RunnerProfile`, `str`, or argv sequence)
      2. `HARNESS_RUNNER_CMD` environment variable
      3. `.harness/local.json` (`runner.profiles.<profile>`, `runner.cmd`, or `runner_cmd`)
    """
    environ = os.environ if env is None else env
    resolved_rt = detect_runtime(runtime, env=environ)

    if isinstance(explicit_cmd, RunnerProfile):
        return explicit_cmd

    if explicit_cmd is not None:
        if isinstance(explicit_cmd, str):
            if not explicit_cmd.strip():
                raise RunnerConfigError("Explicit runner command cannot be empty.")
            return RunnerProfile(command=explicit_cmd.strip(), name="explicit", runtime=resolved_rt)
        argv = tuple(str(a) for a in explicit_cmd)
        if not argv:
            raise RunnerConfigError("Explicit runner command argv cannot be empty.")
        return RunnerProfile(command=argv, name="explicit", runtime=resolved_rt)

    env_cmd = environ.get(ENV_RUNNER_CMD, "").strip()
    if env_cmd:
        return RunnerProfile(command=env_cmd, name="env", runtime=resolved_rt)

    local_cfg = _load_local_config(root)
    chosen_profile = profile_name or environ.get(ENV_RUNNER_PROFILE, "").strip() or None

    runner_cfg = local_cfg.get("runner")
    if isinstance(runner_cfg, dict):
        profiles = runner_cfg.get("profiles")
        if isinstance(profiles, dict):
            selected_name = chosen_profile or runner_cfg.get("default_profile")
            if selected_name:
                if selected_name not in profiles:
                    raise RunnerConfigError(
                        f"Runner profile {selected_name!r} not found in .harness/local.json "
                        f"(available: {sorted(profiles)})"
                    )
                entry = profiles[selected_name]
                return _parse_profile_entry(entry, name=str(selected_name), default_runtime=resolved_rt)

        if runner_cfg.get("cmd"):
            return _parse_profile_entry(runner_cfg, name="local", default_runtime=resolved_rt)

    if local_cfg.get("runner_cmd"):
        return _parse_profile_entry(local_cfg["runner_cmd"], name="local", default_runtime=resolved_rt)

    raise RunnerConfigError(
        "No headless runner command configured. Set HARNESS_RUNNER_CMD, pass runner_cmd, "
        "or configure `runner.cmd` in .harness/local.json."
    )


def _parse_profile_entry(entry: Any, *, name: str, default_runtime: str) -> RunnerProfile:
    if isinstance(entry, str) and entry.strip():
        return RunnerProfile(command=entry.strip(), name=name, runtime=default_runtime)
    if isinstance(entry, list) and entry:
        return RunnerProfile(command=tuple(str(x) for x in entry), name=name, runtime=default_runtime)
    if isinstance(entry, dict) and entry.get("cmd"):
        cmd = entry["cmd"]
        if isinstance(cmd, str):
            cmd_val: str | tuple[str, ...] = cmd.strip()
        elif isinstance(cmd, list) and cmd:
            cmd_val = tuple(str(x) for x in cmd)
        else:
            raise RunnerConfigError(f"Invalid runner command in profile {name!r}: {cmd!r}")
        raw_env = entry.get("env") or {}
        extra_env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        rt = normalize_runtime(entry.get("runtime")) if entry.get("runtime") else default_runtime
        return RunnerProfile(
            command=cmd_val,
            name=name,
            runtime=rt,
            pass_prompt_stdin=bool(entry.get("pass_prompt_stdin", True)),
            env=extra_env,
        )
    raise RunnerConfigError(f"Invalid runner profile {name!r}: {entry!r}")


_PLACEHOLDER_RE = re.compile(r'(["\']?)\{([a-z_]+)\}(\1)')


def expand_runner_command(
    command: str | Sequence[str],
    context: Mapping[str, str],
) -> tuple[str | list[str], bool]:
    """
    Expand runner command placeholders safely.

    Returns `(expanded_command, uses_shell)`.
    For shell string commands, unquoted `{placeholder}` values are `shlex.quote`-escaped
    while quoted `"{placeholder}"` values are safely escaped for their surrounding quote.
    For argv sequences, each element is formatted directly without invoking a shell.
    """
    if isinstance(command, str):
        def _replace(match: re.Match[str]) -> str:
            quote = match.group(1)
            key = match.group(2)
            if key not in context:
                return match.group(0)
            val = context[key]
            if quote == '"':
                escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
                return f'"{escaped}"'
            if quote == "'":
                return shlex.quote(val)
            return shlex.quote(val)

        return _PLACEHOLDER_RE.sub(_replace, command), True

    argv: list[str] = []
    for part in command:
        rendered = str(part)
        for key, val in context.items():
            rendered = rendered.replace("{" + key + "}", val)
        argv.append(rendered)
    return argv, False


# ---------------------------------------------------------------------------
# Headless Execution (`run_task` & Parallel `run_wave`)
# ---------------------------------------------------------------------------


VerifyCallback = Callable[[TaskSpec, pathlib.Path, str, int], VerificationReceipt]
EscalateCallback = Callable[[TaskSpec, int, str, str], None]


@dataclass(frozen=True)
class TaskRunResult:
    """Structured outcome of a single headless task execution."""

    task_id: str
    agent_id: str
    status: TaskStatus
    attempt: int = 1
    returncode: int = 0
    worktree_path: str | None = None
    branch: str | None = None
    node_modules_symlinked: bool = False
    heartbeat_count: int = 0
    checkpoint_count: int = 0
    duration_sec: float = 0.0
    timed_out: bool = False
    escalated: bool = False
    error: str | None = None
    error_sig: str | None = None
    stdout: str = ""
    stderr: str = ""
    receipt: VerificationReceipt | None = None

    @property
    def ok(self) -> bool:
        return self.status in (TaskStatus.VERIFIED, TaskStatus.MERGED, TaskStatus.DONE)


@dataclass(frozen=True)
class WaveRunResult:
    """Aggregated outcome of executing a conflict-free parallel wave."""

    wave_task_ids: tuple[str, ...]
    results: tuple[TaskRunResult, ...]
    duration_sec: float = 0.0

    def __iter__(self) -> Iterator[TaskRunResult]:
        # Iterating a wave result yields its per-task results (relied upon by `cli.py run-wave`).
        return iter(self.results)

    def __len__(self) -> int:
        return len(self.results)

    @property
    def succeeded(self) -> tuple[str, ...]:
        return tuple(r.task_id for r in self.results if r.ok)

    @property
    def failed(self) -> tuple[str, ...]:
        return tuple(r.task_id for r in self.results if not r.ok)

    @property
    def escalated(self) -> tuple[str, ...]:
        return tuple(r.task_id for r in self.results if r.escalated)

    @property
    def all_passed(self) -> bool:
        return bool(self.results) and all(r.ok for r in self.results)


def run_default_verify(
    task: TaskSpec,
    exec_cwd: pathlib.Path,
    agent_id: str,
    attempt: int,
    *,
    env: Mapping[str, str] | None = None,
    base_branch: str = "main",
) -> VerificationReceipt:
    """
    Execute every command in `task.verify_commands` inside `exec_cwd` and build a receipt.

    Used by `run_task` when no external HMAC verifier (`verify_fn`) is injected. Like `cli.py verify`
    (`committed_boundary_violations`), files committed on the task branch since `base_branch` that fall
    outside `task.owned_paths` fail the receipt (exit code 3).
    """
    exit_codes: list[int] = []
    failure_summaries: list[str] = []
    proc_env = os.environ.copy() if env is None else dict(env)

    for cmd in task.verify_commands:
        res = subprocess.run(
            cmd,
            cwd=str(exec_cwd),
            env=proc_env,
            shell=True,
            capture_output=True,
            text=True,
            timeout=max(30, task.timeout_sec),
        )
        exit_codes.append(res.returncode)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else f"exit={res.returncode}"
            failure_summaries.append(f"`{cmd}` failed ({res.returncode}): {tail}")

    boundary = committed_boundary_violations(exec_cwd, task.owned_paths, base_branch)
    if boundary:
        exit_codes.append(3)
        failure_summaries.append("committed files outside owned_paths: " + ", ".join(boundary))

    head_sha, tree_sha = _git_head_and_tree(exec_cwd)
    passed = all(code == 0 for code in exit_codes)
    summary = "all verification commands passed" if passed else "; ".join(failure_summaries)
    receipt = VerificationReceipt(
        task_id=task.id,
        agent_id=agent_id,
        attempt=attempt,
        verified_at=_utc_now_iso(),
        head_sha=head_sha,
        tree_sha=tree_sha,
        commands=task.verify_commands,
        passed=passed,
        exit_codes=tuple(exit_codes),
        worktree_path=str(exec_cwd),
        summary=summary,
    )
    # Sign with the repo-local HMAC secret so the receipt is verifiable (best effort outside git).
    try:
        from . import security as _security

        receipt = _security.sign_receipt(receipt, _security.load_or_create_secret(exec_cwd))
    except Exception:
        pass
    return receipt


def committed_boundary_violations(
    exec_cwd: pathlib.Path, owned_paths: Sequence[str], base_branch: str = "main"
) -> list[str]:
    """Files committed in `<merge-base(base_branch)>..HEAD` outside `owned_paths` (mirrors `cli.py verify`).

    Returns `[]` outside git, when `base_branch` does not exist, or when HEAD is `base_branch` itself.
    """
    if not git_available_with_head(exec_cwd):
        return []
    if _run_git(exec_cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{base_branch}", timeout=10.0).returncode != 0:
        return []
    if _run_git(exec_cwd, "rev-parse", "--abbrev-ref", "HEAD", timeout=10.0).stdout.strip() == base_branch:
        return []
    from . import security as _security

    try:
        report = _security.check_owned_boundaries(exec_cwd, tuple(owned_paths), base_branch, include_uncommitted=False)
    except Exception as exc:  # pragma: no cover - defensive
        return [f"boundary check failed: {exc}"]
    return list(report.committed_violations)


def _derive_error_sig(returncode: int, timed_out: bool, stderr: str) -> str:
    if timed_out:
        return "TIMEOUT"
    for line in reversed(stderr.splitlines()):
        cleaned = line.strip()
        if cleaned:
            token = re.sub(r"[^A-Za-z0-9_]+", "_", cleaned[:40]).strip("_").upper()
            if token:
                return f"EXIT_{returncode}_{token[:24]}"
    return f"EXIT_{returncode}"


def run_task(
    task: TaskSpec,
    coordinator: LeaseCoordinator,
    repo_root: pathlib.Path | str,
    *,
    runner_cmd: str | Sequence[str] | RunnerProfile | None = None,
    board: TaskBoardProvider | None = None,
    runtime: str | None = None,
    profile_name: str | None = None,
    agent_id: str | None = None,
    attempt: int = 1,
    max_attempts: int = 3,
    grant: DispatchGrant | None = None,
    use_worktree: bool = True,
    worktrees_dir: str = DEFAULT_WORKTREES_DIR,
    heartbeat_interval_sec: float | None = None,
    wip_checkpoint: bool = False,
    timeout_sec: float | None = None,
    verify_fn: VerifyCallback | None = None,
    on_escalate: EscalateCallback | None = None,
    env: Mapping[str, str] | None = None,
    already_claimed: bool = False,
    preserve_work_on_fail: bool = True,
    cleanup_worktree_on_fail: bool = False,
    state_dir: pathlib.Path | str | None = None,
    worktree_mode: str | None = None,
    snapshot_deps: bool = False,
) -> TaskRunResult:
    """
    Execute a single task headlessly via an external CLI agent with auto-heartbeats.

    Lifecycle:
      1. Resolve runner profile & runtime; check `owned_paths` + `exclusive_resources` conflicts.
      2. Claim exclusive lease via `coordinator.claim(...)`.
      3. Provision isolated git worktree (auto-symlinking `node_modules` when safe).
      4. Spawn external CLI agent while `AutoHeartbeat` renews the lease in background.
      5. Run objective verification (`verify_fn` or `task.verify_commands`) inside worktree.
      6. On success: `coordinator.mark_verified(...)` (and update board if supplied).
      7. On failure/timeout: cleanly `coordinator.release(...)` with escalation vs block status,
         preserving prior branch commits for the next attempt.
    """
    started = time.monotonic()
    root = pathlib.Path(repo_root).resolve()
    base_env = os.environ.copy() if env is None else dict(env)

    profile = resolve_runner_profile(
        runner_cmd,
        root=root,
        profile_name=profile_name,
        runtime=runtime,
        env=base_env,
    )
    resolved_rt = detect_runtime(runtime or profile.runtime, env=base_env)
    resolved_agent = agent_id or f"{resolved_rt}-{task.id.lower()}-att{attempt}"
    effective_timeout = float(timeout_sec) if timeout_sec is not None else float(task.timeout_sec)

    # 1. Conflict check & atomic lease acquisition
    if not already_claimed:
        assert_claim_conflict_free(task, coordinator.list_leases(), ignore_agent_id=resolved_agent)
        coordinator.claim(
            task.id,
            resolved_agent,
            ttl_sec=task.heartbeat_ttl_sec,
            timeout_sec=int(effective_timeout),
            owned_paths=task.owned_paths,
            exclusive_resources=task.exclusive_resources,
            runtime=resolved_rt,
            attempt=attempt,
        )

    wt_info: WorktreeInfo | None = None
    exec_cwd = root
    heartbeat_count = 0
    checkpoint_count = 0
    stdout = ""
    stderr = ""
    returncode = 1
    timed_out = False

    def _fail_and_escalate(reason: str, err_sig: str, rc: int = 1) -> TaskRunResult:
        escalated = attempt < max_attempts
        release_status = TaskStatus.FAILED if escalated else TaskStatus.BLOCKED
        with contextlib.suppress(Exception):
            coordinator.release(
                task.id,
                resolved_agent,
                status=release_status,
                reason=reason,
                preserve_work=preserve_work_on_fail,
            )
        if board is not None:
            with contextlib.suppress(Exception):
                board.update_status(task.id, TaskStatus.PENDING if escalated else TaskStatus.BLOCKED)
        if escalated and on_escalate is not None:
            with contextlib.suppress(Exception):
                on_escalate(task, attempt + 1, reason, err_sig)
        if cleanup_worktree_on_fail and wt_info is not None:
            cleanup_worktree(
                root,
                wt_info.worktree_path,
                remove_branch=not preserve_work_on_fail,
                branch=wt_info.branch,
            )
        return TaskRunResult(
            task_id=task.id,
            agent_id=resolved_agent,
            status=release_status,
            attempt=attempt,
            returncode=rc,
            worktree_path=wt_info.relative_path if wt_info else None,
            branch=wt_info.branch if wt_info else None,
            node_modules_symlinked=wt_info.node_modules_symlinked if wt_info else False,
            heartbeat_count=heartbeat_count,
            checkpoint_count=checkpoint_count,
            duration_sec=round(time.monotonic() - started, 4),
            timed_out=timed_out,
            escalated=escalated,
            error=reason,
            error_sig=err_sig,
            stdout=stdout,
            stderr=stderr,
        )

    # 2. Provision isolated git worktree (adaptive full/sparse + dep isolation)
    try:
        if use_worktree and git_available_with_head(root):
            wt_info = provision_worktree(
                root,
                task,
                worktrees_dir=worktrees_dir,
                preserve_branch=True,
                state_dir=state_dir,
                worktree_mode=worktree_mode,
                snapshot_deps=snapshot_deps,
            )
            exec_cwd = wt_info.worktree_path
    except Exception as exc:
        return _fail_and_escalate(f"Worktree provisioning failed: {exc}", "WORKTREE_ERROR", rc=2)

    # 3. Render compact prompt into a temporary file outside the worktree
    try:
        prompt_text = render_dispatch_prompt(
            task,
            resolved_agent,
            runtime=resolved_rt,
            attempt=attempt,
            max_attempts=max_attempts,
            grant=grant,
            worktree_path=str(exec_cwd),
            branch=wt_info.branch if wt_info else None,
            mode="headless",
            auto_heartbeat=True,
            env=base_env,
        )
    except Exception as exc:
        return _fail_and_escalate(f"Prompt rendering failed: {exc}", "PROMPT_ERROR", rc=1)

    try:
        with tempfile.TemporaryDirectory(prefix=f"harness-prompt-{task.id}-") as tmp_dir:
            prompt_file = pathlib.Path(tmp_dir) / f"{task.id}.prompt.md"
            prompt_file.write_text(prompt_text, encoding="utf-8")

            template_ctx = {
                "prompt_file": str(prompt_file),
                "prompt": prompt_text,
                "task_id": task.id,
                "worktree": str(exec_cwd),
                "branch": wt_info.branch if wt_info else "",
                "agent_id": resolved_agent,
                "runtime": resolved_rt,
                "capability": task.capability,
                "effort": grant.resolved_effort if grant else "medium",
                "selector": grant.selector if grant else "default",
                "attempt": str(attempt),
            }
            expanded_cmd, use_shell = expand_runner_command(profile.command, template_ctx)

            proc_env = dict(base_env)
            proc_env.update(profile.env)
            for cache_key, cache_val in shared_cache_env(root, state_dir=state_dir, env=proc_env).items():
                proc_env.setdefault(cache_key, cache_val)
            proc_env.update(
                {
                    "HARNESS_TASK_ID": task.id,
                    "HARNESS_AGENT_ID": resolved_agent,
                    "HARNESS_RUNTIME": resolved_rt,
                    "HARNESS_WORKTREE": str(exec_cwd),
                    "HARNESS_BRANCH": wt_info.branch if wt_info else "",
                    "HARNESS_PROMPT_FILE": str(prompt_file),
                    "HARNESS_CAPABILITY": task.capability,
                    "HARNESS_ATTEMPT": str(attempt),
                    "HARNESS_OWNED_PATHS": json.dumps(list(task.owned_paths)),
                    "HARNESS_EXCLUSIVE_RESOURCES": json.dumps(list(task.exclusive_resources)),
                    "HARNESS_AUTO_HEARTBEAT": "1",
                }
            )

            # 4. Run external CLI agent under automatic Python background heartbeat
            with AutoHeartbeat(
                coordinator,
                task.id,
                resolved_agent,
                ttl_sec=task.heartbeat_ttl_sec,
                interval_sec=heartbeat_interval_sec,
                note=f"runner:{resolved_rt}",
                worktree_path=exec_cwd if wt_info is not None else None,
                owned_paths=task.owned_paths,
                wip_checkpoint=wip_checkpoint,
            ) as hb:
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(exec_cwd),
                    "env": proc_env,
                    "shell": use_shell,
                    "text": True,
                    "stdin": subprocess.PIPE if profile.pass_prompt_stdin else None,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                }
                if os.name == "posix":
                    popen_kwargs["start_new_session"] = True

                proc = subprocess.Popen(expanded_cmd, **popen_kwargs)
                try:
                    out, err = proc.communicate(
                        input=prompt_text if profile.pass_prompt_stdin else None,
                        timeout=effective_timeout,
                    )
                    stdout = out or ""
                    stderr = err or ""
                    returncode = proc.returncode if proc.returncode is not None else 1
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _terminate_process_tree(proc)
                    with contextlib.suppress(Exception):
                        out, err = proc.communicate(timeout=2.0)
                        stdout = out or ""
                        stderr = err or ""
                    returncode = 124

            heartbeat_count = hb.beat_count
            checkpoint_count = hb.checkpoint_count
    except Exception as exc:
        return _fail_and_escalate(f"Runner execution error: {exc}", "RUNNER_EXCEPTION", rc=1)

    if timed_out:
        return _fail_and_escalate(
            f"Runner timed out after {effective_timeout}s",
            "TIMEOUT",
            rc=returncode,
        )

    if returncode != 0:
        err_sig = _derive_error_sig(returncode, False, stderr)
        err_tail = (stderr.strip().splitlines() or [f"exit code {returncode}"])[-1]
        return _fail_and_escalate(
            f"Runner exited with code {returncode}: {err_tail}",
            err_sig,
            rc=returncode,
        )

    # 5. Objective verification gate (zero trust in exit code/prose alone)
    try:
        if verify_fn is not None:
            receipt = verify_fn(task, exec_cwd, resolved_agent, attempt)
        else:
            verify_env = dict(base_env)
            for cache_key, cache_val in shared_cache_env(root, state_dir=state_dir, env=verify_env).items():
                verify_env.setdefault(cache_key, cache_val)
            receipt = run_default_verify(task, exec_cwd, resolved_agent, attempt, env=verify_env)
    except Exception as exc:
        return _fail_and_escalate(f"Verification error: {exc}", "VERIFY_EXCEPTION", rc=1)

    if not receipt.passed:
        return _fail_and_escalate(
            f"Verification failed: {receipt.summary or 'non-zero exit code'}",
            "VERIFY_FAILED",
            rc=1,
        )

    # 6. Mark verified
    try:
        coordinator.mark_verified(task.id, resolved_agent, receipt)
    except Exception as exc:
        return _fail_and_escalate(f"Could not record verification: {exc}", "MARK_VERIFIED_FAILED", rc=1)
    if board is not None:
        board.update_status(task.id, TaskStatus.VERIFIED)

    return TaskRunResult(
        task_id=task.id,
        agent_id=resolved_agent,
        status=TaskStatus.VERIFIED,
        attempt=attempt,
        returncode=0,
        worktree_path=wt_info.relative_path if wt_info else None,
        branch=wt_info.branch if wt_info else None,
        node_modules_symlinked=wt_info.node_modules_symlinked if wt_info else False,
        heartbeat_count=heartbeat_count,
        checkpoint_count=checkpoint_count,
        duration_sec=round(time.monotonic() - started, 4),
        timed_out=False,
        escalated=False,
        stdout=stdout,
        stderr=stderr,
        receipt=receipt,
    )


def run_wave(
    board: TaskBoardProvider,
    coordinator: LeaseCoordinator,
    repo_root: pathlib.Path | str,
    *,
    runner_cmd: str | Sequence[str] | RunnerProfile | None = None,
    runtime: str | None = None,
    profile_name: str | None = None,
    max_tasks: int | None = None,
    max_workers: int | None = None,
    max_attempts: int = 3,
    reserve_before_dispatch: bool = True,
    reserve_ttl_sec: int = 120,
    use_worktree: bool = True,
    worktrees_dir: str = DEFAULT_WORKTREES_DIR,
    heartbeat_interval_sec: float | None = None,
    wip_checkpoint: bool = False,
    timeout_sec: float | None = None,
    verify_fn: VerifyCallback | None = None,
    on_escalate: EscalateCallback | None = None,
    attempt_lookup: Mapping[str, int] | None = None,
    max_attempts_lookup: Mapping[str, int] | None = None,
    env: Mapping[str, str] | None = None,
    preserve_work_on_fail: bool = True,
    cleanup_worktree_on_fail: bool = False,
) -> WaveRunResult:
    """
    Select the next conflict-free parallel wave and execute all tasks concurrently.

    - Reaps stale leases before selecting the wave.
    - Enforces strict `verified` vs `merged` dependency unlocking via `coordinator.is_merged`.
    - Enforces both `owned_paths` and `exclusive_resources` disjointness across the wave.
    - Pre-reserves slots before spawning worker threads to prevent double-dispatch races.
    - Runs each task in an isolated worktree with automatic background Python heartbeats
      and clean error escalation.
    """
    started = time.monotonic()
    root = pathlib.Path(repo_root).resolve()
    base_env = os.environ.copy() if env is None else dict(env)

    # Validate runner configuration up front before reserving any tasks.
    profile = resolve_runner_profile(
        runner_cmd,
        root=root,
        profile_name=profile_name,
        runtime=runtime,
        env=base_env,
    )
    resolved_rt = detect_runtime(runtime or profile.runtime, env=base_env)

    with contextlib.suppress(Exception):
        coordinator.reap_stale()

    all_tasks = board.list_tasks()
    active_leases = coordinator.list_leases()

    merged_ids: set[str] = set()
    for t in all_tasks:
        if t.status.unlocks_dependents or coordinator.is_merged(t.id):
            merged_ids.add(t.id)

    wave = select_conflict_free_wave(
        all_tasks,
        active_leases=active_leases,
        merged_task_ids=merged_ids,
        max_tasks=max_tasks,
    )
    if not wave:
        return WaveRunResult(
            wave_task_ids=(),
            results=(),
            duration_sec=round(time.monotonic() - started, 4),
        )

    # Pre-reserve slots before spawning concurrent workers
    dispatched: list[tuple[TaskSpec, str, int]] = []
    for task in wave:
        attempt = int(attempt_lookup.get(task.id, 1)) if attempt_lookup else 1
        agent_id = f"{resolved_rt}-{task.id.lower()}-att{attempt}"
        if reserve_before_dispatch:
            try:
                coordinator.reserve(
                    task.id,
                    agent_id,
                    ttl_sec=reserve_ttl_sec,
                    owned_paths=task.owned_paths,
                    exclusive_resources=task.exclusive_resources,
                    runtime=resolved_rt,
                )
            except LeaseConflictError:
                continue
        dispatched.append((task, agent_id, attempt))

    if not dispatched:
        return WaveRunResult(
            wave_task_ids=(),
            results=(),
            duration_sec=round(time.monotonic() - started, 4),
        )

    worker_count = min(len(dispatched), max_workers) if max_workers and max_workers > 0 else len(dispatched)
    results_by_id: dict[str, TaskRunResult] = {}

    def _exec_one(item: tuple[TaskSpec, str, int]) -> TaskRunResult:
        t_spec, a_id, att = item
        return run_task(
            t_spec,
            coordinator,
            root,
            runner_cmd=profile,
            board=board,
            runtime=resolved_rt,
            agent_id=a_id,
            attempt=att,
            max_attempts=int(max_attempts_lookup.get(t_spec.id, max_attempts)) if max_attempts_lookup else max_attempts,
            use_worktree=use_worktree,
            worktrees_dir=worktrees_dir,
            heartbeat_interval_sec=heartbeat_interval_sec,
            wip_checkpoint=wip_checkpoint,
            timeout_sec=timeout_sec,
            verify_fn=verify_fn,
            on_escalate=on_escalate,
            env=base_env,
            already_claimed=False,
            preserve_work_on_fail=preserve_work_on_fail,
            cleanup_worktree_on_fail=cleanup_worktree_on_fail,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {pool.submit(_exec_one, item): item[0].id for item in dispatched}
        for future in concurrent.futures.as_completed(future_map):
            tid = future_map[future]
            try:
                results_by_id[tid] = future.result()
            except Exception as exc:
                # Release the pre-reserved slot so the task is not stranded until TTL expiry.
                with contextlib.suppress(Exception):
                    agent_for_tid = next(a for (t, a, _) in dispatched if t.id == tid)
                    coordinator.release(tid, agent_for_tid, status=TaskStatus.FAILED, reason=str(exc))
                results_by_id[tid] = TaskRunResult(
                    task_id=tid,
                    agent_id=f"{resolved_rt}-{tid.lower()}",
                    status=TaskStatus.FAILED,
                    returncode=1,
                    error=f"Unhandled worker exception: {exc}",
                    error_sig="WORKER_EXCEPTION",
                )

    ordered_ids = tuple(item[0].id for item in dispatched)
    ordered_results = tuple(results_by_id[tid] for tid in ordered_ids)
    return WaveRunResult(
        wave_task_ids=ordered_ids,
        results=ordered_results,
        duration_sec=round(time.monotonic() - started, 4),
    )


__all__ = [
    "AutoHeartbeat",
    "DEFAULT_SPARSE_FILE_THRESHOLD",
    "DEFAULT_SPARSE_SIZE_MB_THRESHOLD",
    "DEFAULT_WORKTREES_DIR",
    "DEPS_SNAPSHOTS_DIRNAME",
    "DEP_SNAPSHOT_SPECS",
    "DepSnapshotInfo",
    "ENV_RUNNER_CMD",
    "ENV_RUNNER_PROFILE",
    "ENV_RUNTIME",
    "ExecResult",
    "LOCKFILE_OWNERSHIP_SENTINELS",
    "REPO_METRICS_FILENAME",
    "RUNTIME_ENV_DETECTORS",
    "RepoMetrics",
    "RunnerConfigError",
    "RunnerProfile",
    "SHARED_CACHE_ENV_VARS",
    "TaskConflict",
    "TaskRunResult",
    "VENV_OWNERSHIP_SENTINELS",
    "WORKTREE_MODES",
    "WaveRunResult",
    "WorktreeError",
    "WorktreeInfo",
    "assert_claim_conflict_free",
    "check_claim_conflicts",
    "cleanup_worktree",
    "clone_dep_dir",
    "committed_boundary_violations",
    "compute_lockfile_hash",
    "compute_sparse_cone_dirs",
    "create_dep_snapshot",
    "detect_runtime",
    "exec_with_heartbeat",
    "expand_runner_command",
    "expand_worktree_readonly",
    "gc_dep_snapshots",
    "git_available_with_head",
    "link_shared_node_modules",
    "measure_repo_metrics",
    "normalize_runtime",
    "provision_worktree",
    "render_dispatch_prompt",
    "render_session_brief",
    "resolve_runner_profile",
    "resources_overlap",
    "run_default_verify",
    "run_task",
    "run_wave",
    "select_conflict_free_wave",
    "shared_cache_env",
    "should_symlink_node_modules",
    "should_symlink_venv",
    "task_branch_name",
    "tasks_conflict",
]
