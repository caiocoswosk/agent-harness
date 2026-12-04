"""Live environment diagnostics for `agent-harness doctor`.

Validates runtime/model detection, storage profile & Git footprint (including
stealth leak detection), runtime hooks & adapter syntax, pre-commit hook &
governance config validity, worktrees & HMAC secret permissions, and optional
PR/CI CLI tools (`gh`, `glab`).

Strictly read-only (zero mutations on disk). Pure Python 3.10+ stdlib + Git only.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from typing import Any, Mapping

from .capability import (
    discover_transcript_path,
    introspect_transcript_model,
    parse_session_spec,
)
from .glob_match import normalize_pattern
from .security import parse_porcelain_z

try:
    from . import layout as _layout_mod
except ImportError:  # pragma: no cover - V2-01 may not be merged yet
    _layout_mod = None  # type: ignore[assignment]

VALID_STATUSES: tuple[str, ...] = ("ok", "warn", "fail")
STORAGE_PROFILES: tuple[str, ...] = (
    "in-repo-tracked",
    "in-repo-hidden",
    "in-repo-untracked",
    "external-docs",
    "external-home",
)
STEALTH_PROFILES: frozenset[str] = frozenset({"in-repo-untracked", "external-home"})
ENFORCEMENT_MODES: tuple[str, ...] = ("advisory", "scoped", "strict")

STATUS_MARKERS: Mapping[str, str] = {
    "ok": "✅",
    "warn": "⚠️",
    "fail": "❌",
}

_STEALTH_LEAK_PREFIXES: tuple[str, ...] = (".harness/", ".worktrees/", ".githooks/")
_STEALTH_LEAK_EXACT: frozenset[str] = frozenset({".harness", ".worktrees", ".githooks", "CLAUDE.local.md"})
_BLOCK_SCALAR_MARKERS: frozenset[str] = frozenset({">", ">-", ">+", "|", "|-", "|+"})


@dataclass(frozen=True)
class DoctorCheck:
    """Single diagnostic check result emitted by `run_doctor()`."""

    id: str
    category: str
    status: str
    message: str
    fix_command: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"Invalid DoctorCheck.status {self.status!r}; expected one of {VALID_STATUSES}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "status": self.status,
            "message": self.message,
            "fix_command": self.fix_command,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class DoctorReport:
    """Aggregated result of `run_doctor()`."""

    ok: bool
    checks: tuple[DoctorCheck, ...]
    summary: dict[str, int]
    repo_root: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": self.ok,
            "summary": dict(self.summary),
            "checks": [check.to_dict() for check in self.checks],
        }
        if self.repo_root:
            data["repo_root"] = self.repo_root
        return data


# ---------------------------------------------------------------------------
# Internal Git & Path Helpers
# ---------------------------------------------------------------------------


def _run_git(cwd: pathlib.Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-c", "core.quotePath=false", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _resolve_git_context(path: pathlib.Path) -> tuple[bool, pathlib.Path, pathlib.Path | None, pathlib.Path]:
    """Return `(is_git_repo, worktree_root, git_common_dir, canonical_repo_root)`."""
    resolved = path.resolve()
    res = _run_git(resolved, "rev-parse", "--is-inside-work-tree")
    if res is None or res.returncode != 0 or res.stdout.strip().lower() != "true":
        return False, resolved, None, resolved

    top_res = _run_git(resolved, "rev-parse", "--show-toplevel")
    worktree_root = (
        pathlib.Path(top_res.stdout.strip()).resolve()
        if top_res is not None and top_res.returncode == 0 and top_res.stdout.strip()
        else resolved
    )

    common_res = _run_git(worktree_root, "rev-parse", "--git-common-dir")
    common_dir: pathlib.Path | None = None
    canonical_root = worktree_root
    if common_res is not None and common_res.returncode == 0 and common_res.stdout.strip():
        raw_common = pathlib.Path(common_res.stdout.strip())
        if not raw_common.is_absolute():
            raw_common = worktree_root / raw_common
        common_dir = raw_common.resolve()
        if common_dir.name == ".git":
            canonical_root = common_dir.parent.resolve()

    return True, worktree_root, common_dir, canonical_root


def _resolve_home_dir(env: Mapping[str, str]) -> pathlib.Path:
    home_env = env.get("HOME")
    if home_env and home_env.strip():
        return pathlib.Path(home_env).expanduser().resolve()
    return pathlib.Path.home().resolve()


def _resolve_xdg_dirs(
    env: Mapping[str, str],
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
    home = _resolve_home_dir(env)
    if xdg_config_home is not None:
        cfg_dir = pathlib.Path(xdg_config_home).expanduser().resolve()
    elif env.get("XDG_CONFIG_HOME"):
        cfg_dir = pathlib.Path(env["XDG_CONFIG_HOME"]).expanduser().resolve()
    else:
        cfg_dir = home / ".config"

    if xdg_data_home is not None:
        data_dir = pathlib.Path(xdg_data_home).expanduser().resolve()
    elif env.get("XDG_DATA_HOME"):
        data_dir = pathlib.Path(env["XDG_DATA_HOME"]).expanduser().resolve()
    else:
        data_dir = home / ".local" / "share"

    return cfg_dir, data_dir


def _compute_remote_fingerprint(repo_root: pathlib.Path) -> str | None:
    res = _run_git(repo_root, "remote", "get-url", "origin")
    if res is not None and res.returncode == 0 and res.stdout.strip():
        normalized = res.stdout.strip().rstrip("/")
        if normalized.endswith(".git"):
            normalized = normalized[:-4]
        return hashlib.sha256(normalized.lower().encode("utf-8")).hexdigest()
    root_res = _run_git(repo_root, "rev-list", "--max-parents=0", "HEAD")
    if root_res is not None and root_res.returncode == 0 and root_res.stdout.strip():
        first_root = root_res.stdout.strip().splitlines()[0].strip()
        if first_root:
            return hashlib.sha256(first_root.encode("utf-8")).hexdigest()
    return None


def _resolve_path_maybe_relative(base: pathlib.Path, raw: Any, default: pathlib.Path) -> pathlib.Path:
    if isinstance(raw, str) and raw.strip():
        p = pathlib.Path(raw.strip()).expanduser()
        return p.resolve() if p.is_absolute() else (base / p).resolve()
    return default


def _try_resolve_via_layout_module(
    canonical_root: pathlib.Path,
    *,
    xdg_config_dir: pathlib.Path,
    xdg_data_dir: pathlib.Path,
    has_custom_xdg: bool = False,
) -> dict[str, Any] | None:
    """Use `agent_harness.core.layout.ProjectResolver` when V2-01 is available."""
    if _layout_mod is None or not hasattr(_layout_mod, "ProjectResolver"):
        return None
    resolver_cls = getattr(_layout_mod, "ProjectResolver")
    layout_obj = None
    try:
        try:
            resolver = resolver_cls(xdg_config_home=xdg_config_dir, xdg_data_home=xdg_data_dir)
            layout_obj = resolver.resolve(canonical_root)
        except TypeError:
            try:
                layout_obj = resolver_cls.resolve(
                    canonical_root,
                    xdg_config_home=xdg_config_dir,
                    xdg_data_home=xdg_data_dir,
                )
            except TypeError:
                if has_custom_xdg:
                    return None
                layout_obj = resolver_cls.resolve(canonical_root)
    except Exception:
        return None

    if layout_obj is None:
        return None

    profile = getattr(layout_obj, "profile", None)
    harness_home = pathlib.Path(getattr(layout_obj, "harness_home", canonical_root / ".harness"))
    config_path = pathlib.Path(getattr(layout_obj, "config_path", harness_home / "config.json"))
    docs_dir = pathlib.Path(getattr(layout_obj, "docs_dir", canonical_root / "docs"))
    tasks_dir = pathlib.Path(getattr(layout_obj, "tasks_dir", docs_dir / "tasks"))
    worktrees_dir = pathlib.Path(getattr(layout_obj, "worktrees_dir", canonical_root / ".worktrees"))
    governance_path = pathlib.Path(getattr(layout_obj, "governance_path", harness_home / "governance.json"))
    config_data = getattr(layout_obj, "config", None)
    return {
        "source": "layout_resolver",
        "profile": profile,
        "harness_home": harness_home,
        "config_path": config_path,
        "docs_dir": docs_dir,
        "tasks_dir": tasks_dir,
        "worktrees_dir": worktrees_dir,
        "governance_path": governance_path,
        "config": dict(config_data) if isinstance(config_data, Mapping) else {},
        "config_error": None,
    }


def _find_xdg_project_entry(
    canonical_root: pathlib.Path,
    xdg_config_dir: pathlib.Path,
) -> tuple[dict[str, Any] | None, str | None]:
    registry_path = xdg_config_dir / "agent-harness" / "projects.json"
    if not registry_path.is_file():
        return None, None
    try:
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Invalid XDG registry {registry_path}: {exc}"

    entries: list[Mapping[str, Any]] = []
    if isinstance(raw, Mapping):
        projects = raw.get("projects")
        if isinstance(projects, Mapping):
            for val in projects.values():
                if isinstance(val, Mapping):
                    entries.append(val)
        elif isinstance(projects, list):
            entries.extend(item for item in projects if isinstance(item, Mapping))
        else:
            for val in raw.values():
                if isinstance(val, Mapping):
                    entries.append(val)
    elif isinstance(raw, list):
        entries.extend(item for item in raw if isinstance(item, Mapping))

    canonical_str = str(canonical_root)
    for entry in entries:
        raw_root = entry.get("repo_root") or entry.get("root")
        if isinstance(raw_root, str) and raw_root.strip():
            if str(pathlib.Path(raw_root).expanduser().resolve()) == canonical_str:
                return dict(entry), None

    fingerprint = _compute_remote_fingerprint(canonical_root)
    if fingerprint:
        for entry in entries:
            fp = entry.get("remote_fingerprint") or entry.get("fingerprint")
            if isinstance(fp, str) and fp.strip().lower() == fingerprint.lower():
                return dict(entry), None

    return None, None


def _resolve_storage_context(
    canonical_root: pathlib.Path,
    *,
    is_git_repo: bool,
    xdg_config_dir: pathlib.Path,
    xdg_data_dir: pathlib.Path,
    has_custom_xdg: bool = False,
) -> dict[str, Any]:
    """Resolve active storage profile and paths via `core.layout` or direct JSON fallback."""
    # Check for malformed local config.json upfront so broken configs always fail explicitly.
    local_config_path = canonical_root / ".harness" / "config.json"
    if local_config_path.is_file():
        try:
            raw_local = json.loads(local_config_path.read_text(encoding="utf-8"))
            if not isinstance(raw_local, Mapping):
                return {
                    "source": "local_config",
                    "profile": None,
                    "harness_home": canonical_root / ".harness",
                    "config_path": local_config_path,
                    "docs_dir": canonical_root / "docs",
                    "tasks_dir": canonical_root / "docs" / "tasks",
                    "worktrees_dir": canonical_root / ".worktrees",
                    "governance_path": canonical_root / ".harness" / "governance.json",
                    "config": {},
                    "config_error": f"{local_config_path} must contain a JSON object",
                }
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "source": "local_config",
                "profile": None,
                "harness_home": canonical_root / ".harness",
                "config_path": local_config_path,
                "docs_dir": canonical_root / "docs",
                "tasks_dir": canonical_root / "docs" / "tasks",
                "worktrees_dir": canonical_root / ".worktrees",
                "governance_path": canonical_root / ".harness" / "governance.json",
                "config": {},
                "config_error": f"Invalid JSON in {local_config_path}: {exc}",
            }

    if is_git_repo:
        via_layout = _try_resolve_via_layout_module(
            canonical_root,
            xdg_config_dir=xdg_config_dir,
            xdg_data_dir=xdg_data_dir,
            has_custom_xdg=has_custom_xdg,
        )
        if via_layout is not None:
            return via_layout

    # Direct fallback 1: <repo_root>/.harness/config.json
    if local_config_path.is_file():
        cfg = json.loads(local_config_path.read_text(encoding="utf-8"))
        storage = cfg.get("storage") if isinstance(cfg.get("storage"), Mapping) else {}
        profile = storage.get("profile") or cfg.get("profile") or "in-repo-tracked"
        harness_home = _resolve_path_maybe_relative(
            canonical_root, storage.get("harness_home"), canonical_root / ".harness"
        )
        docs_dir = _resolve_path_maybe_relative(
            canonical_root, storage.get("docs_dir"), canonical_root / "docs"
        )
        tasks_dir = _resolve_path_maybe_relative(
            canonical_root, storage.get("tasks_dir"), docs_dir / "tasks"
        )
        worktrees_dir = _resolve_path_maybe_relative(
            canonical_root, storage.get("worktrees_dir"), canonical_root / ".worktrees"
        )
        return {
            "source": "local_config",
            "profile": profile,
            "harness_home": harness_home,
            "config_path": local_config_path,
            "docs_dir": docs_dir,
            "tasks_dir": tasks_dir,
            "worktrees_dir": worktrees_dir,
            "governance_path": harness_home / "governance.json",
            "config": dict(cfg),
            "config_error": None,
        }

    # Direct fallback 2: XDG projects.json
    xdg_entry, xdg_err = _find_xdg_project_entry(canonical_root, xdg_config_dir)
    if xdg_err is not None:
        return {
            "source": "xdg_registry",
            "profile": None,
            "harness_home": canonical_root / ".harness",
            "config_path": xdg_config_dir / "agent-harness" / "projects.json",
            "docs_dir": canonical_root / "docs",
            "tasks_dir": canonical_root / "docs" / "tasks",
            "worktrees_dir": canonical_root / ".worktrees",
            "governance_path": canonical_root / ".harness" / "governance.json",
            "config": {},
            "config_error": xdg_err,
        }
    if xdg_entry is not None:
        default_home = xdg_data_dir / "agent-harness" / "projects" / canonical_root.name
        harness_home = _resolve_path_maybe_relative(
            canonical_root, xdg_entry.get("harness_home"), default_home
        )
        ext_config_path = _resolve_path_maybe_relative(
            harness_home, xdg_entry.get("config_path"), harness_home / "config.json"
        )
        cfg: dict[str, Any] = {}
        config_error: str | None = None
        if ext_config_path.is_file():
            try:
                loaded = json.loads(ext_config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    cfg = dict(loaded)
                else:
                    config_error = f"{ext_config_path} must contain a JSON object"
            except (OSError, json.JSONDecodeError) as exc:
                config_error = f"Invalid JSON in {ext_config_path}: {exc}"
        storage = cfg.get("storage") if isinstance(cfg.get("storage"), Mapping) else {}
        profile = storage.get("profile") or xdg_entry.get("profile") or "external-home"
        docs_dir = _resolve_path_maybe_relative(
            harness_home, storage.get("docs_dir"), harness_home / "docs"
        )
        tasks_dir = _resolve_path_maybe_relative(
            harness_home, storage.get("tasks_dir"), harness_home / "tasks"
        )
        worktrees_dir = _resolve_path_maybe_relative(
            harness_home, storage.get("worktrees_dir"), harness_home / "worktrees"
        )
        return {
            "source": "xdg_registry",
            "profile": profile,
            "harness_home": harness_home,
            "config_path": ext_config_path,
            "docs_dir": docs_dir,
            "tasks_dir": tasks_dir,
            "worktrees_dir": worktrees_dir,
            "governance_path": harness_home / "governance.json",
            "config": cfg,
            "config_error": config_error,
        }

    # Direct fallback 3: Legacy v1 in-repo markers
    if (
        (canonical_root / ".harness" / "governance.json").is_file()
        or (canonical_root / ".harness" / "tasks.json").is_file()
        or (canonical_root / "docs" / "tasks").is_dir()
    ):
        harness_home = canonical_root / ".harness"
        return {
            "source": "legacy_v1",
            "profile": "in-repo-tracked",
            "harness_home": harness_home,
            "config_path": harness_home / "config.json",
            "docs_dir": canonical_root / "docs",
            "tasks_dir": canonical_root / "docs" / "tasks",
            "worktrees_dir": canonical_root / ".worktrees",
            "governance_path": harness_home / "governance.json",
            "config": {},
            "config_error": None,
        }

    return {
        "source": "none",
        "profile": None,
        "harness_home": canonical_root / ".harness",
        "config_path": canonical_root / ".harness" / "config.json",
        "docs_dir": canonical_root / "docs",
        "tasks_dir": canonical_root / "docs" / "tasks",
        "worktrees_dir": canonical_root / ".worktrees",
        "governance_path": canonical_root / ".harness" / "governance.json",
        "config": {},
        "config_error": None,
    }


# ---------------------------------------------------------------------------
# Individual Diagnostic Checks
# ---------------------------------------------------------------------------


def _detect_runtime_name(env: Mapping[str, str]) -> str | None:
    explicit = env.get("HARNESS_RUNTIME", "").strip().lower()
    if explicit:
        return explicit
    if any(
        env.get(k)
        for k in (
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_BRAIN_DIR",
            "ANTIGRAVITY_ARTIFACT_DIR",
            "ANTIGRAVITY_APP_DATA_DIR",
            "ANTIGRAVITY_DATA_DIR",
            "AGY_SESSION",
        )
    ):
        return "antigravity"
    if any(
        env.get(k)
        for k in ("CLAUDE_CODE", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_CLAUDE_CODE")
    ):
        return "claude_code"
    if any(env.get(k) for k in ("CODEX_CLI", "OPENAI_CODEX")):
        return "codex"
    if env.get("OPENCODE"):
        return "opencode"
    return None


def _check_runtime_detection(env: Mapping[str, str]) -> DoctorCheck:
    runtime = _detect_runtime_name(env)
    session_raw = env.get("HARNESS_SESSION")
    effort_raw = env.get("HARNESS_SESSION_EFFORT")
    try:
        spec_model, spec_effort = parse_session_spec(session_raw, default_effort=effort_raw)
    except ValueError as exc:
        return DoctorCheck(
            id="runtime_detection",
            category="runtime",
            status="fail",
            message=f"Invalid HARNESS_SESSION / HARNESS_SESSION_EFFORT value: {exc}",
            fix_command="export HARNESS_SESSION=<model>:<low|medium|high>",
            details={"runtime": runtime, "HARNESS_SESSION": session_raw, "HARNESS_SESSION_EFFORT": effort_raw},
        )

    model = spec_model or (env.get("HARNESS_SESSION_MODEL") or "").strip() or None
    effort = spec_effort
    source = "env" if (model or effort) else "none"

    explicit_transcript = (env.get("HARNESS_TRANSCRIPT_PATH") or "").strip()
    transcript_path: pathlib.Path | None = None
    if explicit_transcript:
        candidate = pathlib.Path(explicit_transcript).expanduser()
        if candidate.is_dir():
            resolved = discover_transcript_path(candidate, runtime=runtime, env=env)
        else:
            resolved = candidate if candidate.is_file() else None
        if resolved is None or not os.access(resolved, os.R_OK):
            return DoctorCheck(
                id="runtime_detection",
                category="runtime",
                status="fail",
                message=f"Configured HARNESS_TRANSCRIPT_PATH is missing or unreadable: {explicit_transcript}",
                fix_command="unset HARNESS_TRANSCRIPT_PATH",
                details={"runtime": runtime, "transcript_path": explicit_transcript},
            )
        transcript_path = resolved
    else:
        transcript_path = discover_transcript_path(runtime=runtime, env=env)

    transcript_model: str | None = None
    transcript_effort: str | None = None
    if transcript_path is not None:
        if not os.access(transcript_path, os.R_OK):
            return DoctorCheck(
                id="runtime_detection",
                category="runtime",
                status="fail",
                message=f"Discovered transcript file is not readable: {transcript_path}",
                fix_command=f"chmod u+r {transcript_path}",
                details={"runtime": runtime, "transcript_path": str(transcript_path)},
            )
        transcript_model, transcript_effort = introspect_transcript_model(transcript_path)
        if transcript_model is not None:
            model = transcript_model
            source = "transcript"
        if transcript_effort is not None:
            effort = transcript_effort

    details: dict[str, Any] = {
        "runtime": runtime,
        "model": model,
        "effort": effort,
        "source": source,
        "transcript_path": str(transcript_path) if transcript_path is not None else None,
    }

    if model is not None or runtime is not None:
        if transcript_path is not None and transcript_model is None and model is None:
            return DoctorCheck(
                id="runtime_detection",
                category="runtime",
                status="warn",
                message=(
                    f"Runtime '{runtime or 'unknown'}' detected and transcript is readable "
                    f"({transcript_path}), but no model metadata was found yet."
                ),
                fix_command="export HARNESS_SESSION=<model>:<effort>",
                details=details,
            )
        parts = [f"runtime={runtime or 'generic'}"]
        if model:
            parts.append(f"model={model}")
        if effort:
            parts.append(f"effort={effort}")
        if source != "none":
            parts.append(f"source={source}")
        return DoctorCheck(
            id="runtime_detection",
            category="runtime",
            status="ok",
            message=f"Active session detected ({', '.join(parts)}).",
            details=details,
        )

    return DoctorCheck(
        id="runtime_detection",
        category="runtime",
        status="warn",
        message="No active agent runtime or session model environment variables detected.",
        fix_command="export HARNESS_SESSION=<model>:<effort>",
        details=details,
    )


def _is_stealth_leak_path(norm_path: str) -> bool:
    if norm_path in _STEALTH_LEAK_EXACT:
        return True
    return any(norm_path.startswith(prefix) for prefix in _STEALTH_LEAK_PREFIXES)


def _parse_porcelain_status_entries(stdout: str) -> list[tuple[str, str]]:
    """Return `[(status_xy, normalized_path), ...]` from `git status --porcelain -z -uall`."""
    entries: list[tuple[str, str]] = []
    parts = stdout.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        status_xy = entry[:2]
        path = normalize_pattern(entry[3:])
        if path:
            entries.append((status_xy, path))
        if "R" in status_xy or "C" in status_xy:
            if i < len(parts) and parts[i]:
                entries.append((status_xy, normalize_pattern(parts[i])))
            i += 1
    return entries


def _read_exclude_entries(exclude_path: pathlib.Path) -> set[str]:
    if not exclude_path.is_file():
        return set()
    try:
        lines = exclude_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return set()
    entries: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries.add(line.rstrip("/"))
    return entries


def _check_storage_and_footprint(
    *,
    is_git_repo: bool,
    worktree_root: pathlib.Path,
    git_common_dir: pathlib.Path | None,
    storage_ctx: Mapping[str, Any],
) -> DoctorCheck:
    if not is_git_repo:
        return DoctorCheck(
            id="storage_and_footprint",
            category="storage",
            status="fail",
            message=f"{worktree_root} is not inside a Git repository.",
            fix_command="git init",
            details={"is_git_repo": False},
        )

    if storage_ctx.get("config_error"):
        return DoctorCheck(
            id="storage_and_footprint",
            category="storage",
            status="fail",
            message=str(storage_ctx["config_error"]),
            fix_command=f"Validate and fix JSON syntax in {storage_ctx['config_path']}",
            details={"config_path": str(storage_ctx["config_path"])},
        )

    profile = storage_ctx.get("profile")
    if not profile:
        return DoctorCheck(
            id="storage_and_footprint",
            category="storage",
            status="warn",
            message="No agent-harness configuration found in repository or XDG registry.",
            fix_command="agent-harness bootstrap",
            details={"profile": None, "source": storage_ctx.get("source")},
        )

    if profile not in STORAGE_PROFILES:
        return DoctorCheck(
            id="storage_and_footprint",
            category="storage",
            status="fail",
            message=f"Unsupported storage profile '{profile}' (expected one of {', '.join(STORAGE_PROFILES)}).",
            fix_command=f"Update storage.profile in {storage_ctx['config_path']} to a valid profile",
            details={"profile": profile, "config_path": str(storage_ctx["config_path"])},
        )

    harness_home = pathlib.Path(storage_ctx["harness_home"])
    docs_dir = pathlib.Path(storage_ctx["docs_dir"])
    exclude_path = (git_common_dir / "info" / "exclude") if git_common_dir is not None else None
    details: dict[str, Any] = {
        "profile": profile,
        "source": storage_ctx.get("source"),
        "harness_home": str(harness_home),
        "docs_dir": str(docs_dir),
        "is_stealth": profile in STEALTH_PROFILES,
    }

    if profile in STEALTH_PROFILES:
        status_res = _run_git(worktree_root, "status", "--porcelain", "-z", "-uall")
        leaked_untracked: list[str] = []
        leaked_tracked: list[str] = []
        if status_res is not None and status_res.returncode == 0:
            for status_xy, rel in _parse_porcelain_status_entries(status_res.stdout):
                if _is_stealth_leak_path(rel):
                    if status_xy == "??":
                        leaked_untracked.append(rel)
                    else:
                        leaked_tracked.append(rel)
            # Also confirm consistency with parse_porcelain_z for any edge cases
            all_changed = parse_porcelain_z(status_res.stdout)
            for rel in all_changed:
                if _is_stealth_leak_path(rel) and rel not in leaked_untracked and rel not in leaked_tracked:
                    leaked_untracked.append(rel)

        leaked_all = sorted(set(leaked_untracked) | set(leaked_tracked))
        details["leaked_paths"] = leaked_all
        details["exclude_path"] = str(exclude_path) if exclude_path is not None else None

        if leaked_all:
            if leaked_tracked:
                unique_roots = sorted({p.split("/", 1)[0] for p in leaked_tracked})
                rm_targets = " ".join(unique_roots)
                if profile == "in-repo-untracked" and exclude_path is not None:
                    fix_cmd = (
                        f"git rm --cached -r --ignore-unmatch {rm_targets} && "
                        f"printf '\\n.harness/\\n.worktrees/\\nCLAUDE.local.md\\n' >> {exclude_path}"
                    )
                else:
                    fix_cmd = (
                        f"git rm --cached -r --ignore-unmatch {rm_targets} && "
                        f"agent-harness storage migrate --to {profile}"
                    )
            elif profile == "in-repo-untracked" and exclude_path is not None:
                fix_cmd = f"printf '\\n.harness/\\n.worktrees/\\nCLAUDE.local.md\\n' >> {exclude_path}"
            else:
                unique_roots = sorted({p.split("/", 1)[0] for p in leaked_all})
                fix_cmd = (
                    f"rm -rf {' '.join(unique_roots)} && "
                    f"agent-harness storage migrate --to {profile}"
                )
            return DoctorCheck(
                id="storage_and_footprint",
                category="storage",
                status="fail",
                message=(
                    f"Stealth footprint leak in '{profile}' mode: {len(leaked_all)} harness path(s) "
                    f"visible in git status ({', '.join(leaked_all[:5])}"
                    f"{'...' if len(leaked_all) > 5 else ''})."
                ),
                fix_command=fix_cmd,
                details=details,
            )

        if profile == "in-repo-untracked" and exclude_path is not None:
            exclude_entries = _read_exclude_entries(exclude_path)
            missing_exclude = [item for item in (".harness", ".worktrees") if item not in exclude_entries]
            details["missing_exclude_entries"] = missing_exclude
            if missing_exclude:
                return DoctorCheck(
                    id="storage_and_footprint",
                    category="storage",
                    status="warn",
                    message=(
                        f"Profile 'in-repo-untracked' is missing .git/info/exclude entries: "
                        f"{', '.join(m + '/' for m in missing_exclude)}."
                    ),
                    fix_command=f"printf '\\n.harness/\\n.worktrees/\\nCLAUDE.local.md\\n' >> {exclude_path}",
                    details=details,
                )

        if profile == "external-home" and not harness_home.is_dir():
            return DoctorCheck(
                id="storage_and_footprint",
                category="storage",
                status="warn",
                message=f"External harness_home directory does not exist: {harness_home}",
                fix_command="agent-harness bootstrap --profile external-home",
                details=details,
            )

        return DoctorCheck(
            id="storage_and_footprint",
            category="storage",
            status="ok",
            message=f"Storage profile '{profile}' is coherent with zero Git status leaks.",
            details=details,
        )

    # Non-stealth profiles
    if profile == "external-docs" and not docs_dir.is_dir():
        return DoctorCheck(
            id="storage_and_footprint",
            category="storage",
            status="warn",
            message=f"Configured external docs_dir does not exist: {docs_dir}",
            fix_command=f"mkdir -p {docs_dir}",
            details=details,
        )

    status_res = _run_git(worktree_root, "status", "--porcelain", "-z", "-uall")
    if status_res is not None and status_res.returncode == 0:
        untracked_worktrees = [
            p for p in parse_porcelain_z(status_res.stdout) if p == ".worktrees" or p.startswith(".worktrees/")
        ]
        if untracked_worktrees:
            details["untracked_worktrees"] = untracked_worktrees
            return DoctorCheck(
                id="storage_and_footprint",
                category="storage",
                status="warn",
                message="Untracked '.worktrees/' files appear in git status; add '.worktrees/' to .gitignore.",
                fix_command="printf '\\n.worktrees/\\n' >> .gitignore",
                details=details,
            )

    return DoctorCheck(
        id="storage_and_footprint",
        category="storage",
        status="ok",
        message=f"Storage profile '{profile}' is configured cleanly (harness_home={harness_home}).",
        details=details,
    )


def _validate_markdown_frontmatter(path: pathlib.Path) -> str | None:
    """Return an error message if a SKILL.md / agent markdown frontmatter is invalid, else None."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return f"Cannot read {path}: {exc}"

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return f"{path}: missing opening '---' YAML frontmatter delimiter"

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break
    if closing_idx is None:
        return f"{path}: missing closing '---' YAML frontmatter delimiter"

    fm_lines = lines[1:closing_idx]
    fields: dict[str, str] = {}
    current_key: str | None = None
    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw_line[0].isspace() and ":" in raw_line:
            key, val = raw_line.split(":", 1)
            key_clean = key.strip()
            val_clean = val.strip()
            if not key_clean:
                return f"{path}: malformed frontmatter key line {raw_line!r}"
            current_key = key_clean
            if val_clean in _BLOCK_SCALAR_MARKERS:
                fields[current_key] = ""
            else:
                fields[current_key] = val_clean.strip("'\"")
        elif raw_line[0].isspace() and current_key is not None:
            existing = fields.get(current_key, "")
            fields[current_key] = f"{existing} {stripped}".strip()
        else:
            return f"{path}: malformed frontmatter line {raw_line!r}"

    missing_keys = [k for k in ("name", "description") if not fields.get(k, "").strip()]
    if missing_keys:
        return f"{path}: frontmatter missing required field(s): {', '.join(missing_keys)}"
    return None


def _check_hooks_and_adapters(
    *,
    worktree_root: pathlib.Path,
    storage_ctx: Mapping[str, Any],
    env: Mapping[str, str],
) -> DoctorCheck:
    errors: list[str] = []
    validated_files: list[str] = []
    json_targets: list[pathlib.Path] = [
        worktree_root / ".agents" / "hooks.json",
        worktree_root / ".claude" / "settings.json",
    ]

    is_stealth = storage_ctx.get("profile") in STEALTH_PROFILES
    home_dir = _resolve_home_dir(env)
    global_hook_candidates: list[pathlib.Path] = [
        home_dir / ".claude" / "settings.json",
        home_dir / ".gemini" / "antigravity" / "hooks.json",
        home_dir / ".gemini" / "antigravity-cli" / "hooks.json",
    ]
    custom_app_data = env.get("HARNESS_APP_DATA_DIR") or env.get("ANTIGRAVITY_APP_DATA_DIR")
    if custom_app_data and custom_app_data.strip():
        global_hook_candidates.append(pathlib.Path(custom_app_data).expanduser().resolve() / "hooks.json")

    def _validate_json_file(path: pathlib.Path) -> dict[str, Any] | None:
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{path}: invalid JSON ({exc})")
            return None
        if not isinstance(parsed, Mapping):
            errors.append(f"{path}: root JSON value must be an object")
            return None
        validated_files.append(str(path))
        return dict(parsed)

    local_has_harness_hook = False
    for target in json_targets:
        if target.is_file():
            parsed = _validate_json_file(target)
            if parsed is not None and "agent-harness" in json.dumps(parsed):
                local_has_harness_hook = True

    skill_files = sorted((worktree_root / ".agents" / "skills").glob("*/SKILL.md")) if (
        worktree_root / ".agents" / "skills"
    ).is_dir() else []
    claude_agent_files = sorted((worktree_root / ".claude" / "agents").glob("*.md")) if (
        worktree_root / ".claude" / "agents"
    ).is_dir() else []

    for md_file in [*skill_files, *claude_agent_files]:
        fm_err = _validate_markdown_frontmatter(md_file)
        if fm_err is not None:
            errors.append(fm_err)
        else:
            validated_files.append(str(md_file))

    global_has_harness_hook = False
    seen_globals: set[pathlib.Path] = set()
    if is_stealth:
        for gpath in global_hook_candidates:
            resolved_g = gpath.resolve()
            if resolved_g in seen_globals:
                continue
            seen_globals.add(resolved_g)
            if resolved_g.is_file():
                parsed = _validate_json_file(resolved_g)
                if parsed is not None and "agent-harness" in json.dumps(parsed):
                    global_has_harness_hook = True

    details: dict[str, Any] = {
        "validated_files": validated_files,
        "errors": errors,
        "is_stealth": is_stealth,
        "global_hooks_configured": global_has_harness_hook,
    }

    if errors:
        fix_cmd = "agent-harness bootstrap --force" if not is_stealth else "agent-harness install-runtime-hooks --global"
        return DoctorCheck(
            id="hooks_and_adapters",
            category="adapters",
            status="fail",
            message=f"Adapter/hook validation failed ({len(errors)} issue(s)): {errors[0]}",
            fix_command=fix_cmd,
            details=details,
        )

    if is_stealth and not (global_has_harness_hook or local_has_harness_hook):
        return DoctorCheck(
            id="hooks_and_adapters",
            category="adapters",
            status="warn",
            message="Stealth storage profile is active, but no global runtime hooks for agent-harness were detected.",
            fix_command="agent-harness install-runtime-hooks --global",
            details=details,
        )

    if not validated_files:
        return DoctorCheck(
            id="hooks_and_adapters",
            category="adapters",
            status="warn",
            message="No runtime hooks or adapter files (.agents/hooks.json, .claude/settings.json, SKILL.md) found.",
            fix_command="agent-harness bootstrap",
            details=details,
        )

    return DoctorCheck(
        id="hooks_and_adapters",
        category="adapters",
        status="ok",
        message=f"Validated {len(validated_files)} runtime hook/adapter file(s) with zero errors.",
        details=details,
    )


def _check_shell_syntax(script_path: pathlib.Path) -> str | None:
    try:
        res = subprocess.run(
            ["sh", "-n", str(script_path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "shell syntax error").strip()
            return err
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Unable to run 'sh -n': {exc}"


def _check_pre_commit_and_governance(
    *,
    is_git_repo: bool,
    worktree_root: pathlib.Path,
    git_common_dir: pathlib.Path | None,
    storage_ctx: Mapping[str, Any],
) -> DoctorCheck:
    errors: list[str] = []
    warnings: list[str] = []
    fix_commands: list[str] = []

    # 1. Governance config validation
    gov_path = pathlib.Path(storage_ctx["governance_path"])
    if not gov_path.is_file() and (worktree_root / ".harness" / "governance.json").is_file():
        gov_path = worktree_root / ".harness" / "governance.json"

    gov_valid = False
    enforcement_mode: str | None = None
    if gov_path.is_file():
        try:
            gov_data = json.loads(gov_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Invalid JSON in {gov_path}: {exc}")
            fix_commands.append(f"Fix JSON syntax in {gov_path}")
            gov_data = None
        if gov_data is not None:
            if not isinstance(gov_data, Mapping):
                errors.append(f"{gov_path} must contain a JSON object")
                fix_commands.append(f"Fix structure of {gov_path}")
            else:
                gov_valid = True
                if "enforcement" in gov_data and gov_data["enforcement"] is not None:
                    enf = str(gov_data["enforcement"]).strip().lower()
                    enforcement_mode = enf
                    if enf not in ENFORCEMENT_MODES:
                        errors.append(
                            f"{gov_path}: invalid governance.enforcement '{enf}' "
                            f"(expected one of {', '.join(ENFORCEMENT_MODES)})"
                        )
                        fix_commands.append(f"Set enforcement in {gov_path} to advisory, scoped, or strict")
                if "protected_branch" in gov_data and not (
                    isinstance(gov_data["protected_branch"], str) and gov_data["protected_branch"].strip()
                ):
                    errors.append(f"{gov_path}: protected_branch must be a non-empty string")
                    fix_commands.append(f"Set protected_branch in {gov_path}")
                if "guarded_paths" in gov_data and not (
                    isinstance(gov_data["guarded_paths"], list)
                    and all(isinstance(p, str) for p in gov_data["guarded_paths"])
                ):
                    errors.append(f"{gov_path}: guarded_paths must be a list of strings")
                    fix_commands.append(f"Fix guarded_paths in {gov_path}")

    # Also validate governance section in config.json if present
    cfg_data = storage_ctx.get("config")
    if isinstance(cfg_data, Mapping) and isinstance(cfg_data.get("governance"), Mapping):
        cfg_gov = cfg_data["governance"]
        if "enforcement" in cfg_gov and cfg_gov["enforcement"] is not None:
            enf = str(cfg_gov["enforcement"]).strip().lower()
            enforcement_mode = enf
            if enf not in ENFORCEMENT_MODES:
                errors.append(
                    f"{storage_ctx['config_path']}: invalid governance.enforcement '{enf}' "
                    f"(expected one of {', '.join(ENFORCEMENT_MODES)})"
                )
                fix_commands.append(f"Set governance.enforcement in {storage_ctx['config_path']} to advisory, scoped, or strict")

    # 2. Pre-commit hook checks
    core_hooks_path: str | None = None
    if is_git_repo:
        res_hp = _run_git(worktree_root, "config", "--get", "core.hooksPath")
        if res_hp is not None and res_hp.returncode == 0 and res_hp.stdout.strip():
            core_hooks_path = res_hp.stdout.strip()

    checked_hooks: list[str] = []
    hook_candidates: list[pathlib.Path] = []
    if core_hooks_path:
        hp = pathlib.Path(core_hooks_path)
        resolved_hp = hp.resolve() if hp.is_absolute() else (worktree_root / hp).resolve()
        hook_candidates.append(resolved_hp / "pre-commit")
    elif git_common_dir is not None:
        hook_candidates.append(git_common_dir / "hooks" / "pre-commit")

    # Also check .githooks/pre-commit if present even when core.hooksPath is unset
    if (worktree_root / ".githooks" / "pre-commit").is_file():
        gh_hook = (worktree_root / ".githooks" / "pre-commit").resolve()
        if gh_hook not in [c.resolve() for c in hook_candidates]:
            hook_candidates.append(gh_hook)

    active_hook_found = False
    for hook_path in hook_candidates:
        if not hook_path.is_file():
            continue
        active_hook_found = True
        checked_hooks.append(str(hook_path))
        st_mode = stat.S_IMODE(hook_path.stat().st_mode)
        if not (st_mode & 0o111):
            errors.append(f"Pre-commit hook is not executable: {hook_path}")
            fix_commands.append(f"chmod +x {hook_path}")
        syntax_err = _check_shell_syntax(hook_path)
        if syntax_err is not None:
            errors.append(f"Pre-commit hook failed 'sh -n' syntax check ({hook_path}): {syntax_err}")
            fix_commands.append(f"Fix shell syntax in {hook_path} or run 'agent-harness install-hooks'")

    # 3. Third-party hook manager coexistence checks
    hook_managers: list[str] = []
    if (worktree_root / ".husky").is_dir():
        hook_managers.append("Husky (.husky/)")
    if (worktree_root / ".pre-commit-config.yaml").is_file() or (worktree_root / ".pre-commit-config.yml").is_file():
        hook_managers.append("pre-commit (.pre-commit-config.yaml)")
    if any(
        (worktree_root / name).is_file()
        for name in ("lefthook.yml", ".lefthook.yml", "lefthook.yaml", ".lefthook.yaml")
    ):
        hook_managers.append("Lefthook")
    if (worktree_root / ".overcommit.yml").is_file():
        hook_managers.append("Overcommit")

    if hook_managers and core_hooks_path == ".githooks":
        warnings.append(
            f"core.hooksPath='.githooks' may override existing hook manager(s): {', '.join(hook_managers)}."
        )
        fix_commands.append(
            "git config --unset core.hooksPath  # then chain 'agent-harness guard-commit' from your existing hook manager"
        )

    details: dict[str, Any] = {
        "governance_path": str(gov_path) if gov_path.is_file() else None,
        "governance_valid": gov_valid,
        "enforcement": enforcement_mode or "strict",
        "core_hooks_path": core_hooks_path,
        "checked_hooks": checked_hooks,
        "detected_hook_managers": hook_managers,
        "errors": errors,
        "warnings": warnings,
    }

    if errors:
        return DoctorCheck(
            id="pre_commit_and_governance",
            category="governance",
            status="fail",
            message=f"Pre-commit / governance check failed: {errors[0]}",
            fix_command=fix_commands[0] if fix_commands else "agent-harness install-hooks",
            details=details,
        )

    if warnings:
        return DoctorCheck(
            id="pre_commit_and_governance",
            category="governance",
            status="warn",
            message=warnings[0],
            fix_command=fix_commands[0] if fix_commands else None,
            details=details,
        )

    if not active_hook_found:
        return DoctorCheck(
            id="pre_commit_and_governance",
            category="governance",
            status="warn",
            message="No pre-commit guard hook is installed.",
            fix_command="agent-harness install-hooks",
            details=details,
        )

    return DoctorCheck(
        id="pre_commit_and_governance",
        category="governance",
        status="ok",
        message=(
            f"Governance config and {len(checked_hooks)} pre-commit hook(s) passed "
            f"executable + 'sh -n' syntax checks (enforcement={enforcement_mode or 'strict'})."
        ),
        details=details,
    )


def _check_worktrees_and_state(
    *,
    is_git_repo: bool,
    worktree_root: pathlib.Path,
    git_common_dir: pathlib.Path | None,
) -> DoctorCheck:
    if not is_git_repo or git_common_dir is None:
        return DoctorCheck(
            id="worktrees_and_state",
            category="state",
            status="warn",
            message="Skipped worktree and HMAC secret checks (not a Git repository).",
            details={"is_git_repo": False},
        )

    prunable: list[str] = []
    worktree_count = 0
    wt_res = _run_git(worktree_root, "worktree", "list", "--porcelain")
    if wt_res is not None and wt_res.returncode == 0:
        current_wt: str | None = None
        current_prunable = False
        for raw_line in [*wt_res.stdout.splitlines(), ""]:
            line = raw_line.strip()
            if not line:
                if current_wt is not None:
                    worktree_count += 1
                    if current_prunable or not pathlib.Path(current_wt).exists():
                        prunable.append(current_wt)
                current_wt = None
                current_prunable = False
            elif line.startswith("worktree "):
                current_wt = line[len("worktree ") :].strip()
            elif line.startswith("prunable"):
                current_prunable = True

    secret_file = git_common_dir / "harness" / "secret"
    secret_exists = secret_file.is_file()
    secret_mode: str | None = None
    details: dict[str, Any] = {
        "worktree_count": worktree_count,
        "prunable_worktrees": prunable,
        "secret_path": str(secret_file),
        "secret_exists": secret_exists,
        "secret_mode": secret_mode,
    }

    if secret_exists:
        st_mode = stat.S_IMODE(secret_file.stat().st_mode)
        secret_mode = oct(st_mode)
        details["secret_mode"] = secret_mode
        if st_mode & 0o077:
            return DoctorCheck(
                id="worktrees_and_state",
                category="state",
                status="fail",
                message=(
                    f"HMAC secret {secret_file} has insecure permissions {secret_mode} "
                    "(must be 0o600 with no group/other access)."
                ),
                fix_command=f"chmod 600 {secret_file}",
                details=details,
            )
        try:
            key_bytes = secret_file.read_bytes().strip()
        except OSError as exc:
            return DoctorCheck(
                id="worktrees_and_state",
                category="state",
                status="fail",
                message=f"HMAC secret {secret_file} is unreadable: {exc}",
                fix_command=f"chmod 600 {secret_file}",
                details=details,
            )
        if len(key_bytes) < 32:
            return DoctorCheck(
                id="worktrees_and_state",
                category="state",
                status="fail",
                message=f"HMAC secret {secret_file} is too short ({len(key_bytes)} bytes; expected >= 32).",
                fix_command=f"rm {secret_file}",
                details=details,
            )

    if prunable:
        return DoctorCheck(
            id="worktrees_and_state",
            category="state",
            status="warn",
            message=f"Found {len(prunable)} stale/prunable Git worktree(s): {', '.join(prunable)}",
            fix_command="git worktree prune",
            details=details,
        )

    secret_summary = f"secret mode {secret_mode}" if secret_exists else "secret not yet generated"
    return DoctorCheck(
        id="worktrees_and_state",
        category="state",
        status="ok",
        message=f"Worktrees ({worktree_count}) and state healthy ({secret_summary}).",
        details=details,
    )


def _check_optional_integrations(
    *,
    env: Mapping[str, str],
    check_cli_tools: bool,
) -> DoctorCheck:
    if not check_cli_tools:
        return DoctorCheck(
            id="optional_integrations",
            category="integrations",
            status="ok",
            message="Skipped optional PR/CI CLI tool checks.",
            details={"skipped": True},
        )

    path_env = env.get("PATH")
    gh_path = shutil.which("gh", path=path_env)
    glab_path = shutil.which("glab", path=path_env)
    details = {"gh": gh_path, "glab": glab_path}

    available = [name for name, resolved in (("gh", gh_path), ("glab", glab_path)) if resolved]
    if available:
        return DoctorCheck(
            id="optional_integrations",
            category="integrations",
            status="ok",
            message=f"Optional PR/CI CLI tool(s) available: {', '.join(available)}.",
            details=details,
        )

    return DoctorCheck(
        id="optional_integrations",
        category="integrations",
        status="warn",
        message="Optional PR/CI CLI tools (gh, glab) not found in PATH; local workflows work normally.",
        fix_command="Install GitHub CLI ('gh') or GitLab CLI ('glab') if using pull-request delivery",
        details=details,
    )


# ---------------------------------------------------------------------------
# Public Entrypoints
# ---------------------------------------------------------------------------


def run_doctor(
    repo_root: pathlib.Path | str,
    *,
    env: Mapping[str, str] | None = None,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    check_cli_tools: bool = True,
) -> DoctorReport:
    """Run all live environment diagnostic checks read-only and return a `DoctorReport`."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    xdg_config_dir, xdg_data_dir = _resolve_xdg_dirs(
        env_map,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
    )

    is_git_repo, worktree_root, git_common_dir, canonical_root = _resolve_git_context(
        pathlib.Path(repo_root)
    )
    has_custom_xdg = bool(
        xdg_config_home is not None
        or xdg_data_home is not None
        or (env is not None and ("XDG_CONFIG_HOME" in env or "XDG_DATA_HOME" in env))
    )
    storage_ctx = _resolve_storage_context(
        canonical_root,
        is_git_repo=is_git_repo,
        xdg_config_dir=xdg_config_dir,
        xdg_data_dir=xdg_data_dir,
        has_custom_xdg=has_custom_xdg,
    )

    checks = (
        _check_runtime_detection(env_map),
        _check_storage_and_footprint(
            is_git_repo=is_git_repo,
            worktree_root=worktree_root,
            git_common_dir=git_common_dir,
            storage_ctx=storage_ctx,
        ),
        _check_hooks_and_adapters(
            worktree_root=worktree_root,
            storage_ctx=storage_ctx,
            env=env_map,
        ),
        _check_pre_commit_and_governance(
            is_git_repo=is_git_repo,
            worktree_root=worktree_root,
            git_common_dir=git_common_dir,
            storage_ctx=storage_ctx,
        ),
        _check_worktrees_and_state(
            is_git_repo=is_git_repo,
            worktree_root=worktree_root,
            git_common_dir=git_common_dir,
        ),
        _check_optional_integrations(
            env=env_map,
            check_cli_tools=check_cli_tools,
        ),
    )

    summary = {
        "total": len(checks),
        "ok": sum(1 for c in checks if c.status == "ok"),
        "warn": sum(1 for c in checks if c.status == "warn"),
        "fail": sum(1 for c in checks if c.status == "fail"),
    }
    overall_ok = summary["fail"] == 0
    return DoctorReport(
        ok=overall_ok,
        checks=checks,
        summary=summary,
        repo_root=str(canonical_root),
    )


def render_doctor_text(report: DoctorReport | Mapping[str, Any]) -> str:
    """Render a `DoctorReport` (or its dict form) with ✅ / ⚠️ / ❌ markers and fix commands."""
    data = report.to_dict() if isinstance(report, DoctorReport) else dict(report)
    summary = data.get("summary") or {}
    checks = data.get("checks") or []
    status_label = "PASS" if data.get("ok") else "FAIL"

    lines: list[str] = [
        (
            f"Agent Harness Doctor: {status_label} "
            f"({summary.get('ok', 0)} ok, {summary.get('warn', 0)} warn, {summary.get('fail', 0)} fail)"
        )
    ]
    if data.get("repo_root"):
        lines.append(f"Repository: {data['repo_root']}")

    for check in checks:
        status = str(check.get("status", "warn"))
        marker = STATUS_MARKERS.get(status, "•")
        cid = check.get("id", "unknown")
        cat = check.get("category", "general")
        msg = check.get("message", "")
        lines.append(f"  {marker} [{cat}] {cid}: {msg}")
        fix = check.get("fix_command")
        if fix:
            lines.append(f"      Fix: {fix}")

    return "\n".join(lines)


__all__ = [
    "DoctorCheck",
    "DoctorReport",
    "ENFORCEMENT_MODES",
    "STATUS_MARKERS",
    "STEALTH_PROFILES",
    "STORAGE_PROFILES",
    "VALID_STATUSES",
    "render_doctor_text",
    "run_doctor",
]
