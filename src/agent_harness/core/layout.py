"""
Project Storage Layout, XDG ProjectResolver, 5 Storage Profiles,
`.git/info/exclude` Stealth Management, and Reversible Storage Migration.

Storage Profiles:
  1. `in-repo-tracked`   — Everything tracked in repo (`.harness/`, `docs/`, `docs/tasks/`).
  2. `in-repo-hidden`    — Everything under `.harness/` (`.harness/docs`, `.harness/tasks`), leaving `docs/` untouched.
  3. `in-repo-untracked` — Everything inside `.harness/` + `.worktrees/`, excluded locally via `.git/info/exclude` (0 files in `git status`, `.gitignore` untouched).
  4. `external-docs`     — Lightweight `.harness/config.json` in repo; docs & tasks live in an external directory.
  5. `external-home`     — Full stealth: 100% outside the repository (`$XDG_DATA_HOME/agent-harness/projects/<slug>` or custom target dir), registered in `$XDG_CONFIG_HOME/agent-harness/projects.json`.

Zero external dependencies — Python 3.10+ stdlib and Git only.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from .glob_match import atomic_write_bytes, atomic_write_json, atomic_write_text, normalize_pattern
from .ports import HarnessError

STORAGE_PROFILES: tuple[str, ...] = (
    "in-repo-tracked",
    "in-repo-hidden",
    "in-repo-untracked",
    "external-docs",
    "external-home",
)
STEALTH_PROFILES: tuple[str, ...] = ("in-repo-untracked", "external-home")
TRAILER_MODES: tuple[str, ...] = ("commit", "git-notes", "external-ledger")
LEASE_SYNC_MODES: tuple[str, ...] = ("remote", "local-only")
ENFORCEMENT_MODES: tuple[str, ...] = ("advisory", "scoped", "strict")
CONFIG_SCHEMA_VERSION = 2

PROJECTS_REGISTRY_FILENAME = "projects.json"
PROJECTS_REGISTRY_SCHEMA_VERSION = 1

EXCLUDE_BLOCK_START = "# >>> agent-harness (managed) >>>"
EXCLUDE_BLOCK_END = "# <<< agent-harness <<<"
UNTRACKED_DEFAULT_EXCLUDES: tuple[str, ...] = (
    ".harness/",
    ".worktrees/",
    "CLAUDE.local.md",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _utcnow_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_git(cwd: pathlib.Path | str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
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


def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# XDG Paths & Repository Canonicalization
# ---------------------------------------------------------------------------


def get_xdg_config_home(
    xdg_config_home: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Resolve XDG config home directory (defaults to `~/.config`)."""
    if xdg_config_home is not None:
        return pathlib.Path(xdg_config_home).expanduser().resolve()
    source_env = os.environ if env is None else env
    raw = source_env.get("XDG_CONFIG_HOME", "").strip()
    if raw:
        return pathlib.Path(raw).expanduser().resolve()
    return (pathlib.Path.home() / ".config").resolve()


def get_xdg_data_home(
    xdg_data_home: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Resolve XDG data home directory (defaults to `~/.local/share`)."""
    if xdg_data_home is not None:
        return pathlib.Path(xdg_data_home).expanduser().resolve()
    source_env = os.environ if env is None else env
    raw = source_env.get("XDG_DATA_HOME", "").strip()
    if raw:
        return pathlib.Path(raw).expanduser().resolve()
    return (pathlib.Path.home() / ".local" / "share").resolve()


def projects_registry_path(
    xdg_config_home: pathlib.Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Return `<xdg_config_home>/agent-harness/projects.json`."""
    return get_xdg_config_home(xdg_config_home, env=env) / "agent-harness" / PROJECTS_REGISTRY_FILENAME


def slugify_project_name(name: str) -> str:
    """Convert an arbitrary project name into a filesystem-safe lowercase slug."""
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "project"


def default_external_home_dir(
    repo_root: pathlib.Path | str,
    *,
    project_name: str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Return default external harness home `<xdg_data>/agent-harness/projects/<slug>`."""
    repo = pathlib.Path(repo_root).expanduser().resolve()
    slug = slugify_project_name(project_name or repo.name or "project")
    return get_xdg_data_home(xdg_data_home, env=env) / "agent-harness" / "projects" / slug


def git_common_dir_for(path: pathlib.Path | str) -> pathlib.Path | None:
    """Return the resolved `<git-common-dir>` for `path`, or None if outside a Git repo."""
    target = pathlib.Path(path).expanduser()
    if target.is_file():
        target = target.parent
    if not target.exists():
        return None
    target = target.resolve()
    res = _run_git(target, "rev-parse", "--git-common-dir")
    if res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    common = pathlib.Path(raw)
    if not common.is_absolute():
        common = target / common
    return common.resolve()


def canonical_repo_root(path: pathlib.Path | str) -> pathlib.Path:
    """
    Canonicalize `path` to the primary Git checkout root via `git rev-parse --git-common-dir`.

    Works consistently from subdirectories AND linked worktrees (including external worktrees
    outside the repository tree). Falls back to the resolved directory when not in a Git repo.
    """
    target = pathlib.Path(path).expanduser()
    if target.is_file():
        target = target.parent
    if not target.exists():
        return target.resolve()
    target = target.resolve()
    common = git_common_dir_for(target)
    if common is None:
        return target
    is_bare = _run_git(target, "rev-parse", "--is-bare-repository")
    if is_bare.returncode == 0 and is_bare.stdout.strip() == "true":
        return common
    if common.name == ".git":
        return common.parent.resolve()
    top = _run_git(target, "rev-parse", "--show-toplevel")
    if top.returncode == 0 and top.stdout.strip():
        return pathlib.Path(top.stdout.strip()).resolve()
    return target


def normalize_remote_url(url: str) -> str:
    """Normalize a Git remote URL for deterministic fingerprinting."""
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned


def compute_remote_fingerprint(repo_root: pathlib.Path | str) -> str:
    """
    Compute a stable repository fingerprint:
      1. SHA-256 hex digest of the normalized `origin` remote URL, if configured.
      2. Fallback to the first root commit SHA (`git rev-list --max-parents=0 HEAD`).
      3. Empty string if neither exists (e.g., unborn repo without remote or non-Git dir).
    """
    repo = canonical_repo_root(repo_root)
    if not repo.is_dir():
        return ""
    origin = _run_git(repo, "remote", "get-url", "origin")
    if origin.returncode == 0 and origin.stdout.strip():
        normalized = normalize_remote_url(origin.stdout.strip())
        if normalized:
            return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    roots = _run_git(repo, "rev-list", "--max-parents=0", "--reverse", "HEAD")
    if roots.returncode == 0:
        lines = [line.strip() for line in roots.stdout.splitlines() if line.strip()]
        if lines:
            return lines[0]
    return ""


# ---------------------------------------------------------------------------
# ProjectLayout & Canonical Config v2 Builders
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProjectLayout:
    """Resolved, immutable storage layout for an agent-harness project."""

    repo_root: pathlib.Path
    profile: str
    project_name: str
    harness_home: pathlib.Path
    config_path: pathlib.Path
    docs_dir: pathlib.Path
    tasks_dir: pathlib.Path
    worktrees_dir: pathlib.Path
    state_dir: pathlib.Path
    trailers: str
    lease_sync: str
    config: Mapping[str, Any]

    def __post_init__(self) -> None:
        if self.profile not in STORAGE_PROFILES:
            raise ValueError(f"Unsupported storage profile: {self.profile!r}")
        if self.trailers not in TRAILER_MODES:
            raise ValueError(f"Unsupported trailer mode: {self.trailers!r}")
        if self.lease_sync not in LEASE_SYNC_MODES:
            raise ValueError(f"Unsupported lease_sync mode: {self.lease_sync!r}")
        object.__setattr__(self, "repo_root", pathlib.Path(self.repo_root).resolve())
        object.__setattr__(self, "harness_home", pathlib.Path(self.harness_home).resolve())
        object.__setattr__(self, "config_path", pathlib.Path(self.config_path).resolve())
        object.__setattr__(self, "docs_dir", pathlib.Path(self.docs_dir).resolve())
        object.__setattr__(self, "tasks_dir", pathlib.Path(self.tasks_dir).resolve())
        object.__setattr__(self, "worktrees_dir", pathlib.Path(self.worktrees_dir).resolve())
        object.__setattr__(self, "state_dir", pathlib.Path(self.state_dir).resolve())
        object.__setattr__(self, "config", _freeze_mapping(self.config))

    @property
    def is_stealth(self) -> bool:
        """True when the profile leaves zero tracked or untracked files in `git status`."""
        return self.profile in STEALTH_PROFILES

    @property
    def external_ledger_path(self) -> pathlib.Path:
        return self.state_dir / "ledger.jsonl"

    @property
    def governance_path(self) -> pathlib.Path:
        return self.harness_home / "governance.json"

    @property
    def workflows_dir(self) -> pathlib.Path:
        return self.harness_home / "workflows"

    @property
    def enforcement(self) -> str:
        gov = self.config.get("governance")
        if isinstance(gov, Mapping):
            mode = str(gov.get("enforcement", "strict")).strip().lower()
            if mode in ENFORCEMENT_MODES:
                return mode
        return "strict"

    def template_vars(self) -> dict[str, str]:
        """Logical path template variables used across workflows, prompts, and docs."""
        return {
            "{{repo_root}}": str(self.repo_root),
            "{{harness_home}}": str(self.harness_home),
            "{{docs_dir}}": str(self.docs_dir),
            "{{tasks_dir}}": str(self.tasks_dir),
            "{{worktrees_dir}}": str(self.worktrees_dir),
            "{{state_dir}}": str(self.state_dir),
        }

    def render_template(self, text: str) -> str:
        """Substitute logical layout path variables in `text`."""
        rendered = text
        for token, value in self.template_vars().items():
            rendered = rendered.replace(token, value)
        return rendered

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": str(self.repo_root),
            "profile": self.profile,
            "project_name": self.project_name,
            "is_stealth": self.is_stealth,
            "harness_home": str(self.harness_home),
            "config_path": str(self.config_path),
            "docs_dir": str(self.docs_dir),
            "tasks_dir": str(self.tasks_dir),
            "worktrees_dir": str(self.worktrees_dir),
            "state_dir": str(self.state_dir),
            "external_ledger_path": str(self.external_ledger_path),
            "governance_path": str(self.governance_path),
            "trailers": self.trailers,
            "lease_sync": self.lease_sync,
            "enforcement": self.enforcement,
            "template_vars": self.template_vars(),
            "config": _unfreeze_value(self.config),
        }


def default_config_for_profile(
    repo_root: pathlib.Path | str,
    profile: str,
    *,
    project_name: str | None = None,
    target_dir: pathlib.Path | str | None = None,
    docs_dir: pathlib.Path | str | None = None,
    protected_branch: str = "main",
    enforcement: str = "strict",
    audit_since: str | None = None,
    guarded_paths: Sequence[str] | None = None,
    respect_existing_hooks: bool = True,
    xdg_data_home: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Build a canonical v2 `config.json` dictionary for the requested storage profile."""
    if profile not in STORAGE_PROFILES:
        raise ValueError(f"Unsupported storage profile: {profile!r} (expected one of {STORAGE_PROFILES})")
    if enforcement not in ENFORCEMENT_MODES:
        raise ValueError(f"Unsupported enforcement mode: {enforcement!r} (expected one of {ENFORCEMENT_MODES})")

    repo = canonical_repo_root(repo_root)
    name = (project_name or repo.name or "project").strip()

    if profile == "in-repo-tracked":
        harness_home = ".harness"
        resolved_docs = str(docs_dir) if docs_dir is not None else "docs"
        tasks_dir = str(pathlib.Path(resolved_docs) / "tasks") if docs_dir is not None else "docs/tasks"
        worktrees_dir = ".worktrees"
        trailers = "commit"
        lease_sync = "remote"
    elif profile == "in-repo-hidden":
        harness_home = ".harness"
        resolved_docs = str(docs_dir) if docs_dir is not None else ".harness/docs"
        tasks_dir = ".harness/tasks"
        worktrees_dir = ".worktrees"
        trailers = "commit"
        lease_sync = "remote"
    elif profile == "in-repo-untracked":
        harness_home = ".harness"
        resolved_docs = str(docs_dir) if docs_dir is not None else ".harness/docs"
        tasks_dir = ".harness/tasks"
        worktrees_dir = ".worktrees"
        trailers = "external-ledger"
        lease_sync = "local-only"
    elif profile == "external-docs":
        if docs_dir is not None:
            ext_docs = pathlib.Path(docs_dir).expanduser().resolve()
        elif target_dir is not None:
            ext_docs = pathlib.Path(target_dir).expanduser().resolve()
        else:
            ext_docs = default_external_home_dir(repo, project_name=name, xdg_data_home=xdg_data_home) / "docs"
        harness_home = ".harness"
        resolved_docs = str(ext_docs)
        tasks_dir = str(ext_docs / "tasks")
        worktrees_dir = ".worktrees"
        trailers = "commit"
        lease_sync = "remote"
    else:  # external-home
        ext_home = (
            pathlib.Path(target_dir).expanduser().resolve()
            if target_dir is not None
            else default_external_home_dir(repo, project_name=name, xdg_data_home=xdg_data_home)
        )
        ext_docs = pathlib.Path(docs_dir).expanduser().resolve() if docs_dir is not None else ext_home / "docs"
        harness_home = str(ext_home)
        resolved_docs = str(ext_docs)
        tasks_dir = str(ext_home / "tasks")
        worktrees_dir = str(ext_home / "worktrees")
        trailers = "external-ledger"
        lease_sync = "local-only"

    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "project_name": name,
        "storage": {
            "profile": profile,
            "harness_home": harness_home,
            "docs_dir": resolved_docs,
            "tasks_dir": tasks_dir,
            "worktrees_dir": worktrees_dir,
            "trailers": trailers,
            "lease_sync": lease_sync,
        },
        "governance": {
            "protected_branch": protected_branch,
            "enforcement": enforcement,
            "audit_since": audit_since,
            "guarded_paths": list(guarded_paths) if guarded_paths is not None else ["src/**"],
            "respect_existing_hooks": bool(respect_existing_hooks),
        },
        "budget_profile": "balanced",
        "human_approval": {
            "mode": "chat_or_cli",
        },
        "default_workflow": "feature",
    }


def _resolve_path(raw: str | pathlib.Path, *, base: pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(str(raw)).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (base / p).resolve()


def layout_from_config(
    repo_root: pathlib.Path | str,
    config: Mapping[str, Any],
    *,
    config_path: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
) -> ProjectLayout:
    """Build a `ProjectLayout` from a parsed `config.json` dictionary."""
    repo = canonical_repo_root(repo_root)
    storage = config.get("storage")
    if not isinstance(storage, Mapping):
        raise ValueError("Invalid config.json: missing 'storage' object")

    profile = str(storage.get("profile", "in-repo-tracked")).strip()
    if profile not in STORAGE_PROFILES:
        raise ValueError(f"Unsupported storage profile in config: {profile!r}")

    project_name = str(config.get("project_name") or repo.name or "project").strip()
    defaults = default_config_for_profile(
        repo,
        profile,
        project_name=project_name,
        xdg_data_home=xdg_data_home,
    )["storage"]

    raw_home = storage.get("harness_home") or defaults["harness_home"]
    harness_home = _resolve_path(raw_home, base=repo)
    rel_base = harness_home if profile == "external-home" else repo

    resolved_config_path = (
        pathlib.Path(config_path).expanduser().resolve()
        if config_path is not None
        else harness_home / "config.json"
    )
    docs_dir = _resolve_path(storage.get("docs_dir") or defaults["docs_dir"], base=rel_base)
    tasks_dir = _resolve_path(storage.get("tasks_dir") or defaults["tasks_dir"], base=rel_base)
    worktrees_dir = _resolve_path(storage.get("worktrees_dir") or defaults["worktrees_dir"], base=rel_base)

    source_env = os.environ if env is None else env
    env_state_dir = source_env.get("HARNESS_STATE_DIR", "").strip()
    if env_state_dir:
        state_dir = pathlib.Path(env_state_dir).expanduser().resolve()
    elif storage.get("state_dir"):
        state_dir = _resolve_path(storage["state_dir"], base=rel_base)
    elif profile in STEALTH_PROFILES:
        state_dir = (harness_home / "state").resolve()
    else:
        common = git_common_dir_for(repo)
        state_dir = ((common / "harness") if common is not None else (harness_home / "state")).resolve()

    trailers = str(storage.get("trailers") or defaults["trailers"]).strip()
    lease_sync = str(storage.get("lease_sync") or defaults["lease_sync"]).strip()

    return ProjectLayout(
        repo_root=repo,
        profile=profile,
        project_name=project_name,
        harness_home=harness_home,
        config_path=resolved_config_path,
        docs_dir=docs_dir,
        tasks_dir=tasks_dir,
        worktrees_dir=worktrees_dir,
        state_dir=state_dir,
        trailers=trailers,
        lease_sync=lease_sync,
        config=config,
    )


def _read_json_file(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# XDG Registry & ProjectResolver
# ---------------------------------------------------------------------------


class ProjectResolver:
    """
    Resolves `ProjectLayout` for any repository path, subdirectory, or worktree.

    Resolution order:
      1. Canonicalize `repo_root` via `git rev-parse --git-common-dir`.
      2. Check `<repo_root>/.harness/config.json`.
      3. Check XDG `projects.json` by exact `repo_root`.
      4. Fallback: check XDG `projects.json` by `remote_fingerprint` (moved repos).
      5. Legacy v1 fallback: `.harness/governance.json`, `.harness/tasks.json`, or `docs/tasks/`.
      6. Return `None` if unconfigured.
    """

    def __init__(
        self,
        *,
        xdg_config_home: pathlib.Path | str | None = None,
        xdg_data_home: pathlib.Path | str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = env
        self.xdg_config_home = get_xdg_config_home(xdg_config_home, env=env)
        self.xdg_data_home = get_xdg_data_home(xdg_data_home, env=env)

    @property
    def registry_path(self) -> pathlib.Path:
        return self.xdg_config_home / "agent-harness" / PROJECTS_REGISTRY_FILENAME

    def _load_registry(self) -> dict[str, Any]:
        data = _read_json_file(self.registry_path)
        if data is None or not isinstance(data.get("projects"), list):
            return {"schema_version": PROJECTS_REGISTRY_SCHEMA_VERSION, "projects": []}
        return {
            "schema_version": int(data.get("schema_version", PROJECTS_REGISTRY_SCHEMA_VERSION)),
            "projects": [dict(p) for p in data["projects"] if isinstance(p, Mapping)],
        }

    def _save_registry(self, registry: Mapping[str, Any]) -> None:
        atomic_write_json(self.registry_path, dict(registry))

    def list_projects(self) -> list[dict[str, Any]]:
        """Return all project entries registered in XDG `projects.json`."""
        return list(self._load_registry()["projects"])

    def register_project(
        self,
        repo_root: pathlib.Path | str,
        *,
        harness_home: pathlib.Path | str,
        profile: str = "external-home",
        project_name: str | None = None,
        remote_fingerprint: str | None = None,
        config_path: pathlib.Path | str | None = None,
    ) -> dict[str, Any]:
        """Register or update a repository entry in XDG `projects.json`."""
        if profile not in STORAGE_PROFILES:
            raise ValueError(f"Unsupported storage profile: {profile!r}")
        repo = canonical_repo_root(repo_root)
        home = pathlib.Path(harness_home).expanduser().resolve()
        cfg_path = pathlib.Path(config_path).expanduser().resolve() if config_path else (home / "config.json")
        fp = remote_fingerprint if remote_fingerprint is not None else compute_remote_fingerprint(repo)
        now = _utcnow_iso()

        registry = self._load_registry()
        projects: list[dict[str, Any]] = registry["projects"]
        repo_str = str(repo)

        existing_idx: int | None = None
        for idx, item in enumerate(projects):
            if str(item.get("repo_root", "")) == repo_str:
                existing_idx = idx
                break
        if existing_idx is None and fp:
            for idx, item in enumerate(projects):
                if item.get("remote_fingerprint") == fp:
                    old_root = pathlib.Path(str(item.get("repo_root", "")))
                    if not old_root.exists():
                        existing_idx = idx
                        break

        registered_at = (
            str(projects[existing_idx].get("registered_at", now))
            if existing_idx is not None
            else now
        )
        entry: dict[str, Any] = {
            "project_name": (project_name or repo.name or "project").strip(),
            "repo_root": repo_str,
            "remote_fingerprint": fp,
            "profile": profile,
            "harness_home": str(home),
            "config_path": str(cfg_path),
            "registered_at": registered_at,
            "updated_at": now,
        }
        if existing_idx is not None:
            projects[existing_idx] = entry
        else:
            projects.append(entry)

        self._save_registry(registry)
        return entry

    def unregister_project(self, repo_root: pathlib.Path | str) -> bool:
        """Remove a repository entry from XDG `projects.json`."""
        raw_resolved = str(pathlib.Path(repo_root).expanduser().resolve())
        canon = str(canonical_repo_root(repo_root))
        registry = self._load_registry()
        before = len(registry["projects"])
        registry["projects"] = [
            p for p in registry["projects"]
            if str(p.get("repo_root", "")) not in (raw_resolved, canon)
        ]
        if len(registry["projects"]) == before:
            return False
        self._save_registry(registry)
        return True

    def _layout_from_registry_entry(
        self,
        repo_root: pathlib.Path,
        entry: Mapping[str, Any],
    ) -> ProjectLayout:
        profile = str(entry.get("profile", "external-home"))
        home = pathlib.Path(str(entry["harness_home"])).expanduser().resolve()
        cfg_path = (
            pathlib.Path(str(entry["config_path"])).expanduser().resolve()
            if entry.get("config_path")
            else home / "config.json"
        )
        cfg = _read_json_file(cfg_path)
        if cfg is None:
            cfg = default_config_for_profile(
                repo_root,
                profile,
                project_name=str(entry.get("project_name") or repo_root.name),
                target_dir=home if profile == "external-home" else None,
                xdg_data_home=self.xdg_data_home,
            )
        return layout_from_config(
            repo_root,
            cfg,
            config_path=cfg_path,
            env=self._env,
            xdg_data_home=self.xdg_data_home,
        )

    def _legacy_v1_layout(self, repo_root: pathlib.Path) -> ProjectLayout | None:
        harness_dir = repo_root / ".harness"
        gov_path = harness_dir / "governance.json"
        tasks_json = harness_dir / "tasks.json"
        docs_tasks = repo_root / "docs" / "tasks"
        if not (gov_path.is_file() or tasks_json.is_file() or docs_tasks.is_dir()):
            return None

        gov_data = _read_json_file(gov_path) or {}
        cfg = default_config_for_profile(
            repo_root,
            "in-repo-tracked",
            protected_branch=str(gov_data.get("protected_branch", "main")),
            enforcement=str(gov_data.get("enforcement", "strict"))
            if str(gov_data.get("enforcement", "strict")) in ENFORCEMENT_MODES
            else "strict",
            audit_since=gov_data.get("audit_since"),
            guarded_paths=gov_data.get("guarded_paths"),
            xdg_data_home=self.xdg_data_home,
        )
        return layout_from_config(
            repo_root,
            cfg,
            config_path=harness_dir / "config.json",
            env=self._env,
            xdg_data_home=self.xdg_data_home,
        )

    def resolve(self, path: pathlib.Path | str = ".") -> ProjectLayout | None:
        """Resolve the active `ProjectLayout` for `path`, or return None if unconfigured."""
        repo = canonical_repo_root(path)

        # 1. Explicit in-repo config.json takes highest precedence.
        in_repo_cfg_path = repo / ".harness" / "config.json"
        in_repo_cfg = _read_json_file(in_repo_cfg_path)
        if in_repo_cfg is not None:
            return layout_from_config(
                repo,
                in_repo_cfg,
                config_path=in_repo_cfg_path,
                env=self._env,
                xdg_data_home=self.xdg_data_home,
            )

        # 2. XDG projects.json exact repo_root match.
        projects = self.list_projects()
        repo_str = str(repo)
        for entry in projects:
            if str(entry.get("repo_root", "")) == repo_str:
                return self._layout_from_registry_entry(repo, entry)

        # 3. XDG projects.json remote_fingerprint fallback (moved repositories).
        fp = compute_remote_fingerprint(repo)
        if fp:
            for entry in projects:
                if entry.get("remote_fingerprint") == fp:
                    return self._layout_from_registry_entry(repo, entry)

        # 4. Legacy v1 in-repo fallback.
        return self._legacy_v1_layout(repo)


def register_project(
    repo_root: pathlib.Path | str,
    *,
    harness_home: pathlib.Path | str,
    profile: str = "external-home",
    project_name: str | None = None,
    remote_fingerprint: str | None = None,
    config_path: pathlib.Path | str | None = None,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    return ProjectResolver(
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    ).register_project(
        repo_root,
        harness_home=harness_home,
        profile=profile,
        project_name=project_name,
        remote_fingerprint=remote_fingerprint,
        config_path=config_path,
    )


def unregister_project(
    repo_root: pathlib.Path | str,
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    return ProjectResolver(
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    ).unregister_project(repo_root)


def list_projects(
    *,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    return ProjectResolver(
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    ).list_projects()


# ---------------------------------------------------------------------------
# `.git/info/exclude` Managed Block (Never Touches `.gitignore`)
# ---------------------------------------------------------------------------


def git_info_exclude_path(repo_root: pathlib.Path | str) -> pathlib.Path:
    """Return `<git-common-dir>/info/exclude` for a Git repository."""
    common = git_common_dir_for(repo_root)
    if common is None:
        raise HarnessError(f"Not a Git repository: {repo_root}")
    return common / "info" / "exclude"


def _strip_managed_block(text: str) -> tuple[str, bool]:
    lines = text.splitlines()
    out: list[str] = []
    in_block = False
    found = False
    for line in lines:
        stripped = line.strip()
        if stripped == EXCLUDE_BLOCK_START:
            in_block = True
            found = True
            continue
        if in_block:
            if stripped == EXCLUDE_BLOCK_END:
                in_block = False
            continue
        out.append(line)
    # Trim trailing blank lines introduced solely around the removed block.
    while out and not out[-1].strip():
        out.pop()
    result = ("\n".join(out) + "\n") if out else ""
    return result, found


def read_managed_git_excludes(repo_root: pathlib.Path | str) -> list[str]:
    """Return the entries currently inside the agent-harness managed block of `.git/info/exclude`."""
    exclude_path = git_info_exclude_path(repo_root)
    if not exclude_path.is_file():
        return []
    entries: list[str] = []
    in_block = False
    for line in exclude_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped == EXCLUDE_BLOCK_START:
            in_block = True
            continue
        if in_block:
            if stripped == EXCLUDE_BLOCK_END:
                break
            if stripped and not stripped.startswith("#"):
                entries.append(stripped)
    return entries


def ensure_git_info_exclude(
    repo_root: pathlib.Path | str,
    entries: Sequence[str] = UNTRACKED_DEFAULT_EXCLUDES,
) -> pathlib.Path:
    """
    Idempotently write the agent-harness managed ignore block inside `<git-common-dir>/info/exclude`.

    Preserves all existing user rules and NEVER touches `.gitignore`.
    """
    exclude_path = git_info_exclude_path(repo_root)
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    base_text, _ = _strip_managed_block(existing)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in entries:
        item = raw.strip()
        if item and item not in seen:
            seen.add(item)
            deduped.append(item)

    block_lines = [EXCLUDE_BLOCK_START, *deduped, EXCLUDE_BLOCK_END]
    block = "\n".join(block_lines) + "\n"
    if base_text:
        new_text = base_text.rstrip("\n") + "\n\n" + block
    else:
        new_text = block
    atomic_write_text(exclude_path, new_text)
    return exclude_path


def remove_git_info_exclude(repo_root: pathlib.Path | str) -> bool:
    """Remove the agent-harness managed block from `<git-common-dir>/info/exclude`."""
    exclude_path = git_info_exclude_path(repo_root)
    if not exclude_path.is_file():
        return False
    existing = exclude_path.read_text(encoding="utf-8")
    cleaned, found = _strip_managed_block(existing)
    if not found:
        return False
    atomic_write_text(exclude_path, cleaned)
    return True


# ---------------------------------------------------------------------------
# Reversible Storage Profile Migration (`migrate_storage`)
# ---------------------------------------------------------------------------


def _is_subpath(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _git_tracked_files(repo_root: pathlib.Path) -> set[str]:
    res = _run_git(repo_root, "ls-files", "-z")
    if res.returncode != 0:
        return set()
    return {normalize_pattern(p) for p in res.stdout.split("\0") if p}


def _git_status_porcelain(repo_root: pathlib.Path) -> list[str]:
    res = _run_git(repo_root, "status", "--porcelain")
    if res.returncode != 0:
        return []
    return [line for line in res.stdout.splitlines() if line.strip()]


def _collect_dir_copies(
    src_dir: pathlib.Path,
    dst_dir: pathlib.Path,
    *,
    skip_dirs: Sequence[pathlib.Path] = (),
) -> list[tuple[pathlib.Path, pathlib.Path]]:
    if not src_dir.is_dir() or src_dir.resolve() == dst_dir.resolve():
        return []
    resolved_skips = [p.resolve() for p in skip_dirs]
    pairs: list[tuple[pathlib.Path, pathlib.Path]] = []
    for root, dirs, files in os.walk(src_dir):
        root_path = pathlib.Path(root).resolve()
        dirs[:] = sorted(
            d for d in dirs
            if not any((root_path / d).resolve() == sk or _is_subpath(root_path / d, sk) for sk in resolved_skips)
        )
        for fname in sorted(files):
            src_file = (root_path / fname).resolve()
            if any(_is_subpath(src_file, sk) for sk in resolved_skips):
                continue
            rel = src_file.relative_to(src_dir.resolve())
            dst_file = (dst_dir / rel).resolve()
            if src_file != dst_file:
                pairs.append((src_file, dst_file))
    return pairs


def _prune_empty_dirs(start_dirs: Sequence[pathlib.Path], *, stop_at: pathlib.Path, protected: set[pathlib.Path]) -> None:
    stop_resolved = stop_at.resolve()
    candidates = sorted(
        {d.resolve() for d in start_dirs},
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for directory in candidates:
        cur = directory
        while cur != stop_resolved and _is_subpath(cur, stop_resolved):
            if cur in protected:
                break
            try:
                if cur.is_dir() and not any(cur.iterdir()):
                    cur.rmdir()
                else:
                    break
            except OSError:
                break
            cur = cur.parent


def migrate_storage(
    repo_root: pathlib.Path | str,
    target_profile: str,
    *,
    target_dir: pathlib.Path | str | None = None,
    docs_dir: pathlib.Path | str | None = None,
    include_docs: bool = True,
    dry_run: bool = False,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """
    Atomically migrate a project between any of the 5 storage profiles.

    Supports `dry_run=True` to preview the exact plan without mutating disk.
    Verifies SHA-256 copy integrity for every migrated file, updates `config.json`,
    updates XDG `projects.json`, manages `.git/info/exclude`, adjusts `trailers` and
    `lease_sync` defaults, and reports any previously tracked Git files when migrating
    into stealth/untracked profiles.
    """
    if target_profile not in STORAGE_PROFILES:
        raise ValueError(f"Unsupported storage profile: {target_profile!r}")

    repo = canonical_repo_root(repo_root)
    resolver = ProjectResolver(
        xdg_config_home=xdg_config_home,
        xdg_data_home=xdg_data_home,
        env=env,
    )
    current = resolver.resolve(repo)
    if current is None:
        raise HarnessError(f"No agent-harness configuration found for repository: {repo}")

    prev_gov = dict(current.config.get("governance") or {})
    target_config = default_config_for_profile(
        repo,
        target_profile,
        project_name=current.project_name,
        target_dir=target_dir,
        docs_dir=docs_dir,
        protected_branch=str(prev_gov.get("protected_branch", "main")),
        enforcement=str(prev_gov.get("enforcement", "strict"))
        if str(prev_gov.get("enforcement", "strict")) in ENFORCEMENT_MODES
        else "strict",
        audit_since=prev_gov.get("audit_since"),
        guarded_paths=prev_gov.get("guarded_paths"),
        respect_existing_hooks=bool(prev_gov.get("respect_existing_hooks", True)),
        xdg_data_home=resolver.xdg_data_home,
    )
    # Preserve non-storage user preferences from existing config.
    for key in ("budget_profile", "human_approval", "default_workflow"):
        if key in current.config:
            target_config[key] = _unfreeze_value(current.config[key])

    target_layout = layout_from_config(
        repo,
        target_config,
        env=env,
        xdg_data_home=resolver.xdg_data_home,
    )

    # Plan file copies: governance, workflows, WORKFLOW.md, local/capabilities, tasks, optional docs, ledger.
    copy_pairs: list[tuple[pathlib.Path, pathlib.Path]] = []
    seen_dsts: set[pathlib.Path] = set()

    def _add_copy(src: pathlib.Path, dst: pathlib.Path) -> None:
        s, d = src.resolve(), dst.resolve()
        if s.is_file() and s != d and d not in seen_dsts:
            copy_pairs.append((s, d))
            seen_dsts.add(d)

    for fname in ("governance.json", "WORKFLOW.md", "local.json", "capabilities.json"):
        _add_copy(current.harness_home / fname, target_layout.harness_home / fname)

    for src, dst in _collect_dir_copies(current.workflows_dir, target_layout.workflows_dir):
        _add_copy(src, dst)

    for src, dst in _collect_dir_copies(current.tasks_dir, target_layout.tasks_dir):
        _add_copy(src, dst)

    if include_docs:
        skip_for_docs: list[pathlib.Path] = [current.tasks_dir]
        if _is_subpath(current.worktrees_dir, current.docs_dir):
            skip_for_docs.append(current.worktrees_dir)
        for src, dst in _collect_dir_copies(
            current.docs_dir,
            target_layout.docs_dir,
            skip_dirs=skip_for_docs,
        ):
            _add_copy(src, dst)

    if current.external_ledger_path.is_file():
        _add_copy(current.external_ledger_path, target_layout.external_ledger_path)

    # Inspect Git tracked status to detect previously tracked files and safe untracked cleanups.
    tracked_files = _git_tracked_files(repo)

    def _repo_rel(path: pathlib.Path) -> str | None:
        try:
            return normalize_pattern(str(path.resolve().relative_to(repo)))
        except ValueError:
            return None

    previously_tracked: list[str] = []
    if target_layout.is_stealth:
        check_roots: list[pathlib.Path] = [repo / ".harness"]
        if _is_subpath(current.tasks_dir, repo):
            check_roots.append(current.tasks_dir)
        if include_docs and _is_subpath(current.docs_dir, repo) and current.docs_dir != repo:
            check_roots.append(current.docs_dir)
        for tracked_rel in sorted(tracked_files):
            full = (repo / tracked_rel).resolve()
            if any(_is_subpath(full, root) for root in check_roots):
                previously_tracked.append(tracked_rel)

    # Determine safe removals of old UNTRACKED in-repo files that moved elsewhere.
    target_protected_files = {d.resolve() for _, d in copy_pairs} | {target_layout.config_path.resolve()}
    target_protected_dirs = {
        target_layout.harness_home.resolve(),
        target_layout.docs_dir.resolve(),
        target_layout.tasks_dir.resolve(),
        target_layout.state_dir.resolve(),
        target_layout.workflows_dir.resolve(),
    }

    untracked_removals: list[pathlib.Path] = []
    # Only clean up old untracked files inside the repository so we never destroy external backups.
    for src, dst in copy_pairs:
        rel = _repo_rel(src)
        if rel is None or rel in tracked_files:
            continue
        if src.resolve() in target_protected_files:
            continue
        untracked_removals.append(src.resolve())

    if current.config_path.is_file() and current.config_path.resolve() != target_layout.config_path.resolve():
        rel_cfg = _repo_rel(current.config_path)
        if rel_cfg is not None and rel_cfg not in tracked_files:
            untracked_removals.append(current.config_path.resolve())

    # Build structured operations plan.
    operations: list[dict[str, Any]] = [
        {"action": "copy", "src": str(src), "dst": str(dst)}
        for src, dst in copy_pairs
    ]
    operations.append({
        "action": "write_config",
        "path": str(target_layout.config_path),
        "profile": target_profile,
        "trailers": target_layout.trailers,
        "lease_sync": target_layout.lease_sync,
    })

    has_git = git_common_dir_for(repo) is not None
    if has_git:
        if target_profile == "in-repo-untracked":
            operations.append({
                "action": "update_exclude",
                "path": str(git_info_exclude_path(repo)),
                "entries": list(UNTRACKED_DEFAULT_EXCLUDES),
            })
        else:
            operations.append({
                "action": "remove_exclude",
                "path": str(git_info_exclude_path(repo)),
            })

    existing_registered = any(
        str(p.get("repo_root", "")) == str(repo) for p in resolver.list_projects()
    )
    should_register_xdg = target_layout.is_stealth or existing_registered
    if should_register_xdg:
        operations.append({
            "action": "register_xdg",
            "registry_path": str(resolver.registry_path),
            "profile": target_profile,
            "harness_home": str(target_layout.harness_home),
        })

    for rem in untracked_removals:
        operations.append({"action": "remove_untracked", "path": str(rem)})

    if dry_run:
        status_lines = _git_status_porcelain(repo) if has_git else []
        return {
            "dry_run": True,
            "repo_root": str(repo),
            "from_profile": current.profile,
            "to_profile": target_profile,
            "from_layout": current.to_dict(),
            "to_layout": target_layout.to_dict(),
            "operations": operations,
            "copied_files": [{"src": str(s), "dst": str(d)} for s, d in copy_pairs],
            "removed_untracked": [str(p) for p in untracked_removals],
            "previously_tracked_files": previously_tracked,
            "verified_integrity": True,
            "git_status_clean": len(status_lines) == 0,
            "git_status_entries": status_lines,
        }

    # Execute atomic migration.
    target_layout.harness_home.mkdir(parents=True, exist_ok=True)
    target_layout.tasks_dir.mkdir(parents=True, exist_ok=True)
    if include_docs:
        target_layout.docs_dir.mkdir(parents=True, exist_ok=True)

    copied_records: list[dict[str, str]] = []
    for src, dst in copy_pairs:
        src_hash = _sha256_file(src)
        atomic_write_bytes(dst, src.read_bytes())
        dst_hash = _sha256_file(dst)
        if src_hash != dst_hash:
            raise HarnessError(f"Migration copy integrity check failed: {src} -> {dst}")
        copied_records.append({"src": str(src), "dst": str(dst), "sha256": dst_hash})

    # Write updated canonical config.json v2 atomically.
    atomic_write_json(target_layout.config_path, target_config)

    # Update `.git/info/exclude` (never touches `.gitignore`).
    if has_git:
        if target_profile == "in-repo-untracked":
            ensure_git_info_exclude(repo, UNTRACKED_DEFAULT_EXCLUDES)
        else:
            remove_git_info_exclude(repo)

    # Update XDG projects.json registry.
    if should_register_xdg:
        resolver.register_project(
            repo,
            harness_home=target_layout.harness_home,
            profile=target_profile,
            project_name=target_layout.project_name,
            config_path=target_layout.config_path,
        )

    # Remove superseded untracked in-repo copies (only after copy integrity & config succeeded).
    removed_paths: list[str] = []
    prune_candidates: list[pathlib.Path] = []
    for rem in untracked_removals:
        if rem.is_file():
            rem.unlink()
            removed_paths.append(str(rem))
            prune_candidates.append(rem.parent)
    if prune_candidates:
        _prune_empty_dirs(prune_candidates, stop_at=repo, protected=target_protected_dirs)

    status_lines = _git_status_porcelain(repo) if has_git else []
    return {
        "dry_run": False,
        "repo_root": str(repo),
        "from_profile": current.profile,
        "to_profile": target_profile,
        "from_layout": current.to_dict(),
        "to_layout": target_layout.to_dict(),
        "operations": operations,
        "copied_files": copied_records,
        "removed_untracked": removed_paths,
        "previously_tracked_files": previously_tracked,
        "verified_integrity": True,
        "git_status_clean": len(status_lines) == 0,
        "git_status_entries": status_lines,
    }


__all__ = [
    "CONFIG_SCHEMA_VERSION",
    "ENFORCEMENT_MODES",
    "EXCLUDE_BLOCK_END",
    "EXCLUDE_BLOCK_START",
    "LEASE_SYNC_MODES",
    "PROJECTS_REGISTRY_FILENAME",
    "PROJECTS_REGISTRY_SCHEMA_VERSION",
    "STEALTH_PROFILES",
    "STORAGE_PROFILES",
    "TRAILER_MODES",
    "UNTRACKED_DEFAULT_EXCLUDES",
    "ProjectLayout",
    "ProjectResolver",
    "canonical_repo_root",
    "compute_remote_fingerprint",
    "default_config_for_profile",
    "default_external_home_dir",
    "ensure_git_info_exclude",
    "get_xdg_config_home",
    "get_xdg_data_home",
    "git_common_dir_for",
    "git_info_exclude_path",
    "layout_from_config",
    "list_projects",
    "migrate_storage",
    "normalize_remote_url",
    "projects_registry_path",
    "read_managed_git_excludes",
    "register_project",
    "remove_git_info_exclude",
    "slugify_project_name",
    "unregister_project",
]
