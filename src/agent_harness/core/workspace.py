"""
Multi-Repo Workspace Engine (Without Any Extra Git Control-Plane Repository).

Supports two workspace modes with zero extra Git repositories:
  1. Parent-folder workspace: `<parent_dir>/.harness/workspace.json`
     where `<parent_dir>` is NOT a Git repo and contains sibling Git repos.
  2. Virtual workspace: `<xdg_data>/agent-harness/workspaces/<name>/workspace.json`
     pointing to scattered Git repos across the filesystem and indexed in
     `<xdg_config>/agent-harness/workspaces.json`.

Core capabilities:
  - Repo-scoped ownership overlap detection (`repo_owned_sets_overlap`) so
    identical paths in different repos never collide.
  - Strictly versioned cross-repo references (`<repo>@<ref>:<path>`) resolved
    to an exact commit SHA (from Git refs or verified task receipt `head_sha`),
    read via `git show <sha>:<path>` immune to whatever branch is checked out
    in the target working tree, with optional read-only snapshot materialization
    and behind-origin checks.
  - Cross-repo drift detection (`CROSS_REPO_REF_DRIFT`) when a referenced
    `<repo>@<ref>` advances to a different commit SHA.
  - Coordinated multi-repo PR cross-linking and topological merge ordering with
    stealth mode support (zero harness branding).

Zero external dependencies — Python 3.10+ stdlib and Git only.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import heapq
import inspect
import json
import os
import pathlib
import re
import subprocess
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from .glob_match import (
    atomic_write_bytes,
    atomic_write_json,
    normalize_pattern,
    owned_sets_overlap,
)
from .layout import (
    STEALTH_PROFILES,
    ProjectResolver,
    canonical_repo_root,
    get_xdg_config_home,
    get_xdg_data_home,
    git_common_dir_for,
    slugify_project_name,
)
from .ports import HarnessError, TaskSpec, VerificationReceipt

WORKSPACE_SCHEMA_VERSION = 1
WORKSPACES_REGISTRY_SCHEMA_VERSION = 1
WORKSPACES_REGISTRY_FILENAME = "workspaces.json"
WORKSPACE_MODES: tuple[str, ...] = ("parent-folder", "virtual")

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_DIRNAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_RECEIPT_ATTEMPT_RE = re.compile(r"^(.+)-attempt-(\d+)\.json$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WorkspaceError(HarnessError):
    """Raised when workspace configuration, discovery, or cross-repo operations fail."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if not message:
            message = code
            code = "WORKSPACE_ERROR"
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details: Mapping[str, Any] = MappingProxyType(dict(details or {}))


class InvalidCrossRepoRefError(WorkspaceError, ValueError):
    """Raised when a cross-repo reference violates the strict `<repo>@<ref>:<path>` syntax."""

    def __init__(self, raw: str, reason: str) -> None:
        super().__init__(
            "INVALID_CROSS_REPO_REF",
            f"Invalid cross-repo ref {raw!r}: {reason}",
            details={"raw": raw, "reason": reason},
        )


# ---------------------------------------------------------------------------
# Internal Helpers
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


def _unfreeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_value(v) for v in value]
    return value


def _run_git(cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


def _run_git_bytes(cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
    )


def _read_json_file(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _safe_workspace_dirname(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise WorkspaceError("INVALID_WORKSPACE_NAME", "Workspace name cannot be empty.")
    safe = _SAFE_DIRNAME_RE.sub("-", cleaned).strip("-.")
    if not safe or safe in (".", ".."):
        safe = slugify_project_name(cleaned)
    return safe


def _validate_alias(alias: str) -> str:
    cleaned = (alias or "").strip()
    if not cleaned or not _ALIAS_RE.match(cleaned):
        raise WorkspaceError(
            "INVALID_REPO_ALIAS",
            f"Invalid repository alias {alias!r}: must match {_ALIAS_RE.pattern}",
        )
    return cleaned


def _is_git_repo_dir(path: pathlib.Path) -> bool:
    """Return True if `path` has a `.git` entry or lies inside a Git worktree."""
    if not path.exists():
        return False
    if (path / ".git").exists():
        return True
    return git_common_dir_for(path) is not None


def _should_index_workspace(
    mode: str,
    *,
    xdg_config_home: pathlib.Path | str | None,
    env: Mapping[str, str] | None,
) -> bool:
    """
    Virtual workspaces are always indexed in `<xdg_config>/agent-harness/workspaces.json`.
    Parent-folder workspaces are only indexed when an explicit XDG config directory is
    supplied (parameter or `XDG_CONFIG_HOME` env var) so local parent-folder workspaces
    never mutate the real user `$HOME` unexpectedly.
    """
    if mode == "virtual":
        return True
    if xdg_config_home is not None:
        return True
    source_env = os.environ if env is None else env
    return bool(source_env.get("XDG_CONFIG_HOME", "").strip())


def workspaces_registry_path(
    xdg_config_home: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Return `<xdg_config_home>/agent-harness/workspaces.json`."""
    return (
        get_xdg_config_home(xdg_config_home, env=env)
        / "agent-harness"
        / WORKSPACES_REGISTRY_FILENAME
    )


def _detect_default_branch(repo_root: pathlib.Path) -> str:
    sym_origin = _run_git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if sym_origin.returncode == 0:
        out = sym_origin.stdout.strip()
        if out.startswith("origin/"):
            return out[len("origin/") :]
        if out:
            return out
    sym_head = _run_git(repo_root, "symbolic-ref", "--short", "HEAD")
    if sym_head.returncode == 0 and sym_head.stdout.strip():
        return sym_head.stdout.strip()
    for candidate in ("main", "master"):
        check = _run_git(repo_root, "show-ref", "--verify", "--quiet", f"refs/heads/{candidate}")
        if check.returncode == 0:
            return candidate
    return "main"


def _detect_remote_url(repo_root: pathlib.Path, remote: str = "origin") -> str:
    res = _run_git(repo_root, "remote", "get-url", remote)
    if res.returncode == 0:
        return res.stdout.strip()
    return ""


def _detect_storage_profile(
    repo_root: pathlib.Path,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    try:
        resolver = ProjectResolver(
            xdg_config_home=xdg_config_home,
            xdg_data_home=xdg_data_home,
            env=env,
        )
        layout = resolver.resolve(repo_root)
        if layout is not None:
            return layout.profile
    except Exception:
        pass
    return "unconfigured"


def _branch_divergence(
    repo_root: pathlib.Path,
    local_sha: str,
    branch: str,
    *,
    remote: str = "origin",
) -> tuple[bool, int, bool, int, str]:
    """
    Compare `local_sha` against local remote-tracking ref `refs/remotes/<remote>/<branch>`.
    Returns `(behind_origin, behind_count, ahead_origin, ahead_count, origin_sha)`.
    """
    if not local_sha or not branch or branch == "HEAD":
        return False, 0, False, 0, ""
    remote_ref = f"refs/remotes/{remote}/{branch}"
    check = _run_git(repo_root, "rev-parse", "--verify", "--quiet", f"{remote_ref}^{{commit}}")
    if check.returncode != 0 or not check.stdout.strip():
        return False, 0, False, 0, ""
    origin_sha = check.stdout.strip()
    if origin_sha == local_sha:
        return False, 0, False, 0, origin_sha

    behind_res = _run_git(repo_root, "rev-list", "--count", f"{local_sha}..{origin_sha}")
    ahead_res = _run_git(repo_root, "rev-list", "--count", f"{origin_sha}..{local_sha}")
    behind_count = int(behind_res.stdout.strip()) if behind_res.returncode == 0 and behind_res.stdout.strip().isdigit() else 0
    ahead_count = int(ahead_res.stdout.strip()) if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit() else 0
    return behind_count > 0, behind_count, ahead_count > 0, ahead_count, origin_sha


# ---------------------------------------------------------------------------
# Frozen Domain Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkspaceRepo:
    """Single Git repository attached to a multi-repo workspace."""

    alias: str
    path: pathlib.Path
    default_branch: str = "main"
    storage_profile: str = "unconfigured"
    remote_url: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        alias = _validate_alias(self.alias)
        object.__setattr__(self, "alias", alias)
        object.__setattr__(self, "path", pathlib.Path(self.path).expanduser().resolve())
        object.__setattr__(self, "default_branch", (self.default_branch or "main").strip())
        object.__setattr__(
            self,
            "storage_profile",
            (self.storage_profile or "unconfigured").strip(),
        )
        object.__setattr__(self, "remote_url", (self.remote_url or "").strip())
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "alias": self.alias,
            "path": str(self.path),
            "default_branch": self.default_branch,
            "storage_profile": self.storage_profile,
        }
        if self.remote_url:
            payload["remote_url"] = self.remote_url
        if self.metadata:
            payload["metadata"] = _unfreeze_value(self.metadata)
        return payload

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        alias: str | None = None,
        base_dir: pathlib.Path | None = None,
    ) -> WorkspaceRepo:
        resolved_alias = str(alias if alias is not None else data.get("alias", ""))
        raw_path = pathlib.Path(str(data["path"])).expanduser()
        if not raw_path.is_absolute() and base_dir is not None:
            raw_path = (base_dir / raw_path).resolve()
        else:
            raw_path = raw_path.resolve()
        return cls(
            alias=resolved_alias,
            path=raw_path,
            default_branch=str(data.get("default_branch") or "main"),
            storage_profile=str(data.get("storage_profile") or "unconfigured"),
            remote_url=str(data.get("remote_url") or ""),
            metadata=data.get("metadata") or {},
        )


@dataclass(frozen=True)
class WorkspaceConfig:
    """Immutable configuration for a parent-folder or virtual multi-repo workspace."""

    name: str
    mode: str
    workspace_root: pathlib.Path
    config_path: pathlib.Path
    docs_dir: pathlib.Path
    repos: Mapping[str, WorkspaceRepo] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: int = WORKSPACE_SCHEMA_VERSION
    created_at: str = ""
    updated_at: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        cleaned_name = (self.name or "").strip()
        if not cleaned_name:
            raise WorkspaceError("INVALID_WORKSPACE_NAME", "Workspace name cannot be empty.")
        mode = (self.mode or "").strip().lower()
        if mode not in WORKSPACE_MODES:
            raise WorkspaceError(
                "INVALID_WORKSPACE_MODE",
                f"Unsupported workspace mode {self.mode!r} (expected one of {WORKSPACE_MODES})",
            )
        object.__setattr__(self, "name", cleaned_name)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "workspace_root", pathlib.Path(self.workspace_root).expanduser().resolve())
        object.__setattr__(self, "config_path", pathlib.Path(self.config_path).expanduser().resolve())
        object.__setattr__(self, "docs_dir", pathlib.Path(self.docs_dir).expanduser().resolve())

        normalized_repos: dict[str, WorkspaceRepo] = {}
        for key, value in (self.repos or {}).items():
            repo_obj = (
                value
                if isinstance(value, WorkspaceRepo)
                else WorkspaceRepo.from_dict(value, alias=str(key), base_dir=self.workspace_root)
            )
            normalized_repos[repo_obj.alias] = repo_obj
        ordered = {k: normalized_repos[k] for k in sorted(normalized_repos)}
        object.__setattr__(self, "repos", MappingProxyType(ordered))
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    @property
    def is_virtual(self) -> bool:
        return self.mode == "virtual"

    @property
    def state_dir(self) -> pathlib.Path:
        if self.mode == "parent-folder":
            return (self.workspace_root / ".harness" / "state").resolve()
        return (self.workspace_root / "state").resolve()

    @property
    def repo_aliases(self) -> tuple[str, ...]:
        return tuple(self.repos.keys())

    def get_repo(self, alias: str) -> WorkspaceRepo:
        key = (alias or "").strip()
        if key not in self.repos:
            raise WorkspaceError(
                "REPO_NOT_FOUND",
                f"Repository alias {alias!r} is not attached to workspace {self.name!r} "
                f"(known: {', '.join(self.repo_aliases) or 'none'}).",
            )
        return self.repos[key]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "name": self.name,
            "mode": self.mode,
            "workspace_root": str(self.workspace_root),
            "config_path": str(self.config_path),
            "docs_dir": str(self.docs_dir),
            "repos": {alias: repo.to_dict() for alias, repo in self.repos.items()},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.metadata:
            payload["metadata"] = _unfreeze_value(self.metadata)
        return payload

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        config_path: pathlib.Path | str | None = None,
    ) -> WorkspaceConfig:
        raw_cfg_path = config_path if config_path is not None else data.get("config_path")
        if raw_cfg_path is None:
            raise WorkspaceError("INVALID_WORKSPACE_CONFIG", "Workspace config is missing 'config_path'.")
        cfg_path = pathlib.Path(str(raw_cfg_path)).expanduser().resolve()

        mode = str(data.get("mode") or "").strip().lower()
        if not mode:
            mode = "parent-folder" if cfg_path.parent.name == ".harness" else "virtual"

        raw_root = data.get("workspace_root")
        if raw_root:
            ws_root = pathlib.Path(str(raw_root)).expanduser().resolve()
        elif mode == "parent-folder" and cfg_path.parent.name == ".harness":
            ws_root = cfg_path.parent.parent.resolve()
        else:
            ws_root = cfg_path.parent.resolve()

        raw_docs = data.get("docs_dir")
        if raw_docs:
            docs_p = pathlib.Path(str(raw_docs)).expanduser()
            docs_dir = docs_p.resolve() if docs_p.is_absolute() else (ws_root / docs_p).resolve()
        elif mode == "parent-folder":
            docs_dir = (ws_root / ".harness" / "docs").resolve()
        else:
            docs_dir = (ws_root / "docs").resolve()

        raw_repos = data.get("repos") or {}
        repos_map: dict[str, WorkspaceRepo] = {}
        if isinstance(raw_repos, Mapping):
            for alias, entry in raw_repos.items():
                if isinstance(entry, Mapping):
                    repos_map[str(alias)] = WorkspaceRepo.from_dict(
                        entry,
                        alias=str(alias),
                        base_dir=ws_root,
                    )
                elif isinstance(entry, str):
                    repos_map[str(alias)] = WorkspaceRepo.from_dict(
                        {"alias": str(alias), "path": entry},
                        alias=str(alias),
                        base_dir=ws_root,
                    )
        elif isinstance(raw_repos, list):
            for entry in raw_repos:
                if isinstance(entry, Mapping):
                    repo_obj = WorkspaceRepo.from_dict(entry, base_dir=ws_root)
                    repos_map[repo_obj.alias] = repo_obj

        return cls(
            name=str(data["name"]),
            mode=mode,
            workspace_root=ws_root,
            config_path=cfg_path,
            docs_dir=docs_dir,
            repos=repos_map,
            schema_version=int(data.get("schema_version", WORKSPACE_SCHEMA_VERSION)),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            metadata=data.get("metadata") or {},
        )


@dataclass(frozen=True)
class CrossRepoRef:
    """Strictly versioned cross-repo file reference: `<repo>@<ref>:<path>`."""

    repo: str
    ref: str
    path: str
    raw: str = ""

    def __post_init__(self) -> None:
        repo = _validate_alias(self.repo)
        ref = (self.ref or "").strip()
        if not ref or any(ch.isspace() for ch in ref):
            raise InvalidCrossRepoRefError(
                self.raw or f"{self.repo}@{self.ref}:{self.path}",
                "version ref must be a non-empty Git ref or task/<id> without whitespace",
            )
        norm_path = normalize_pattern(self.path)
        if not norm_path or norm_path.startswith("/") or ".." in norm_path.split("/"):
            raise InvalidCrossRepoRefError(
                self.raw or f"{self.repo}@{self.ref}:{self.path}",
                "path must be a safe non-empty repository-relative path",
            )
        canonical = f"{repo}@{ref}:{norm_path}"
        object.__setattr__(self, "repo", repo)
        object.__setattr__(self, "ref", ref)
        object.__setattr__(self, "path", norm_path)
        object.__setattr__(self, "raw", canonical)

    @property
    def is_task_ref(self) -> bool:
        return self.ref.lower().startswith("task/") and len(self.ref) > 5

    @property
    def task_id(self) -> str | None:
        if not self.is_task_ref:
            return None
        return self.ref.split("/", 1)[1].strip() or None

    def to_dict(self) -> dict[str, str]:
        return {
            "repo": self.repo,
            "ref": self.ref,
            "path": self.path,
            "raw": self.raw,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrossRepoRef:
        if "raw" in data and data["raw"] and not all(k in data for k in ("repo", "ref", "path")):
            return parse_cross_repo_ref(str(data["raw"]))
        return cls(
            repo=str(data["repo"]),
            ref=str(data["ref"]),
            path=str(data["path"]),
            raw=str(data.get("raw") or ""),
        )


@dataclass(frozen=True)
class ResolvedCrossRepoRef:
    """Deterministic resolution of a `<repo>@<ref>:<path>` reference via `git show`."""

    ref: CrossRepoRef
    repo_path: pathlib.Path
    resolved_sha: str
    resolved_from: str
    content: str
    content_sha256: str
    checked_out_branch: str = ""
    snapshot_path: pathlib.Path | None = None
    behind_origin: bool = False
    behind_count: int = 0
    origin_sha: str = ""
    warnings: tuple[str, ...] = ()
    resolved_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo_path", pathlib.Path(self.repo_path).expanduser().resolve())
        if self.snapshot_path is not None:
            object.__setattr__(self, "snapshot_path", pathlib.Path(self.snapshot_path).expanduser().resolve())
        object.__setattr__(self, "warnings", tuple(str(w) for w in self.warnings))

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.ref.raw,
            "repo": self.ref.repo,
            "ref": self.ref.ref,
            "path": self.ref.path,
            "repo_path": str(self.repo_path),
            "resolved_sha": self.resolved_sha,
            "resolved_from": self.resolved_from,
            "content": self.content,
            "content_sha256": self.content_sha256,
            "checked_out_branch": self.checked_out_branch,
            "snapshot_path": str(self.snapshot_path) if self.snapshot_path is not None else None,
            "behind_origin": self.behind_origin,
            "behind_count": self.behind_count,
            "origin_sha": self.origin_sha,
            "warnings": list(self.warnings),
            "resolved_at": self.resolved_at,
        }


@dataclass(frozen=True)
class DriftFinding:
    """Structured finding emitted when a versioned cross-repo ref drifts from its recorded SHA."""

    code: str
    severity: str
    repo: str
    ref: str
    path: str
    raw: str
    recorded_sha: str
    current_sha: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "repo": self.repo,
            "ref": self.ref,
            "path": self.path,
            "raw": self.raw,
            "recorded_sha": self.recorded_sha,
            "current_sha": self.current_sha,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriftFinding:
        return cls(
            code=str(data["code"]),
            severity=str(data.get("severity", "error")),
            repo=str(data["repo"]),
            ref=str(data["ref"]),
            path=str(data["path"]),
            raw=str(data["raw"]),
            recorded_sha=str(data.get("recorded_sha", "")),
            current_sha=str(data.get("current_sha", "")),
            message=str(data.get("message", "")),
        )


# ---------------------------------------------------------------------------
# XDG Workspaces Registry Helpers
# ---------------------------------------------------------------------------


def _load_workspaces_registry(
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    reg_path = workspaces_registry_path(xdg_config_home, env=env)
    data = _read_json_file(reg_path)
    if data is None or not isinstance(data.get("workspaces"), list):
        return {
            "schema_version": WORKSPACES_REGISTRY_SCHEMA_VERSION,
            "workspaces": [],
        }
    return {
        "schema_version": int(data.get("schema_version", WORKSPACES_REGISTRY_SCHEMA_VERSION)),
        "workspaces": [dict(item) for item in data["workspaces"] if isinstance(item, Mapping)],
    }


def _save_workspaces_registry(
    registry: Mapping[str, Any],
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    reg_path = workspaces_registry_path(xdg_config_home, env=env)
    atomic_write_json(reg_path, dict(registry))


def _register_workspace_entry(
    ws: WorkspaceConfig,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    registry = _load_workspaces_registry(xdg_config_home=xdg_config_home, env=env)
    entries: list[dict[str, Any]] = registry["workspaces"]
    slug = slugify_project_name(ws.name)
    now = _utcnow_iso()

    existing_idx: int | None = None
    for idx, item in enumerate(entries):
        if (
            str(item.get("name", "")) == ws.name
            or str(item.get("config_path", "")) == str(ws.config_path)
        ):
            existing_idx = idx
            break

    created_at = (
        str(entries[existing_idx].get("created_at") or ws.created_at or now)
        if existing_idx is not None
        else (ws.created_at or now)
    )
    entry: dict[str, Any] = {
        "name": ws.name,
        "slug": slug,
        "mode": ws.mode,
        "workspace_root": str(ws.workspace_root),
        "config_path": str(ws.config_path),
        "docs_dir": str(ws.docs_dir),
        "repos": {alias: str(repo.path) for alias, repo in ws.repos.items()},
        "created_at": created_at,
        "updated_at": ws.updated_at or now,
    }
    if existing_idx is not None:
        entries[existing_idx] = entry
    else:
        entries.append(entry)
    _save_workspaces_registry(registry, xdg_config_home=xdg_config_home, env=env)
    return entry


def list_workspaces(
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return all workspace entries indexed in `<xdg_config>/agent-harness/workspaces.json`."""
    return list(_load_workspaces_registry(xdg_config_home=xdg_config_home, env=env)["workspaces"])


def _ensure_workspace(
    workspace: WorkspaceConfig | pathlib.Path | str,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> WorkspaceConfig:
    if isinstance(workspace, WorkspaceConfig):
        return workspace
    return load_workspace(
        workspace,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )


# ---------------------------------------------------------------------------
# Workspace Lifecycle: Create, Attach, Load, Discover
# ---------------------------------------------------------------------------


def create_workspace(
    name: str,
    *,
    workspace_dir: pathlib.Path | str | None = None,
    virtual: bool = False,
    repos: Mapping[str, pathlib.Path | str]
    | Sequence[tuple[str, pathlib.Path | str]]
    | None = None,
    docs_dir: pathlib.Path | str | None = None,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> WorkspaceConfig:
    """
    Create a multi-repo workspace WITHOUT creating any extra Git repository.

    - Parent-folder mode (`virtual=False`): writes `<workspace_dir>/.harness/workspace.json`.
      Raises `WorkspaceError("WORKSPACE_IS_GIT_REPO", ...)` if `workspace_dir` itself is
      a Git repository.
    - Virtual mode (`virtual=True`): writes
      `<xdg_data>/agent-harness/workspaces/<name>/workspace.json` and indexes it in
      `<xdg_config>/agent-harness/workspaces.json`.
    """
    cleaned_name = (name or "").strip()
    if not cleaned_name:
        raise WorkspaceError("INVALID_WORKSPACE_NAME", "Workspace name cannot be empty.")

    if virtual:
        mode = "virtual"
        dirname = _safe_workspace_dirname(cleaned_name)
        data_home = get_xdg_data_home(xdg_data_home, env=env)
        ws_root = (data_home / "agent-harness" / "workspaces" / dirname).resolve()
        config_path = ws_root / "workspace.json"
        resolved_docs = (
            pathlib.Path(docs_dir).expanduser().resolve()
            if docs_dir is not None
            else (ws_root / "docs").resolve()
        )
    else:
        if workspace_dir is None:
            raise WorkspaceError(
                "WORKSPACE_DIR_REQUIRED",
                "Specify `workspace_dir` for a parent-folder workspace, or pass `virtual=True`.",
            )
        mode = "parent-folder"
        ws_root = pathlib.Path(workspace_dir).expanduser().resolve()
        if ws_root.exists() and _is_git_repo_dir(ws_root):
            raise WorkspaceError(
                "WORKSPACE_IS_GIT_REPO",
                f"Parent-folder workspace root {ws_root} must NOT be a Git repository.",
            )
        # Also reject creating a parent-folder workspace inside an existing Git ancestor.
        probe = ws_root
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if probe.exists() and _is_git_repo_dir(probe):
            raise WorkspaceError(
                "WORKSPACE_IS_GIT_REPO",
                f"Parent-folder workspace root {ws_root} lies inside a Git repository ({probe}).",
            )
        config_path = ws_root / ".harness" / "workspace.json"
        resolved_docs = (
            pathlib.Path(docs_dir).expanduser().resolve()
            if docs_dir is not None
            else (ws_root / ".harness" / "docs").resolve()
        )

    ws_root.mkdir(parents=True, exist_ok=True)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_docs.mkdir(parents=True, exist_ok=True)

    now = _utcnow_iso()
    ws = WorkspaceConfig(
        name=cleaned_name,
        mode=mode,
        workspace_root=ws_root,
        config_path=config_path,
        docs_dir=resolved_docs,
        repos={},
        schema_version=WORKSPACE_SCHEMA_VERSION,
        created_at=now,
        updated_at=now,
    )

    atomic_write_json(ws.config_path, ws.to_dict())
    if _should_index_workspace(mode, xdg_config_home=xdg_config_home, env=env):
        _register_workspace_entry(ws, xdg_config_home=xdg_config_home, env=env)

    if repos:
        items: Iterable[tuple[str, Any]]
        if isinstance(repos, Mapping):
            items = repos.items()
        else:
            items = repos
        for alias, repo_entry in items:
            if isinstance(repo_entry, WorkspaceRepo):
                ws = attach_repo(
                    ws,
                    alias,
                    repo_entry.path,
                    default_branch=repo_entry.default_branch,
                    storage_profile=repo_entry.storage_profile,
                    xdg_config_home=xdg_config_home,
                    xdg_data_home=xdg_data_home,
                    env=env,
                )
            else:
                ws = attach_repo(
                    ws,
                    alias,
                    repo_entry,
                    xdg_config_home=xdg_config_home,
                    xdg_data_home=xdg_data_home,
                    env=env,
                )

    return ws


def attach_repo(
    workspace: WorkspaceConfig | pathlib.Path | str,
    alias: str,
    repo_path: pathlib.Path | str,
    *,
    default_branch: str | None = None,
    storage_profile: str | None = None,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> WorkspaceConfig:
    """Attach (or update) a Git repository under `alias` in `workspace`."""
    ws = _ensure_workspace(
        workspace,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    clean_alias = _validate_alias(alias)

    candidate = pathlib.Path(repo_path).expanduser()
    if not candidate.is_absolute():
        candidate = (ws.workspace_root / candidate).resolve()
    else:
        candidate = candidate.resolve()

    if not candidate.is_dir():
        raise WorkspaceError(
            "REPO_PATH_NOT_FOUND",
            f"Repository path does not exist: {candidate}",
        )
    if git_common_dir_for(candidate) is None:
        raise WorkspaceError(
            "NOT_A_GIT_REPO",
            f"Attached path {candidate} is not a Git repository.",
        )

    canon_repo = canonical_repo_root(candidate)
    resolved_branch = (
        default_branch.strip()
        if default_branch is not None and default_branch.strip()
        else _detect_default_branch(canon_repo)
    )
    resolved_profile = (
        storage_profile.strip()
        if storage_profile is not None and storage_profile.strip()
        else _detect_storage_profile(
            canon_repo,
            xdg_config_home=xdg_config_home,
            xdg_data_home=xdg_data_home,
            env=env,
        )
    )
    remote_url = _detect_remote_url(canon_repo)

    repo_obj = WorkspaceRepo(
        alias=clean_alias,
        path=canon_repo,
        default_branch=resolved_branch,
        storage_profile=resolved_profile,
        remote_url=remote_url,
    )
    updated_repos = dict(ws.repos)
    updated_repos[clean_alias] = repo_obj

    now = _utcnow_iso()
    updated = WorkspaceConfig(
        name=ws.name,
        mode=ws.mode,
        workspace_root=ws.workspace_root,
        config_path=ws.config_path,
        docs_dir=ws.docs_dir,
        repos=updated_repos,
        schema_version=ws.schema_version,
        created_at=ws.created_at or now,
        updated_at=now,
        metadata=ws.metadata,
    )
    atomic_write_json(updated.config_path, updated.to_dict())
    if _should_index_workspace(updated.mode, xdg_config_home=xdg_config_home, env=env):
        _register_workspace_entry(updated, xdg_config_home=xdg_config_home, env=env)
    return updated


def load_workspace(
    path_or_name: pathlib.Path | str,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> WorkspaceConfig:
    """
    Load a `WorkspaceConfig` from a `workspace.json` file, a parent-folder directory,
    a virtual workspace directory, or a registered workspace name.
    """
    raw = str(path_or_name).strip()
    if not raw:
        raise WorkspaceError("WORKSPACE_NOT_FOUND", "Workspace path or name cannot be empty.")

    candidate = pathlib.Path(raw).expanduser()
    if candidate.is_file():
        data = _read_json_file(candidate.resolve())
        if data is None or "name" not in data:
            raise WorkspaceError(
                "INVALID_WORKSPACE_CONFIG",
                f"Malformed workspace configuration file: {candidate}",
            )
        return WorkspaceConfig.from_dict(data, config_path=candidate.resolve())

    if candidate.is_dir():
        resolved_dir = candidate.resolve()
        for cfg_candidate in (
            resolved_dir / ".harness" / "workspace.json",
            resolved_dir / "workspace.json",
        ):
            data = _read_json_file(cfg_candidate)
            if data is not None and "name" in data:
                return WorkspaceConfig.from_dict(data, config_path=cfg_candidate)

    # Lookup by workspace name or slug in XDG registry.
    slug = slugify_project_name(raw)
    entries = list_workspaces(xdg_config_home=xdg_config_home, env=env)
    for entry in entries:
        if str(entry.get("name", "")) == raw or str(entry.get("slug", "")) == slug:
            cfg_path = pathlib.Path(str(entry.get("config_path", ""))).expanduser()
            data = _read_json_file(cfg_path)
            if data is not None and "name" in data:
                return WorkspaceConfig.from_dict(data, config_path=cfg_path)

    # Direct XDG data fallback for virtual workspaces.
    data_home = get_xdg_data_home(xdg_data_home, env=env)
    ws_base = data_home / "agent-harness" / "workspaces"
    for dir_name in dict.fromkeys((_safe_workspace_dirname(raw), slug)):
        cfg_path = ws_base / dir_name / "workspace.json"
        data = _read_json_file(cfg_path)
        if data is not None and "name" in data:
            return WorkspaceConfig.from_dict(data, config_path=cfg_path)

    raise WorkspaceError("WORKSPACE_NOT_FOUND", f"Workspace not found: {path_or_name!r}")


def _is_path_equal_or_child(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def discover_workspace(
    cwd: pathlib.Path | str = ".",
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> WorkspaceConfig | None:
    """
    Discover the active workspace containing `cwd`:
      1. Walk upward from `cwd` looking for `<dir>/.harness/workspace.json`
         (or a virtual workspace root `workspace.json`).
      2. Search XDG-indexed workspaces (and `<xdg_data>/agent-harness/workspaces/*/workspace.json`)
         whose workspace root or attached repository contains `cwd` (or its canonical Git root).
    """
    target = pathlib.Path(cwd).expanduser()
    if target.is_file():
        target = target.parent
    target = target.resolve()

    # 1. Ancestor walk for parent-folder (or local virtual) workspace.json.
    for ancestor in (target, *target.parents):
        parent_cfg = ancestor / ".harness" / "workspace.json"
        if parent_cfg.is_file():
            data = _read_json_file(parent_cfg)
            if data is not None and "name" in data and "repos" in data:
                return WorkspaceConfig.from_dict(data, config_path=parent_cfg)
        direct_cfg = ancestor / "workspace.json"
        if direct_cfg.is_file():
            data = _read_json_file(direct_cfg)
            if (
                data is not None
                and "name" in data
                and "mode" in data
                and "repos" in data
                and data.get("mode") in WORKSPACE_MODES
            ):
                return WorkspaceConfig.from_dict(data, config_path=direct_cfg)

    # 2. Check registered and XDG-stored workspaces.
    canon_repo: pathlib.Path | None = None
    if target.exists() and git_common_dir_for(target) is not None:
        canon_repo = canonical_repo_root(target)

    candidate_configs: list[pathlib.Path] = []
    seen_cfgs: set[pathlib.Path] = set()
    for entry in list_workspaces(xdg_config_home=xdg_config_home, env=env):
        raw_cfg = str(entry.get("config_path", "")).strip()
        if raw_cfg:
            p = pathlib.Path(raw_cfg).expanduser().resolve()
            if p.is_file() and p not in seen_cfgs:
                seen_cfgs.add(p)
                candidate_configs.append(p)

    ws_data_dir = get_xdg_data_home(xdg_data_home, env=env) / "agent-harness" / "workspaces"
    if ws_data_dir.is_dir():
        for cfg_path in sorted(ws_data_dir.glob("*/workspace.json")):
            resolved = cfg_path.resolve()
            if resolved.is_file() and resolved not in seen_cfgs:
                seen_cfgs.add(resolved)
                candidate_configs.append(resolved)

    best_match: tuple[int, WorkspaceConfig] | None = None
    for cfg_path in candidate_configs:
        data = _read_json_file(cfg_path)
        if data is None or "name" not in data:
            continue
        try:
            ws = WorkspaceConfig.from_dict(data, config_path=cfg_path)
        except Exception:
            continue

        matched_depth = -1
        if _is_path_equal_or_child(target, ws.workspace_root):
            matched_depth = max(matched_depth, len(ws.workspace_root.parts))
        for repo in ws.repos.values():
            if _is_path_equal_or_child(target, repo.path):
                matched_depth = max(matched_depth, len(repo.path.parts))
            elif canon_repo is not None and canon_repo == repo.path:
                matched_depth = max(matched_depth, len(repo.path.parts))
        if matched_depth >= 0:
            if best_match is None or matched_depth > best_match[0]:
                best_match = (matched_depth, ws)

    return best_match[1] if best_match is not None else None


# ---------------------------------------------------------------------------
# Workspace Status & Audit
# ---------------------------------------------------------------------------


def workspace_status(
    workspace: WorkspaceConfig | pathlib.Path | str,
    *,
    remote: str = "origin",
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Inspect per-repo branch, clean/dirty status, HEAD SHA, and storage profile."""
    ws = _ensure_workspace(
        workspace,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )

    repos_status: dict[str, dict[str, Any]] = {}
    clean_count = 0
    dirty_count = 0
    missing_count = 0

    for alias in sorted(ws.repos):
        repo = ws.repos[alias]
        exists = repo.path.is_dir()
        is_git = exists and git_common_dir_for(repo.path) is not None
        if not exists or not is_git:
            missing_count += 1
            repos_status[alias] = {
                "alias": alias,
                "path": str(repo.path),
                "exists": exists,
                "is_git_repo": is_git,
                "branch": "",
                "default_branch": repo.default_branch,
                "head_sha": "",
                "clean": False,
                "dirty": False,
                "dirty_files": [],
                "storage_profile": repo.storage_profile,
                "is_stealth": repo.storage_profile in STEALTH_PROFILES,
                "behind_origin": False,
                "ahead_origin": False,
                "behind_count": 0,
                "ahead_count": 0,
                "origin_sha": "",
            }
            continue

        branch_res = _run_git(repo.path, "symbolic-ref", "--short", "HEAD")
        if branch_res.returncode == 0 and branch_res.stdout.strip():
            branch = branch_res.stdout.strip()
        else:
            branch = "HEAD"

        head_res = _run_git(repo.path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""

        porcelain = _run_git(repo.path, "status", "--porcelain")
        dirty_files = [
            line[3:].strip() if len(line) > 3 else line.strip()
            for line in porcelain.stdout.splitlines()
            if line.strip()
        ]
        is_clean = porcelain.returncode == 0 and len(dirty_files) == 0
        if is_clean:
            clean_count += 1
        else:
            dirty_count += 1

        detected_profile = _detect_storage_profile(
            repo.path,
            xdg_config_home=xdg_config_home,
            xdg_data_home=xdg_data_home,
            env=env,
        )
        profile = (
            detected_profile
            if detected_profile != "unconfigured"
            else (repo.storage_profile or "unconfigured")
        )

        behind_origin, behind_count, ahead_origin, ahead_count, origin_sha = _branch_divergence(
            repo.path,
            head_sha,
            branch,
            remote=remote,
        )

        repos_status[alias] = {
            "alias": alias,
            "path": str(repo.path),
            "exists": True,
            "is_git_repo": True,
            "branch": branch,
            "default_branch": repo.default_branch,
            "head_sha": head_sha,
            "clean": is_clean,
            "dirty": not is_clean,
            "dirty_files": dirty_files,
            "storage_profile": profile,
            "is_stealth": profile in STEALTH_PROFILES,
            "behind_origin": behind_origin,
            "ahead_origin": ahead_origin,
            "behind_count": behind_count,
            "ahead_count": ahead_count,
            "origin_sha": origin_sha,
        }

    return {
        "name": ws.name,
        "mode": ws.mode,
        "workspace_root": str(ws.workspace_root),
        "config_path": str(ws.config_path),
        "docs_dir": str(ws.docs_dir),
        "repo_count": len(ws.repos),
        "clean_repos": clean_count,
        "dirty_repos": dirty_count,
        "missing_repos": missing_count,
        "repos": repos_status,
    }


def workspace_audit(
    workspace: WorkspaceConfig | pathlib.Path | str,
    *,
    recorded_refs: Sequence[ResolvedCrossRepoRef | Mapping[str, Any]] = (),
    receipt_lookup: Callable[..., Any] | None = None,
    remote: str = "origin",
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    Consolidated workspace audit checking:
      - Workspace root is NOT a Git control-plane repository.
      - Attached repo existence, Git validity, cleanliness, duplicate paths, and remote lag.
      - Cross-repo reference drift (`CROSS_REPO_REF_DRIFT`) when `recorded_refs` is supplied.
    """
    ws = _ensure_workspace(
        workspace,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    status = workspace_status(
        ws,
        remote=remote,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    findings: list[dict[str, Any]] = []

    root_is_git = _is_git_repo_dir(ws.workspace_root)
    if root_is_git:
        findings.append(
            {
                "code": "WORKSPACE_ROOT_IS_GIT_REPO",
                "severity": "error",
                "repo": "",
                "message": (
                    f"Workspace root {ws.workspace_root} is a Git repository; "
                    "workspaces must not create an extra control-plane Git repo."
                ),
            }
        )

    seen_paths: dict[str, str] = {}
    for alias, info in status["repos"].items():
        repo_path_str = str(info["path"])
        if repo_path_str in seen_paths:
            findings.append(
                {
                    "code": "DUPLICATE_REPO_PATH",
                    "severity": "warning",
                    "repo": alias,
                    "message": (
                        f"Repository {alias!r} points to the same path as "
                        f"{seen_paths[repo_path_str]!r} ({repo_path_str})."
                    ),
                }
            )
        else:
            seen_paths[repo_path_str] = alias

        if not info["exists"]:
            findings.append(
                {
                    "code": "REPO_MISSING",
                    "severity": "error",
                    "repo": alias,
                    "message": f"Repository {alias!r} directory is missing: {repo_path_str}",
                }
            )
            continue
        if not info["is_git_repo"]:
            findings.append(
                {
                    "code": "REPO_NOT_GIT",
                    "severity": "error",
                    "repo": alias,
                    "message": f"Repository {alias!r} path is not a Git repository: {repo_path_str}",
                }
            )
            continue
        if not info["head_sha"]:
            findings.append(
                {
                    "code": "REPO_NO_COMMITS",
                    "severity": "warning",
                    "repo": alias,
                    "message": f"Repository {alias!r} has no commits on HEAD.",
                }
            )
        if info["dirty"]:
            findings.append(
                {
                    "code": "REPO_DIRTY",
                    "severity": "warning",
                    "repo": alias,
                    "message": (
                        f"Repository {alias!r} has {len(info['dirty_files'])} uncommitted "
                        "change(s)."
                    ),
                }
            )
        if info["behind_origin"]:
            findings.append(
                {
                    "code": "REPO_BEHIND_ORIGIN",
                    "severity": "warning",
                    "repo": alias,
                    "message": (
                        f"Repository {alias!r} branch {info['branch']!r} is behind "
                        f"{remote}/{info['branch']} by {info['behind_count']} commit(s)."
                    ),
                }
            )

    drift_findings: list[DriftFinding] = []
    if recorded_refs:
        drift_findings = detect_cross_repo_drift(
            ws,
            recorded_refs,
            receipt_lookup=receipt_lookup,
            remote=remote,
            xdg_config_home=xdg_config_home,
            xdg_data_home=xdg_data_home,
            env=env,
        )
        for df in drift_findings:
            findings.append(df.to_dict())

    errors_count = sum(1 for f in findings if f.get("severity") == "error")
    warnings_count = sum(1 for f in findings if f.get("severity") == "warning")

    return {
        "ok": errors_count == 0 and len(drift_findings) == 0,
        "workspace_name": ws.name,
        "mode": ws.mode,
        "workspace_root": str(ws.workspace_root),
        "workspace_root_is_git_repo": root_is_git,
        "status": status,
        "findings": findings,
        "drift_findings": [df.to_dict() for df in drift_findings],
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "drift_count": len(drift_findings),
    }


# ---------------------------------------------------------------------------
# Repo-Scoped Ownership Overlap Detection
# ---------------------------------------------------------------------------


def repo_owned_sets_overlap(
    repo_a: str | None,
    paths_a: Iterable[str],
    repo_b: str | None,
    paths_b: Iterable[str],
) -> list[tuple[str, str]]:
    """
    Detect ownership overlaps scoped to `(repo, path)`:
      - Identical or overlapping paths in DIFFERENT repositories NEVER conflict (`[]`).
      - Paths in the SAME repository (including both empty / default single-repo)
        delegate to exact glob intersection via `core.glob_match.owned_sets_overlap`.
    """
    norm_a = (repo_a or "").strip()
    norm_b = (repo_b or "").strip()
    if norm_a != norm_b:
        return []
    return owned_sets_overlap(paths_a, paths_b)


# ---------------------------------------------------------------------------
# Strictly Versioned Cross-Repo References (`<repo>@<ref>:<path>`)
# ---------------------------------------------------------------------------


def parse_cross_repo_ref(raw: str) -> CrossRepoRef:
    """
    Parse and validate a strictly versioned cross-repo reference `<repo>@<ref>:<path>`.

    Unversioned references missing `@<ref>` (e.g. `bff-api:src/index.ts` or relative
    filesystem paths like `../bff-api/src/index.ts`) are unconditionally rejected.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        raise InvalidCrossRepoRefError(raw, "reference cannot be empty")
    if ":" not in cleaned:
        raise InvalidCrossRepoRefError(
            raw,
            "missing ':' path separator; expected strictly versioned '<repo>@<ref>:<path>'",
        )
    target_part, path_part = cleaned.split(":", 1)
    if "@" not in target_part:
        raise InvalidCrossRepoRefError(
            raw,
            "unversioned reference missing '@<ref>'; expected '<repo>@<ref>:<path>'",
        )
    repo_part, ref_part = target_part.split("@", 1)
    repo_clean = repo_part.strip()
    ref_clean = ref_part.strip()
    if not repo_clean or not _ALIAS_RE.match(repo_clean):
        raise InvalidCrossRepoRefError(
            raw,
            f"invalid repository alias {repo_clean!r}",
        )
    if not ref_clean or any(ch.isspace() for ch in ref_clean) or ".." in ref_clean:
        raise InvalidCrossRepoRefError(
            raw,
            f"invalid version ref {ref_clean!r}",
        )
    raw_path = path_part.strip().replace("\\", "/")
    if not raw_path:
        raise InvalidCrossRepoRefError(raw, "file path after ':' cannot be empty")
    if raw_path.startswith("/") or ".." in raw_path.split("/"):
        raise InvalidCrossRepoRefError(
            raw,
            f"unsafe file path {raw_path!r}; must be repository-relative without '..'",
        )
    norm_path = normalize_pattern(raw_path)
    if not norm_path:
        raise InvalidCrossRepoRefError(raw, "file path after ':' cannot be empty")
    return CrossRepoRef(repo=repo_clean, ref=ref_clean, path=norm_path, raw=cleaned)


def _extract_receipt_head_sha(result: Any) -> str | None:
    if result is None:
        return None
    if isinstance(result, str):
        sha = result.strip()
        return sha or None
    if isinstance(result, VerificationReceipt):
        if result.passed and result.head_sha:
            return result.head_sha.strip()
        return None
    if isinstance(result, Mapping):
        if result.get("passed", True) and result.get("head_sha"):
            return str(result["head_sha"]).strip() or None
        return None
    return None


def _invoke_receipt_lookup(
    lookup: Callable[..., Any],
    repo_alias: str,
    task_id: str,
    repo_path: pathlib.Path,
) -> str | None:
    sig = inspect.signature(lookup)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 3:
        raw_res = lookup(repo_alias, task_id, repo_path)
    elif len(positional) == 2:
        raw_res = lookup(repo_alias, task_id)
    elif len(positional) == 1:
        raw_res = lookup(task_id)
    else:
        raw_res = lookup()
    return _extract_receipt_head_sha(raw_res)


def _default_receipt_head_sha(
    repo_path: pathlib.Path,
    task_id: str,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Scan the target repo's harness state receipt directories for the latest passing receipt."""
    receipt_dirs: list[pathlib.Path] = []
    common = git_common_dir_for(repo_path)
    if common is not None:
        receipt_dirs.append(common / "harness" / "receipts")

    try:
        layout = ProjectResolver(
            xdg_config_home=xdg_config_home,
            xdg_data_home=xdg_data_home,
            env=env,
        ).resolve(repo_path)
        if layout is not None:
            rdir = layout.state_dir / "receipts"
            if rdir not in receipt_dirs:
                receipt_dirs.append(rdir)
    except Exception:
        pass

    target_lower = task_id.strip().lower()
    candidates: list[tuple[int, str]] = []
    for rdir in receipt_dirs:
        if not rdir.is_dir():
            continue
        for path in rdir.glob("*.json"):
            match = _RECEIPT_ATTEMPT_RE.match(path.name)
            if not match:
                continue
            file_task_id, attempt_str = match.group(1), match.group(2)
            if file_task_id.lower() != target_lower:
                continue
            data = _read_json_file(path)
            if data is None:
                continue
            if not data.get("passed", False):
                continue
            head_sha = str(data.get("head_sha") or "").strip()
            if head_sha:
                candidates.append((int(attempt_str), head_sha))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _resolve_ref_commit_sha(
    repo: WorkspaceRepo,
    ref_obj: CrossRepoRef,
    *,
    receipt_lookup: Callable[..., Any] | None = None,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Resolve `(commit_sha, resolved_from)` for `ref_obj` in `repo`."""
    if ref_obj.is_task_ref and ref_obj.task_id:
        receipt_sha: str | None = None
        if receipt_lookup is not None:
            receipt_sha = _invoke_receipt_lookup(
                receipt_lookup,
                repo.alias,
                ref_obj.task_id,
                repo.path,
            )
        else:
            receipt_sha = _default_receipt_head_sha(
                repo.path,
                ref_obj.task_id,
                xdg_config_home=xdg_config_home,
                xdg_data_home=xdg_data_home,
                env=env,
            )
        if receipt_sha:
            verify = _run_git(
                repo.path,
                "rev-parse",
                "--verify",
                "--quiet",
                f"{receipt_sha}^{{commit}}",
            )
            if verify.returncode != 0 or not verify.stdout.strip():
                raise WorkspaceError(
                    "RECEIPT_SHA_NOT_FOUND",
                    f"Verified receipt head_sha {receipt_sha!r} for {ref_obj.raw!r} "
                    f"does not exist in {repo.path}.",
                )
            return verify.stdout.strip(), "receipt"

    res = _run_git(repo.path, "rev-parse", "--verify", "--quiet", f"{ref_obj.ref}^{{commit}}")
    if res.returncode != 0 or not res.stdout.strip():
        raise WorkspaceError(
            "REF_NOT_FOUND",
            f"Cannot resolve ref {ref_obj.ref!r} in repository {repo.alias!r} ({repo.path}).",
        )
    commit_sha = res.stdout.strip()

    is_named_ref = (
        _run_git(repo.path, "show-ref", "--verify", "--quiet", f"refs/heads/{ref_obj.ref}").returncode == 0
        or _run_git(repo.path, "show-ref", "--verify", "--quiet", f"refs/tags/{ref_obj.ref}").returncode == 0
    )
    if not is_named_ref and _HEX_SHA_RE.match(ref_obj.ref) and commit_sha.startswith(ref_obj.ref.lower()):
        return commit_sha, "commit-sha"
    return commit_sha, "git-ref"


def resolve_cross_repo_ref(
    workspace: WorkspaceConfig | pathlib.Path | str,
    raw_or_ref: str | CrossRepoRef,
    *,
    state_dir: pathlib.Path | str | None = None,
    materialize: bool = False,
    receipt_lookup: Callable[..., Any] | None = None,
    remote: str = "origin",
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> ResolvedCrossRepoRef:
    """
    Resolve a strictly versioned `<repo>@<ref>:<path>` reference:
      1. Resolves the exact commit SHA from a verified task receipt (`task/<id>`)
         or Git branch/tag/SHA.
      2. Reads exact file contents directly via `git show <sha>:<path>`, completely
         immune to whichever branch is currently checked out in the target repo.
      3. Checks whether the local branch ref is behind `<remote>/<ref>` when a
         remote-tracking ref exists.
      4. Optionally materializes a read-only (`0o444`) snapshot under
         `<state_dir>/cross-refs/`.
    """
    ws = _ensure_workspace(
        workspace,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    ref_obj = raw_or_ref if isinstance(raw_or_ref, CrossRepoRef) else parse_cross_repo_ref(raw_or_ref)
    repo = ws.get_repo(ref_obj.repo)
    if not repo.path.is_dir() or git_common_dir_for(repo.path) is None:
        raise WorkspaceError(
            "REPO_UNAVAILABLE",
            f"Repository {repo.alias!r} is missing or not a valid Git repo: {repo.path}",
        )

    branch_res = _run_git(repo.path, "symbolic-ref", "--short", "HEAD")
    checked_out_branch = (
        branch_res.stdout.strip()
        if branch_res.returncode == 0 and branch_res.stdout.strip()
        else "HEAD"
    )

    resolved_sha, resolved_from = _resolve_ref_commit_sha(
        repo,
        ref_obj,
        receipt_lookup=receipt_lookup,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )

    show_res = _run_git_bytes(repo.path, "show", f"{resolved_sha}:{ref_obj.path}")
    if show_res.returncode != 0:
        err_msg = show_res.stderr.decode("utf-8", errors="replace").strip()
        raise WorkspaceError(
            "PATH_NOT_FOUND_AT_REF",
            f"Path {ref_obj.path!r} not found at {ref_obj.repo}@{resolved_sha[:12]}: {err_msg}",
        )

    raw_bytes = show_res.stdout
    content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    content = raw_bytes.decode("utf-8", errors="replace")

    warnings: list[str] = []
    behind_origin, behind_count, _ahead, _ahead_cnt, origin_sha = _branch_divergence(
        repo.path,
        resolved_sha,
        ref_obj.ref,
        remote=remote,
    )
    if behind_origin:
        warnings.append(
            f"{ref_obj.repo}@{ref_obj.ref} is behind {remote}/{ref_obj.ref} by "
            f"{behind_count} commit(s) (local={resolved_sha[:12]}, {remote}={origin_sha[:12]})"
        )

    snapshot_path: pathlib.Path | None = None
    if materialize:
        base_state = (
            pathlib.Path(state_dir).expanduser().resolve()
            if state_dir is not None
            else ws.state_dir
        )
        safe_ref = _SAFE_DIRNAME_RE.sub("_", ref_obj.ref).strip("_.") or "ref"
        cross_refs_root = (base_state / "cross-refs" / ref_obj.repo / safe_ref / resolved_sha[:12]).resolve()
        target_snapshot = (cross_refs_root / ref_obj.path).resolve()
        if not _is_path_equal_or_child(target_snapshot, cross_refs_root):
            raise WorkspaceError(
                "UNSAFE_SNAPSHOT_PATH",
                f"Snapshot path escaped cross-refs root: {ref_obj.path!r}",
            )
        atomic_write_bytes(target_snapshot, raw_bytes, mode=0o444)
        snapshot_path = target_snapshot

    return ResolvedCrossRepoRef(
        ref=ref_obj,
        repo_path=repo.path,
        resolved_sha=resolved_sha,
        resolved_from=resolved_from,
        content=content,
        content_sha256=content_sha256,
        checked_out_branch=checked_out_branch,
        snapshot_path=snapshot_path,
        behind_origin=behind_origin,
        behind_count=behind_count,
        origin_sha=origin_sha,
        warnings=tuple(warnings),
        resolved_at=_utcnow_iso(),
    )


def _unpack_recorded_ref(
    entry: ResolvedCrossRepoRef | Mapping[str, Any],
) -> tuple[CrossRepoRef, str]:
    if isinstance(entry, ResolvedCrossRepoRef):
        return entry.ref, entry.resolved_sha
    raw = str(entry.get("raw") or "").strip()
    if raw:
        ref_obj = parse_cross_repo_ref(raw)
    else:
        ref_obj = CrossRepoRef(
            repo=str(entry["repo"]),
            ref=str(entry["ref"]),
            path=str(entry["path"]),
        )
    recorded_sha = str(entry.get("resolved_sha") or entry.get("sha") or "").strip()
    if not recorded_sha:
        raise WorkspaceError(
            "MISSING_RECORDED_SHA",
            f"Recorded cross-repo reference {ref_obj.raw!r} is missing 'resolved_sha'.",
        )
    return ref_obj, recorded_sha


def detect_cross_repo_drift(
    workspace: WorkspaceConfig | pathlib.Path | str,
    recorded_refs: Sequence[ResolvedCrossRepoRef | Mapping[str, Any]],
    *,
    receipt_lookup: Callable[..., Any] | None = None,
    remote: str = "origin",
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[DriftFinding]:
    """
    Re-resolve each recorded cross-repo ref against the current workspace and emit
    `DriftFinding(code="CROSS_REPO_REF_DRIFT", ...)` whenever `<repo>@<ref>` has
    moved to a different commit SHA (or can no longer be resolved).
    """
    ws = _ensure_workspace(
        workspace,
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    findings: list[DriftFinding] = []
    for entry in recorded_refs:
        ref_obj, recorded_sha = _unpack_recorded_ref(entry)
        try:
            current = resolve_cross_repo_ref(
                ws,
                ref_obj,
                materialize=False,
                receipt_lookup=receipt_lookup,
                remote=remote,
                xdg_config_home=xdg_config_home,
                xdg_data_home=xdg_data_home,
                env=env,
            )
        except WorkspaceError as exc:
            findings.append(
                DriftFinding(
                    code="CROSS_REPO_REF_DRIFT",
                    severity="error",
                    repo=ref_obj.repo,
                    ref=ref_obj.ref,
                    path=ref_obj.path,
                    raw=ref_obj.raw,
                    recorded_sha=recorded_sha,
                    current_sha="",
                    message=(
                        f"Cross-repo reference {ref_obj.raw} can no longer be resolved "
                        f"(recorded={recorded_sha[:12]}): {exc.message}"
                    ),
                )
            )
            continue

        if current.resolved_sha != recorded_sha:
            findings.append(
                DriftFinding(
                    code="CROSS_REPO_REF_DRIFT",
                    severity="error",
                    repo=ref_obj.repo,
                    ref=ref_obj.ref,
                    path=ref_obj.path,
                    raw=ref_obj.raw,
                    recorded_sha=recorded_sha,
                    current_sha=current.resolved_sha,
                    message=(
                        f"Cross-repo reference {ref_obj.raw} drifted from "
                        f"{recorded_sha[:12]} to {current.resolved_sha[:12]}."
                    ),
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Coordinated Multi-Repo PR Cross-Linking & Topological Merge Order
# ---------------------------------------------------------------------------


def _normalize_pr_task(item: Mapping[str, Any] | TaskSpec) -> dict[str, Any]:
    if isinstance(item, TaskSpec):
        return {
            "task_id": item.id,
            "title": item.title or item.id,
            "repo": item.repo or "",
            "depends_on": list(item.depends_on),
            "pr_number": item.pr_number,
            "pr_url": item.pr_url or "",
            "branch": f"task/{item.id.lower()}",
            "status": item.delivery_status or item.status.value,
        }
    task_id = str(item.get("id") or item.get("task_id") or "").strip()
    if not task_id:
        raise WorkspaceError("INVALID_PR_TASK", "Each task entry must include 'id' or 'task_id'.")
    raw_pr_num = item.get("pr_number")
    raw_deps = item.get("depends_on") or ()
    deps = [raw_deps] if isinstance(raw_deps, str) else [str(d).strip() for d in raw_deps if str(d).strip()]
    return {
        "task_id": task_id,
        "title": str(item.get("title") or task_id).strip(),
        "repo": str(item.get("repo") or "").strip(),
        "depends_on": deps,
        "pr_number": int(raw_pr_num) if raw_pr_num is not None else None,
        "pr_url": str(item.get("pr_url") or "").strip(),
        "branch": str(item.get("branch") or f"task/{task_id.lower()}").strip(),
        "status": str(item.get("delivery_status") or item.get("status") or "pr_open").strip(),
    }


def _format_pr_ref(entry: Mapping[str, Any]) -> str:
    pr_number = entry.get("pr_number")
    pr_url = str(entry.get("pr_url") or "").strip()
    if pr_number is not None and pr_url:
        return f"[#{pr_number}]({pr_url})"
    if pr_number is not None:
        return f"#{pr_number}"
    if pr_url:
        return pr_url
    return "(pending PR)"


def _format_order_token(entry: Mapping[str, Any], *, stealth: bool) -> str:
    repo = str(entry.get("repo") or "").strip()
    pr_number = entry.get("pr_number")
    label = repo or (str(entry["title"]) if stealth else str(entry["task_id"]))
    if pr_number is not None:
        return f"`{label}` (#{pr_number})"
    if not stealth and repo and entry.get("task_id"):
        return f"`{label}` ({entry['task_id']})"
    return f"`{label}`"


def build_coordinated_pr_links(
    tasks_with_prs: Sequence[Mapping[str, Any] | TaskSpec],
    *,
    stealth: bool = False,
) -> dict[str, Any]:
    """
    Compute topological merge order from `depends_on` across repositories and render
    clean Markdown cross-link blocks per PR.

    When `stealth=True`, omits all Agent Harness branding and internal harness metadata.
    """
    normalized: dict[str, dict[str, Any]] = {}
    for raw_item in tasks_with_prs:
        rec = _normalize_pr_task(raw_item)
        tid = rec["task_id"]
        if tid in normalized:
            raise WorkspaceError("DUPLICATE_TASK_ID", f"Duplicate task ID in PR set: {tid!r}")
        normalized[tid] = rec

    if not normalized:
        return {
            "stealth": bool(stealth),
            "merge_order": [],
            "merge_waves": [],
            "ordered_prs": [],
            "pr_blocks": {},
            "summary_markdown": "",
        }

    # Build in-set dependency graph (Kahn's algorithm with deterministic lexicographical waves).
    in_degree: dict[str, int] = {tid: 0 for tid in normalized}
    dependents: dict[str, list[str]] = {tid: [] for tid in normalized}
    in_set_deps: dict[str, list[str]] = {}

    for tid, rec in normalized.items():
        local_deps = sorted({d for d in rec["depends_on"] if d in normalized and d != tid})
        if tid in rec["depends_on"]:
            raise WorkspaceError("DEPENDENCY_CYCLE", f"Task {tid!r} cannot depend on itself.")
        in_set_deps[tid] = local_deps
        in_degree[tid] = len(local_deps)
        for dep in local_deps:
            dependents[dep].append(tid)

    merge_waves: list[list[str]] = []
    ready: list[str] = [tid for tid, deg in in_degree.items() if deg == 0]
    heapq.heapify(ready)

    visited_count = 0
    while ready:
        current_wave: list[str] = []
        while ready:
            current_wave.append(heapq.heappop(ready))
        merge_waves.append(current_wave)
        visited_count += len(current_wave)

        next_ready: list[str] = []
        for tid in current_wave:
            for child in dependents[tid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        for child in next_ready:
            heapq.heappush(ready, child)

    if visited_count != len(normalized):
        cycled = sorted(tid for tid, deg in in_degree.items() if deg > 0)
        raise WorkspaceError(
            "DEPENDENCY_CYCLE",
            f"Cyclic cross-repo PR dependencies detected among: {', '.join(cycled)}",
        )

    merge_order: list[str] = []
    ordered_prs: list[dict[str, Any]] = []
    step_num = 0
    for wave_idx, wave in enumerate(merge_waves, start=1):
        for tid in wave:
            step_num += 1
            rec = normalized[tid]
            merge_order.append(tid)
            ordered_prs.append(
                {
                    "step": step_num,
                    "wave": wave_idx,
                    "task_id": tid,
                    "repo": rec["repo"],
                    "title": rec["title"],
                    "pr_number": rec["pr_number"],
                    "pr_url": rec["pr_url"],
                    "branch": rec["branch"],
                    "depends_on": list(in_set_deps[tid]),
                    "status": rec["status"],
                }
            )

    order_by_id = {entry["task_id"]: entry for entry in ordered_prs}

    def _render_block(current_task_id: str | None) -> str:
        lines: list[str] = []
        if stealth:
            lines.append("### Related Pull Requests")
        else:
            lines.append("### Related Pull Requests (Coordinated Multi-Repo Delivery — Agent Harness)")
        lines.append("")

        wave_summaries: list[str] = []
        for wave in merge_waves:
            tokens = [_format_order_token(order_by_id[tid], stealth=stealth) for tid in wave]
            wave_summaries.append(" + ".join(tokens))
        lines.append(f"Recommended merge order: {' -> '.join(wave_summaries)}")
        lines.append("")

        if stealth:
            lines.append("| Order | Repository | Pull Request | Summary | Depends On |")
            lines.append("| :---: | :--- | :--- | :--- | :--- |")
        else:
            lines.append("| Order | Repository | Task | Pull Request | Summary | Depends On |")
            lines.append("| :---: | :--- | :--- | :--- | :--- | :--- |")

        for entry in ordered_prs:
            is_self = current_task_id is not None and entry["task_id"] == current_task_id
            pr_ref = _format_pr_ref(entry)
            if is_self:
                pr_ref = f"{pr_ref} **(this PR)**"
            repo_label = f"`{entry['repo']}`" if entry["repo"] else "—"
            if entry["depends_on"]:
                if stealth:
                    dep_labels = [
                        _format_order_token(order_by_id[d], stealth=True)
                        for d in entry["depends_on"]
                    ]
                else:
                    dep_labels = [
                        f"`{d}` ({_format_pr_ref(order_by_id[d])})"
                        for d in entry["depends_on"]
                    ]
                deps_text = ", ".join(dep_labels)
            else:
                deps_text = "—"

            if stealth:
                lines.append(
                    f"| {entry['step']} | {repo_label} | {pr_ref} | {entry['title']} | {deps_text} |"
                )
            else:
                lines.append(
                    f"| {entry['step']} | {repo_label} | `{entry['task_id']}` | {pr_ref} | "
                    f"{entry['title']} | {deps_text} |"
                )

        return "\n".join(lines) + "\n"

    pr_blocks = {tid: _render_block(tid) for tid in merge_order}
    summary_markdown = _render_block(None)

    return {
        "stealth": bool(stealth),
        "merge_order": merge_order,
        "merge_waves": merge_waves,
        "ordered_prs": ordered_prs,
        "pr_blocks": pr_blocks,
        "summary_markdown": summary_markdown,
    }
