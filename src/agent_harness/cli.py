#!/usr/bin/env python3
"""
Agnostic Subagent Orchestration Harness CLI v2 (.harness/cli.py)
Runtime-agnostic (`--runtime <any>`; `--ecosystem` kept as alias). Wired to `.harness/core/*`
(security gates, runner) and `.harness/providers/*` (MarkdownBoardProvider over docs/tasks/*.md).
Zero external dependencies — Python 3 stdlib only.

Exit codes:
  0 - Success
  1 - Verification failed / general error
  2 - Lock, dependency, or ownership conflict
  3 - Hard completion gate rejected (missing/invalid/stale verification receipt or out-of-bounds edit)
  4 - Anti-stall / iteration cap / loop detected
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

_HARNESS_PKG_DIR = pathlib.Path(__file__).resolve().parent
BUNDLED_PROTOCOL_PATH = _HARNESS_PKG_DIR / "data" / "PROTOCOL.md"
CLI_CMD = os.environ.get("HARNESS_CLI_CMD", "agent-harness").strip() or "agent-harness"

from agent_harness import __version__
from agent_harness.core import capability as cap
from agent_harness.core import doctor as doctor_core
from agent_harness.core import inspect_repo as inspect_core
from agent_harness.core import layout as layout_core
from agent_harness.core import runner as runner_core
from agent_harness.core import security as sec
from agent_harness.core.glob_match import (
    atomic_write_json,
    atomic_write_text,
    glob_base_prefix,
    is_glob,
    normalize_pattern,
    owned_sets_overlap,
    path_matches_any,
    path_matches_pattern,
    paths_overlap,
)
from agent_harness.core.ports import (
    DispatchGrant,
    HarnessError,
    LeaseConflictError,
    TaskBoardProvider,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)
from agent_harness.providers.git_branch_lease import GitBranchLeaseCoordinator, GitCommandError, parse_trailers
from agent_harness.providers.markdown_board import MarkdownBoardProvider, legacy_task_to_spec
from agent_harness.providers.registry import (
    DEFAULT_BOARD_URI,
    ENV_BOARD_URI,
    ENV_COORDINATOR_URI,
    LOCAL_CONFIG_REL,
    load_board_provider,
    load_lease_coordinator,
    resolve_provider_uris,
)


HARNESS_DIR_NAME = ".harness"
LOCK_FILE_NAME = ".lock"
STATE_FILE_NAME = "state.json"
EVENTS_FILE_NAME = "events.jsonl"
STATUS_FILE_NAME = "STATUS.md"
TASKS_FILE_NAME = "tasks.json"
ROUTING_FILE_NAME = "routing.json"
RECEIPTS_DIR_NAME = "receipts"
GRANTS_DIR_NAME = "grants"
DOCS_TASKS_DIR = "docs/tasks"
DEFAULT_ROUTING: dict[str, Any] = {
    "ecosystems": {"agnostic": {"effort_to_model": {e: {"model": "inherit"} for e in ("low", "medium", "high")}}},
    "escalation": {"effort_ladder": {"low": ["low", "medium", "high"], "medium": ["medium", "high", "high"], "high": ["high", "high", "high"]}},
}
WORKTREES_DIR_NAME = ".worktrees"
STATE_DIR_ENV = "HARNESS_STATE_DIR"
STATE_SUBDIR_NAME = "harness"  # <git-common-dir>/harness/ (shared with the HMAC secret)
MIGRATION_MARKER_NAME = "MIGRATED_FROM_LEGACY.json"
LEGACY_STATE_FILES = (STATE_FILE_NAME, STATUS_FILE_NAME, EVENTS_FILE_NAME)


def utc_now(override_iso: str | None = None) -> dt.datetime:
    if override_iso:
        parsed = dt.datetime.fromisoformat(override_iso.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc)


def iso_format(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def default_root() -> pathlib.Path:
    """Resolve the workspace root from the current git repository or working directory."""
    cwd = pathlib.Path.cwd().resolve()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return pathlib.Path(res.stdout.strip()).resolve()
    except OSError:
        pass
    return cwd


# ---------------------------------------------------------------------------
# Runtime state location: <git-common-dir>/harness/ (shared by every worktree)
# ---------------------------------------------------------------------------

_STATE_DIR_CACHE: dict[tuple[str, str, str, str], pathlib.Path] = {}
_MIGRATED: set[str] = set()


def resolve_layout(root: pathlib.Path) -> layout_core.ProjectLayout | None:
    """Resolve the active `ProjectLayout` via `ProjectResolver` (returns None if unconfigured)."""
    try:
        return layout_core.ProjectResolver().resolve(root)
    except Exception:
        return None


def _harness_home(root: pathlib.Path, layout: layout_core.ProjectLayout | None = None) -> pathlib.Path:
    lay = layout if layout is not None else resolve_layout(root)
    return lay.harness_home if lay is not None else (root / HARNESS_DIR_NAME)


def _tasks_dir(root: pathlib.Path, layout: layout_core.ProjectLayout | None = None) -> pathlib.Path:
    lay = layout if layout is not None else resolve_layout(root)
    return lay.tasks_dir if lay is not None else (root / DOCS_TASKS_DIR)


def _worktrees_dir(root: pathlib.Path, layout: layout_core.ProjectLayout | None = None) -> str:
    lay = layout if layout is not None else resolve_layout(root)
    return str(lay.worktrees_dir) if lay is not None else WORKTREES_DIR_NAME


def _resolve_plan_doc_path(
    root: pathlib.Path,
    plan_doc: str,
    *,
    layout: layout_core.ProjectLayout | None = None,
) -> pathlib.Path:
    """Resolve a task's `plan_doc` path across in-repo, hidden, external-docs, and stealth profiles."""
    if not plan_doc:
        return root
    p = pathlib.Path(plan_doc).expanduser()
    if p.is_absolute():
        return p
    direct = root / p
    if direct.is_file():
        return direct
    lay = layout if layout is not None else resolve_layout(root)
    if lay is not None:
        norm = normalize_pattern(plan_doc)
        default_docs = (lay.repo_root / "docs").resolve()
        if lay.docs_dir.resolve() != default_docs:
            if norm.startswith("docs/"):
                return lay.docs_dir / norm[len("docs/"):]
            if lay.is_stealth and not (lay.profile == "in-repo-untracked" and norm.startswith(".harness/")):
                return lay.docs_dir / norm
            candidate = lay.docs_dir / norm
            if candidate.is_file():
                return candidate
    return direct


def _git_common_dir(root: pathlib.Path) -> pathlib.Path | None:
    try:
        res = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(root), capture_output=True, text=True)
    except (OSError, ValueError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    common = pathlib.Path(res.stdout.strip())
    return common if common.is_absolute() else (root / common).resolve()


def legacy_state_dir(root: pathlib.Path) -> pathlib.Path:
    """Pre-T53 location (`<main checkout>/.harness/`) used as the one-shot migration source."""
    common = _git_common_dir(root)
    base = common.parent if common is not None else root
    return base / HARNESS_DIR_NAME


def state_dir(root: pathlib.Path) -> pathlib.Path:
    """Runtime state directory (state.json, STATUS.md, events.jsonl, receipts/, .lock).

    Resolution order: `$HARNESS_STATE_DIR` (also set by the global `--state-dir` flag) ->
    stealth/custom `ProjectLayout.state_dir` -> `<git-common-dir>/harness/` ->
    `<root>/.harness/` when the root is not a git repository.
    The first resolution per process migrates legacy `.harness/` runtime files losslessly.
    """
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    lay = None if override else resolve_layout(root)
    lay_profile = lay.profile if lay is not None else ""
    lay_state = str(lay.state_dir) if lay is not None else ""
    key = (str(root), override, lay_profile, lay_state)
    cached = _STATE_DIR_CACHE.get(key)
    if cached is not None:
        return cached
    if override:
        target = pathlib.Path(override).expanduser()
        target = (target if target.is_absolute() else pathlib.Path.cwd() / target).resolve()
        cacheable = True
    elif lay is not None and (
        lay.is_stealth
        or (isinstance(lay.config.get("storage"), dict) and bool(lay.config["storage"].get("state_dir")))
    ):
        target = lay.state_dir
        cacheable = True
    else:
        common = _git_common_dir(root)
        cacheable = common is not None
        target = (common / STATE_SUBDIR_NAME) if common is not None else (root / HARNESS_DIR_NAME)
    migrate_legacy_state(legacy_state_dir(root), target)
    if cacheable:
        _STATE_DIR_CACHE[key] = target
    return target


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_verified(src: pathlib.Path, dst: pathlib.Path) -> None:
    """Copy via temp file + fsync + atomic rename, then verify the sha256 matches the source."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".migrating")
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        shutil.copystat(str(src), tmp_name)
        os.replace(tmp_name, dst)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    if _sha256_file(src) != _sha256_file(dst):
        raise RuntimeError(f"state migration verification failed for {src} -> {dst}")


def migrate_legacy_state(legacy: pathlib.Path, target: pathlib.Path) -> dict[str, Any] | None:
    """Losslessly and idempotently copy legacy `.harness/` runtime state into `target`.

    - Copy-then-verify (sha256); legacy files are never deleted or modified.
    - Files already present in `target` are never overwritten: identical copies count as migrated,
      divergent ones are kept and listed under `conflicts` in the marker for manual review.
    - A marker file (`MIGRATED_FROM_LEGACY.json`) in `target` makes subsequent runs a no-op.
    """
    try:
        legacy_r, target_r = legacy.resolve(), target.resolve()
    except OSError:
        return None
    if legacy_r == target_r or str(target_r) in _MIGRATED:
        return None
    marker = target / MIGRATION_MARKER_NAME
    if marker.exists():
        _MIGRATED.add(str(target_r))
        return None
    names = [n for n in LEGACY_STATE_FILES if (legacy / n).is_file()]
    receipts = sorted((legacy / RECEIPTS_DIR_NAME).glob("*")) if (legacy / RECEIPTS_DIR_NAME).is_dir() else []
    receipts = [r for r in receipts if r.is_file()]
    if not names and not receipts:
        _MIGRATED.add(str(target_r))
        return None
    target.mkdir(parents=True, exist_ok=True)
    lock_path = target / LOCK_FILE_NAME
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            if marker.exists():  # another process migrated while we waited for the lock
                _MIGRATED.add(str(target_r))
                return None
            copied: list[str] = []
            identical: list[str] = []
            conflicts: list[str] = []
            pairs = [(legacy / n, target / n, n) for n in names]
            pairs += [(r, target / RECEIPTS_DIR_NAME / r.name, f"{RECEIPTS_DIR_NAME}/{r.name}") for r in receipts]
            for src, dst, rel in pairs:
                if dst.exists():
                    (identical if _sha256_file(src) == _sha256_file(dst) else conflicts).append(rel)
                    continue
                _copy_verified(src, dst)
                copied.append(rel)
            report = {
                "migrated_at": iso_format(utc_now()),
                "source": str(legacy_r),
                "target": str(target_r),
                "copied": copied,
                "already_identical": identical,
                "conflicts_kept_target": conflicts,
                "note": "Legacy files were left in place (copy-then-verify); they are no longer read and may be removed manually.",
            }
            atomic_write_json(marker, report)
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    _MIGRATED.add(str(target_r))
    if conflicts:
        print(f"[harness] state migration: kept existing target copies for divergent files {conflicts}; "
              f"legacy versions remain in {legacy_r}", file=sys.stderr)
    return report


def state_file(root: pathlib.Path, name: str) -> pathlib.Path:
    return state_dir(root) / name


def display_path(path: pathlib.Path, root: pathlib.Path) -> str:
    """Root-relative path when possible (legacy layout), absolute otherwise (shared state dir)."""
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def load_json(path: pathlib.Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


@contextlib.contextmanager
def harness_lock(root: pathlib.Path):
    lock_path = state_file(root, LOCK_FILE_NAME)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_event(root: pathlib.Path, event_type: str, payload: dict[str, Any], now: dt.datetime | None = None) -> None:
    events_path = state_file(root, EVENTS_FILE_NAME)
    events_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": iso_format(now or utc_now()),
        "event": event_type,
        **payload,
    }
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def git_available_with_head(root: pathlib.Path) -> bool:
    if not shutil.which("git"):
        return False
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def detect_isolation_mode(root: pathlib.Path) -> str:
    return "git_worktree" if git_available_with_head(root) else "ownership_lock"


def spec_to_legacy_task(spec: TaskSpec) -> dict[str, Any]:
    """Project a docs/tasks TaskSpec back onto the legacy task dict consumed by the lifecycle engine."""
    meta = dict(spec.metadata or {})
    effort = meta.get("legacy_effort") or {"L1": "low", "L2": "low", "L3": "medium"}.get(spec.capability, "high")
    task: dict[str, Any] = {
        "id": spec.id, "phase": spec.phase, "title": spec.title, "kind": spec.kind, "request": spec.request,
        "plan_doc": spec.plan_doc, "depends_on": list(spec.depends_on), "effort": effort,
        "capability": spec.capability, "owned_paths": list(spec.owned_paths), "readonly_paths": list(spec.readonly_paths),
        "exclusive_resources": list(spec.exclusive_resources), "isolation": meta.get("isolation", "worktree"),
        "timeout_sec": spec.timeout_sec, "heartbeat_ttl_sec": spec.heartbeat_ttl_sec, "max_iterations": spec.max_iterations,
        "max_attempts": int(meta.get("max_attempts", 3)), "verify_commands": list(spec.verify_commands), "dod": list(spec.dod),
    }
    if meta.get("legacy_models"):
        task["models"] = dict(meta["legacy_models"])
    if "cost_ceiling" in meta:
        task["cost_ceiling"] = meta["cost_ceiling"]
    return task


def _local_config_path(root: pathlib.Path) -> pathlib.Path:
    """Locate workspace-local `local.json` across worktree, ProjectLayout harness_home, or main checkout."""
    direct = root / LOCAL_CONFIG_REL
    if direct.is_file():
        return direct
    lay = resolve_layout(root)
    if lay is not None:
        ext_local = lay.harness_home / "local.json"
        if ext_local.is_file():
            return ext_local
    main_root = main_checkout_root(root)
    main_local = main_root / LOCAL_CONFIG_REL
    if main_local.is_file():
        return main_local
    return direct


def _config_root(root: pathlib.Path) -> pathlib.Path:
    """Return directory containing `.harness/local.json` (prefer root, fallback to main checkout)."""
    if (root / LOCAL_CONFIG_REL).is_file():
        return root
    main_root = main_checkout_root(root)
    if (main_root / LOCAL_CONFIG_REL).is_file():
        return main_root
    return root


def _local_provider_config(root: pathlib.Path) -> tuple[str | None, str | None]:
    cfg_path = _local_config_path(root)
    if not cfg_path.is_file():
        return None, None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    providers_cfg = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    return (
        data.get("board_uri") or providers_cfg.get("board"),
        data.get("coordinator_uri") or providers_cfg.get("coordinator"),
    )


def _has_explicit_board_uri(root: pathlib.Path, uri: str | None = None) -> bool:
    if uri or os.environ.get(ENV_BOARD_URI, "").strip():
        return True
    local_board, _ = _local_provider_config(root)
    return bool(local_board)


def _has_explicit_coordinator_uri(root: pathlib.Path, uri: str | None = None) -> bool:
    if uri or os.environ.get(ENV_COORDINATOR_URI, "").strip():
        return True
    _, local_coord = _local_provider_config(root)
    return bool(local_coord)


def _board_active(root: pathlib.Path, uri: str | None = None) -> bool:
    if _has_explicit_board_uri(root, uri):
        return True
    lay = resolve_layout(root)
    if lay is not None and lay.tasks_dir.is_dir():
        return True
    return (root / DOCS_TASKS_DIR).is_dir()


def board_for(root: pathlib.Path, uri: str | None = None) -> TaskBoardProvider:
    if uri or _has_explicit_board_uri(root, uri):
        resolved_uri = uri or resolve_provider_uris(root=_config_root(root))[0]
        return load_board_provider(resolved_uri, root=root)
    lay = resolve_layout(root)
    if lay is not None:
        return MarkdownBoardProvider(lay.tasks_dir)
    resolved_uri = resolve_provider_uris(root=_config_root(root))[0]
    return load_board_provider(resolved_uri, root=root)


def _load_board_specs_map(root: pathlib.Path, uri: str | None = None) -> dict[str, TaskSpec]:
    if not _board_active(root, uri):
        return {}
    return {t.id: t for t in board_for(root, uri).list_tasks()}


def _capability_runtime(raw: str | None) -> str:
    """Normalize runtime name consistently across next, dispatch-prompt, and claim for grant fingerprints."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned or cleaned == "agnostic":
        return "generic"
    return cleaned


def _capability_config(root: pathlib.Path, env: dict[str, str] | None = None) -> cap.CapabilityConfig:
    """Load capabilities.json merged with workspace-local `local.json` and env overrides."""
    env_map = os.environ if env is None else env
    hdir = _harness_home(root)
    cfg_candidate = hdir / "capabilities.json"
    if not cfg_candidate.is_file():
        cfg_candidate = root / HARNESS_DIR_NAME / "capabilities.json"
    cfg_path = cfg_candidate if cfg_candidate.is_file() else cap.DEFAULT_CONFIG_PATH
    if env_map.get("HARNESS_LOCAL_CONFIG"):
        return cap.load_capability_config(cfg_path, local_path=None, env=env_map)
    local_candidate = _local_config_path(root)
    return cap.load_capability_config(cfg_path, local_path=local_candidate, env=env_map)


def _grant_secret(root: pathlib.Path) -> bytes:
    """Resolve shared HMAC secret for cross-process DispatchGrant issuance & verification."""
    env_secret = os.environ.get("HARNESS_GRANT_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    key = _secret(root)
    if key is not None:
        return key
    secret_path = state_dir(root) / "secret"
    if secret_path.is_file():
        raw = secret_path.read_bytes().strip()
        if raw:
            return raw
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32).encode("utf-8")
    fd = os.open(str(secret_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    return token


def _capability_router(
    root: pathlib.Path,
    *,
    config: cap.CapabilityConfig | None = None,
    env: dict[str, str] | None = None,
) -> cap.CapabilityRouter:
    env_map = os.environ if env is None else env
    cfg = config if config is not None else _capability_config(root, env=env_map)
    return cap.CapabilityRouter(cfg, secret=_grant_secret(root), env=env_map)


def grant_path_for(root: pathlib.Path, task_id: str) -> pathlib.Path:
    return state_dir(root) / GRANTS_DIR_NAME / f"{task_id}.json"


def persist_grant(root: pathlib.Path, grant: DispatchGrant) -> pathlib.Path:
    path = grant_path_for(root, grant.task_id)
    atomic_write_json(path, grant.to_dict())
    return path


def clear_grant(root: pathlib.Path, task_id: str) -> None:
    path = grant_path_for(root, task_id)
    with contextlib.suppress(OSError):
        if path.exists():
            path.unlink()


def load_grant_arg(root: pathlib.Path, raw_grant: str, task_id: str) -> DispatchGrant | None:
    """Load a DispatchGrant from inline JSON, file path, or grant_id matched against `<state-dir>/grants/<ID>.json`."""
    text = str(raw_grant or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return DispatchGrant.from_dict(data)
        except (ValueError, KeyError, TypeError):
            return None
    p = pathlib.Path(text).expanduser()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return DispatchGrant.from_dict(data)
        except (OSError, ValueError, KeyError, TypeError):
            return None
    gpath = grant_path_for(root, task_id)
    if gpath.is_file():
        try:
            data = json.loads(gpath.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                grant = DispatchGrant.from_dict(data)
                if text == "auto" or grant.grant_id == text or grant.signature == text:
                    return grant
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return None


def _has_live_session_signal(
    *,
    session_spec: str | None = None,
    grant_arg: str | None = None,
    runtime: str | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True when live capability/drift gating is activated via flag, grant, or HARNESS_SESSION* env."""
    env_map = os.environ if env is None else env
    if session_spec is not None:
        return True
    if grant_arg is not None and str(grant_arg).strip():
        return True
    for key in ("HARNESS_SESSION", "HARNESS_SESSION_MODEL", "HARNESS_SESSION_EFFORT", "HARNESS_TRANSCRIPT_PATH"):
        if env_map.get(key, "").strip():
            return True
    return False


def _allow_overcost(args: argparse.Namespace) -> bool:
    if getattr(args, "allow_overcost", False):
        return True
    return os.environ.get("HARNESS_ALLOW_OVERCOST", "").strip().lower() in ("1", "true", "yes", "on")


def _build_live_session(
    root: pathlib.Path,
    *,
    runtime: str | None = None,
    session_spec: str | None = None,
    config: cap.CapabilityConfig | None = None,
    env: dict[str, str] | None = None,
) -> cap.SessionEnvelope:
    env_map = os.environ if env is None else env
    cfg = config if config is not None else _capability_config(root, env=env_map)
    return cap.build_session_envelope(
        runtime=_capability_runtime(runtime),
        session_spec=session_spec,
        config=cfg,
        env=env_map,
    )


def task_base_capability(task: dict[str, Any], cfg: cap.CapabilityConfig) -> str:
    """Return canonical base capability level ('L1'..'L5') for a task dict."""
    raw = task.get("capability") or task.get("effort") or "L3"
    try:
        return cap.normalize_capability_level(str(raw), legacy_aliases=cfg.legacy_aliases)
    except ValueError:
        return "L3"


def _task_dict_to_spec(task: dict[str, Any]) -> TaskSpec:
    meta: dict[str, Any] = dict(task.get("metadata") or {})
    if task.get("cost_ceiling") is not None:
        meta["cost_ceiling"] = task["cost_ceiling"]
    return TaskSpec(
        id=str(task["id"]),
        title=str(task.get("title", task["id"])),
        phase=str(task.get("phase", "")),
        kind=str(task.get("kind", "feature")),
        capability=str(task.get("capability") or task.get("effort") or "L3"),
        depends_on=tuple(task.get("depends_on", ())),
        owned_paths=tuple(task.get("owned_paths", ())),
        readonly_paths=tuple(task.get("readonly_paths", ())),
        exclusive_resources=tuple(task.get("exclusive_resources", ())),
        verify_commands=tuple(task.get("verify_commands", ())),
        dod=tuple(task.get("dod", ())),
        plan_doc=str(task.get("plan_doc", "")),
        metadata=meta,
    )


def load_tasks_and_routing(root: pathlib.Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve tasks via PluginRegistry & ProjectLayout (explicit URI > legacy tasks.json > tasks_dir/*.md)."""
    lay = resolve_layout(root)
    hdir = _harness_home(root, lay)
    tasks_dir = _tasks_dir(root, lay)
    legacy_tasks_path = hdir / TASKS_FILE_NAME
    if not legacy_tasks_path.exists():
        legacy_tasks_path = root / HARNESS_DIR_NAME / TASKS_FILE_NAME

    if _has_explicit_board_uri(root):
        tasks_doc = {
            "project": lay.project_name if lay is not None else root.name,
            "schema_version": "2.0.0",
            "board_source": "provider",
            "tasks": [spec_to_legacy_task(t) for t in board_for(root).list_tasks()],
        }
    elif legacy_tasks_path.exists():
        tasks_doc = load_json(legacy_tasks_path)
        tasks_doc.setdefault("board_source", "legacy_json")
    elif tasks_dir.is_dir() or (root / DOCS_TASKS_DIR).is_dir():
        tasks_doc = {
            "project": lay.project_name if lay is not None else root.name,
            "schema_version": "2.0.0",
            "board_source": "provider",
            "tasks": [spec_to_legacy_task(t) for t in board_for(root).list_tasks()],
        }
    else:
        raise FileNotFoundError(f"No task board: neither {hdir / TASKS_FILE_NAME} nor {tasks_dir}")
    routing_path = hdir / ROUTING_FILE_NAME
    if not routing_path.exists():
        routing_path = root / HARNESS_DIR_NAME / ROUTING_FILE_NAME
    if routing_path.exists():
        routing_doc = load_json(routing_path)
        routing_doc["_source"] = "routing_json"
    else:
        routing_doc = json.loads(json.dumps(DEFAULT_ROUTING))
        routing_doc["_source"] = "capability"
        cfg = _capability_config(root)
        runtimes = ["claude_code", "antigravity"]
        for rt in cfg.selector_overrides:
            if rt not in runtimes and rt not in ("generic", "agnostic"):
                runtimes.append(rt)
        for eco in runtimes:
            effort_map: dict[str, dict[str, str]] = {}
            for eff in ("low", "medium", "high"):
                rec = cap.default_selector_for_level(eco, eff, cfg)
                effort_map[eff] = {"model": rec.selector, "effort": rec.effort}
            routing_doc["ecosystems"][eco] = {"effort_to_model": effort_map}
        adapters = load_runtime_adapters(hdir)
        if not adapters:
            adapters = load_runtime_adapters(_config_root(root) / HARNESS_DIR_NAME)
        routing_doc["_local_adapters"] = adapters
        for eco, mapping in adapters.items():
            routing_doc["ecosystems"][eco] = {"effort_to_model": {e: {"model": str(m)} for e, m in mapping.items()}}
    return tasks_doc, routing_doc


def load_runtime_adapters(hdir: pathlib.Path) -> dict[str, dict[str, str]]:
    """Optional per-runtime effort->model display overrides from gitignored `.harness/local.json` only."""
    merged: dict[str, dict[str, str]] = {}
    path = hdir / "local.json"
    if not path.is_file():
        return merged
    try:
        table = json.loads(path.read_text(encoding="utf-8")).get("runtime_adapters") or {}
    except (OSError, ValueError, AttributeError):
        return merged
    for eco, mapping in table.items():
        if isinstance(mapping, dict) and all(e in mapping for e in ("low", "medium", "high")):
            merged[eco] = {e: str(mapping[e]) for e in ("low", "medium", "high")}
    return merged


def model_for_runtime(
    ts: dict[str, Any],
    runtime: str | None,
    *,
    routing_doc: dict[str, Any] | None = None,
    level: str | None = None,
    cfg: cap.CapabilityConfig | None = None,
) -> str:
    """Open runtime names: known runtimes map through capability selectors or routing; others get `inherit`."""
    if runtime and runtime in (ts.get("current_models") or {}):
        return str(ts["current_models"][runtime])
    if runtime and (routing_doc is None or routing_doc.get("_source") != "routing_json"):
        lvl = level or ts.get("current_capability") or ts.get("current_effort") or "L3"
        try:
            return cap.default_selector_for_level(runtime, str(lvl), cfg).selector
        except Exception:
            return "inherit"
    return (ts.get("current_models") or {}).get(runtime or "", "inherit")


def resolve_models_for_effort(routing_doc: dict[str, Any], effort: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for eco, eco_cfg in routing_doc["ecosystems"].items():
        mapping = eco_cfg["effort_to_model"]
        if effort not in mapping:
            raise ValueError(f"Effort '{effort}' not configured for ecosystem '{eco}'")
        result[eco] = mapping[effort]["model"]
    return result


def resolve_models_for_task(
    routing_doc: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
    effort: str,
    cfg: cap.CapabilityConfig | None = None,
) -> tuple[str, dict[str, str]]:
    """Compute `(effective_capability_level, models_by_runtime)` for a task at `attempt`."""
    if routing_doc.get("_source") == "routing_json":
        base_lvl = str(task.get("capability") or {"low": "L2", "medium": "L3"}.get(effort, "L4"))
        return base_lvl, resolve_models_for_effort(routing_doc, effort)
    c = cfg if cfg is not None else cap.load_capability_config(local_path="/nonexistent/local.json", env={})
    base_lvl = task_base_capability(task, c)
    eff_lvl = cap.escalated_level(base_lvl, attempt)
    local_adapters = routing_doc.get("_local_adapters") or {}
    models: dict[str, str] = {"agnostic": "inherit"}
    for eco in routing_doc.get("ecosystems", {}):
        if eco == "agnostic":
            continue
        if eco in local_adapters and effort in local_adapters[eco]:
            models[eco] = str(local_adapters[eco][effort])
        else:
            models[eco] = cap.default_selector_for_level(eco, eff_lvl, c).selector
    return eff_lvl, models


def compute_escalated_effort(routing_doc: dict[str, Any], base_effort: str, next_attempt: int) -> str:
    ladder = routing_doc["escalation"]["effort_ladder"].get(base_effort, ["medium", "high", "high"])
    idx = max(0, min(next_attempt - 1, len(ladder) - 1))
    return ladder[idx]


def build_initial_task_state(
    task: dict[str, Any],
    routing_doc: dict[str, Any],
    cfg: cap.CapabilityConfig | None = None,
) -> dict[str, Any]:
    effort = task["effort"]
    base_cap = task_base_capability(task, cfg) if cfg is not None else str(
        task.get("capability") or {"low": "L2", "medium": "L3"}.get(effort, "L4")
    )
    eff_cap, models = resolve_models_for_task(routing_doc, task, 1, effort, cfg)
    return {
        "id": task["id"],
        "phase": task["phase"],
        "title": task["title"],
        "status": "pending",
        "attempt": 1,
        "base_effort": effort,
        "current_effort": effort,
        "base_capability": base_cap,
        "current_capability": eff_cap,
        "current_models": models,
        "iterations": 0,
        "consecutive_error_sigs": [],
        "lease": None,
        "last_verification": None,
        "summary": None,
        "completed_at": None,
        "blocked_reason": None,
        "error_history": [],
    }


def _git_merged_tasks(
    root: pathlib.Path,
    known_ids: dict[str, str] | None = None,
    protected_branch: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Reconstruct merged task commits from first-parent history on the protected branch.

    Supports all 3 trailer proof modes (`commit`, `git-notes`, `external-ledger`) plus
    legacy `Merge task/<id>` subjects. Returns newest merge commit per task ID.
    """
    if not _git_repo(root):
        return {}
    lay = resolve_layout(root)
    trailer_mode = lay.trailers if lay is not None else "commit"
    ledger_map = (
        sec.ledger_by_commit(lay.external_ledger_path)
        if (trailer_mode == "external-ledger" and lay is not None)
        else {}
    )
    protected = protected_branch or load_governance(root).get("protected_branch", "main")
    ref: str | None = None
    for candidate in (f"refs/heads/{protected}", f"refs/remotes/origin/{protected}", "HEAD"):
        if run_git(root, "rev-parse", "--verify", "--quiet", candidate).returncode == 0:
            ref = candidate
            break
    if ref is None:
        return {}
    log = run_git(root, "log", "--first-parent", "--merges", "--format=%H%x1f%cI%x1f%s%x1f%B%x1e", ref)
    if log.returncode != 0:
        return {}
    by_lower = {k.lower(): v for k, v in (known_ids or {}).items()}
    found: dict[str, dict[str, Any]] = {}
    for chunk in log.stdout.split("\x1e"):
        if "\x1f" not in chunk:
            continue
        parts = chunk.strip().split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, commit_iso, subject, body = parts
        sha = sha.strip()
        trailers = parse_trailers(body)
        trailer_tid = trailers.get("Harness-Task")
        if not trailer_tid and trailer_mode == "external-ledger":
            ledger_entry = ledger_map.get(sha.lower())
            if ledger_entry and str(ledger_entry.get("task_id", "")).strip():
                trailer_tid = str(ledger_entry["task_id"]).strip()
        elif not trailer_tid and trailer_mode == "git-notes":
            note_trailers = sec.read_git_note(root, sha)
            if note_trailers.get("Harness-Task"):
                trailer_tid = note_trailers["Harness-Task"]
                trailers = {**trailers, **note_trailers}
        has_trailer = bool(trailer_tid)
        tid: str | None = None
        if trailer_tid:
            tid = by_lower.get(trailer_tid.lower(), trailer_tid)
        else:
            m = re.match(r"^Merge (?:branch ')?task/([A-Za-z0-9._-]+)", subject.strip(), re.IGNORECASE)
            if m:
                raw_id = m.group(1)
                tid = by_lower.get(raw_id.lower()) or (raw_id.upper() if re.fullmatch(r"t\d+", raw_id, re.IGNORECASE) else raw_id)
        if tid and tid not in found:
            merged_at = commit_iso.strip()
            try:
                parsed = parse_iso(merged_at)
                if parsed is not None:
                    merged_at = iso_format(parsed)
            except ValueError:
                pass
            found[tid] = {
                "merge_commit": sha,
                "merged_at": merged_at,
                "has_trailer": has_trailer,
                "trailers": trailers,
            }
    return found


def _reconstruct_task_state(
    task: dict[str, Any],
    routing_doc: dict[str, Any],
    spec: TaskSpec | None,
    git_merge: dict[str, Any] | None,
    ts_iso: str,
    cfg: cap.CapabilityConfig | None = None,
) -> dict[str, Any]:
    """Reconstruct a task's runtime state from board spec + Git Commit Trailers (zero-DB fresh clone)."""
    ts = build_initial_task_state(task, routing_doc, cfg=cfg)
    legacy_st = dict((spec.metadata.get("legacy_state") or {})) if spec else {}
    board_merged = spec is not None and spec.status == TaskStatus.MERGED
    git_merged = git_merge is not None and (
        git_merge["has_trailer"]
        or spec is None
        or spec.status in (TaskStatus.MERGED, TaskStatus.DONE, TaskStatus.VERIFIED)
    )
    if board_merged or git_merged:
        ts["status"] = "done"
        mc = (spec.merge_commit if spec and spec.merge_commit else None) or (
            git_merge["merge_commit"] if git_merge else None
        )
        if mc:
            ts["merge_commit"] = mc
        ts["merged_at"] = legacy_st.get("merged_at") or (git_merge["merged_at"] if git_merge else None) or ts_iso
        ts["completed_at"] = legacy_st.get("completed_at") or ts["merged_at"]
        if legacy_st.get("summary"):
            ts["summary"] = legacy_st["summary"]
        if legacy_st.get("attempt"):
            ts["attempt"] = int(legacy_st["attempt"])
    elif spec is not None and spec.status in (TaskStatus.VERIFIED, TaskStatus.DONE):
        ts["status"] = "done"
        ts["completed_at"] = legacy_st.get("completed_at") or ts_iso
        if spec.merge_commit:
            ts["merge_commit"] = spec.merge_commit
            ts["merged_at"] = legacy_st.get("merged_at") or ts_iso
        elif spec.status == TaskStatus.DONE and (legacy_st.get("last_verification") or {}).get("passed"):
            # Historical v1 retroactive (--no-worktree) task migrated to docs/tasks/*.md.
            ts["completed_no_worktree"] = True
        if legacy_st.get("summary"):
            ts["summary"] = legacy_st["summary"]
        if legacy_st.get("attempt"):
            ts["attempt"] = int(legacy_st["attempt"])
    elif spec is not None and spec.status == TaskStatus.BLOCKED:
        ts["status"] = "blocked"
        ts["blocked_reason"] = legacy_st.get("blocked_reason") or "blocked (reconstructed from board)"
        if legacy_st.get("attempt"):
            ts["attempt"] = int(legacy_st["attempt"])
        if legacy_st.get("error_history"):
            ts["error_history"] = list(legacy_st["error_history"])
    return ts


def load_or_init_state(root: pathlib.Path, now: dt.datetime | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    tasks_doc, routing_doc = load_tasks_and_routing(root)
    state_path = state_file(root, STATE_FILE_NAME)
    ts_iso = iso_format(now or utc_now())
    isolation = detect_isolation_mode(root)

    if state_path.exists():
        state = load_json(state_path)
    else:
        state = {
            "project": tasks_doc.get("project", "project"),
            "schema_version": tasks_doc.get("schema_version", "1.0.0"),
            "created_at": ts_iso,
            "updated_at": ts_iso,
            "isolation_mode": isolation,
            "active_locks": {},
            "tasks": {},
        }

    state["isolation_mode"] = isolation
    cfg = _capability_config(root) if routing_doc.get("_source") != "routing_json" else None
    board_specs = _load_board_specs_map(root) if tasks_doc.get("board_source") == "provider" else {}
    known_ids = {t["id"].lower(): t["id"] for t in tasks_doc["tasks"]}
    git_merges = _git_merged_tasks(root, known_ids) if isolation == "git_worktree" else {}

    for task in tasks_doc["tasks"]:
        tid = task["id"]
        spec = board_specs.get(tid)
        gm = git_merges.get(tid)
        if tid not in state["tasks"]:
            state["tasks"][tid] = _reconstruct_task_state(task, routing_doc, spec, gm, ts_iso, cfg=cfg)
        else:
            # Keep metadata synced without losing runtime state
            cur = state["tasks"][tid]
            cur["title"] = task["title"]
            cur["phase"] = task["phase"]
            # Models and effective capability level are derived at read time so routing/config changes need no migration.
            effort = cur.get("current_effort") or task["effort"]
            attempt = int(cur.get("attempt") or 1)
            if cfg is not None:
                cur["base_capability"] = task_base_capability(task, cfg)
            if effort in ("low", "medium", "high"):
                try:
                    eff_cap, models = resolve_models_for_task(routing_doc, task, attempt, effort, cfg=cfg)
                    cur["current_capability"] = eff_cap
                    cur["current_models"] = models
                except ValueError:
                    pass
            # Sync externally landed merges (e.g. git pull after peer merge) without resetting active local state.
            board_merged = spec is not None and spec.status == TaskStatus.MERGED
            trailer_merged = gm is not None and gm["has_trailer"] and (spec is None or spec.status != TaskStatus.PENDING)
            if cur["status"] in ("pending", "in_progress") and (board_merged or trailer_merged):
                mc = (spec.merge_commit if spec and spec.merge_commit else None) or (gm["merge_commit"] if gm else None)
                cur["status"] = "done"
                cur["lease"] = None
                if mc:
                    cur["merge_commit"] = mc
                cur["merged_at"] = cur.get("merged_at") or (gm["merged_at"] if gm else ts_iso)
                cur["completed_at"] = cur.get("completed_at") or cur["merged_at"]
            elif cur["status"] == "done" and not cur.get("merge_commit"):
                if spec is not None and spec.merge_commit:
                    cur["merge_commit"] = spec.merge_commit
                    cur.setdefault("merged_at", ts_iso)
                elif gm is not None and (gm["has_trailer"] or board_merged):
                    cur["merge_commit"] = gm["merge_commit"]
                    cur.setdefault("merged_at", gm["merged_at"])
    return state, tasks_doc, routing_doc


def _is_dep_satisfied(dep_ts: dict[str, Any], state: dict[str, Any], tasks_doc: dict[str, Any]) -> bool:
    """In git_worktree + TaskBoardProvider mode, dependents unlock only after parent is merged
    (unless parent ran under --no-worktree). Non-git ownership_lock preserves status=='done'."""
    if dep_ts.get("status") != "done":
        return False
    strict_merge = state.get("isolation_mode") == "git_worktree" and tasks_doc.get("board_source") == "provider"
    if not strict_merge or dep_ts.get("completed_no_worktree"):
        return True
    return bool(dep_ts.get("merged_at") or dep_ts.get("merge_commit"))


def rebuild_active_locks(state: dict[str, Any]) -> dict[str, str]:
    locks: dict[str, str] = {}
    for tid, tstate in state["tasks"].items():
        lease = tstate.get("lease")
        if tstate.get("status") == "in_progress" and lease:
            for p in lease.get("owned_paths", []):
                locks[p] = tid
    state["active_locks"] = locks
    return locks


def compute_ready_wave(
    state: dict[str, Any],
    tasks_doc: dict[str, Any],
    max_tasks: int | None = None,
) -> list[dict[str, Any]]:
    tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
    in_progress_paths: list[str] = []
    in_progress_resources: list[str] = []
    for tid, ts in state["tasks"].items():
        if ts["status"] == "in_progress" and ts.get("lease"):
            in_progress_paths.extend(ts["lease"].get("owned_paths", []))
            lease_res = ts["lease"].get("exclusive_resources")
            if lease_res is None and tid in tasks_by_id:
                lease_res = tasks_by_id[tid].get("exclusive_resources", [])
            in_progress_resources.extend(lease_res or [])

    candidates: list[dict[str, Any]] = []
    for task in tasks_doc["tasks"]:
        tid = task["id"]
        ts = state["tasks"][tid]
        if ts["status"] != "pending":
            continue
        deps_done = all(_is_dep_satisfied(state["tasks"][dep], state, tasks_doc) for dep in task.get("depends_on", []))
        if not deps_done:
            continue
        if owned_sets_overlap(task["owned_paths"], in_progress_paths):
            continue
        if runner_core.resources_overlap(task.get("exclusive_resources", []), in_progress_resources):
            continue
        candidates.append(task)

    selected: list[dict[str, Any]] = []
    selected_paths: list[str] = []
    selected_resources: list[str] = []
    for task in candidates:
        if owned_sets_overlap(task["owned_paths"], selected_paths):
            continue
        if runner_core.resources_overlap(task.get("exclusive_resources", []), selected_resources):
            continue
        selected.append(task)
        selected_paths.extend(task["owned_paths"])
        selected_resources.extend(task.get("exclusive_resources", []))
        if max_tasks is not None and len(selected) >= max_tasks:
            break
    return selected


def render_status_markdown(state: dict[str, Any], tasks_doc: dict[str, Any]) -> str:
    tasks = tasks_doc["tasks"]
    counts = {"done": 0, "in_progress": 0, "pending": 0, "blocked": 0}
    for t in tasks:
        st = state["tasks"][t["id"]]["status"]
        counts[st] = counts.get(st, 0) + 1

    total = len(tasks)
    pct = int(round((counts["done"] / total) * 100)) if total else 100
    wave = compute_ready_wave(state, tasks_doc)
    wave_ids = ", ".join(t["id"] for t in wave) if wave else "No ready tasks right now"

    lines = [
        f"# Harness Status — `{state['project']}`",
        "",
        f"> Updated at: `{state['updated_at']}` | Isolation Mode: `{state['isolation_mode']}`",
        "",
        "## Real-Time Summary",
        "",
        f"- **Progress:** `{counts['done']}/{total}` completed (`{pct}%`)",
        f"- **In Progress:** `{counts['in_progress']}` | **Pending:** `{counts['pending']}` | **Blocked:** `{counts['blocked']}`",
        f"- **Next Conflict-Free Parallel Wave:** `{wave_ids}`",
        "",
    ]

    active = [state["tasks"][t["id"]] for t in tasks if state["tasks"][t["id"]]["status"] == "in_progress"]
    if active:
        lines.extend([
            "## Active Subagents (Leases & Heartbeat)",
            "",
            "| Task | Subagent | Effort | Active Model | Iterations | Last Heartbeat | Expires At | Isolation |",
            "| :--- | :--- | :---: | :--- | :---: | :--- | :--- | :--- |",
        ])
        for ts in active:
            lease = ts["lease"] or {}
            eco = lease.get("ecosystem", "agnostic")
            model_str = (
                lease.get("selector")
                or ts["current_models"].get(eco)
                or " / ".join(str(v) for v in ts["current_models"].values())
                or "inherit"
            )
            level_str = lease.get("capability") or ts.get("current_capability") or ts["current_effort"]
            iso_info = lease.get("worktree_path") or "ownership_lock"
            lines.append(
                f"| `{ts['id']}` | `{lease.get('agent_id', '-')}` | `{level_str}` | `{model_str}` "
                f"| `{ts['iterations']}` | `{lease.get('last_heartbeat', '-')}` | `{lease.get('expires_at', '-')}` | `{iso_info}` |"
            )
        lines.append("")

    lines.extend([
        "## Complete Task Board",
        "",
        "| ID | Phase | Status | Att. | Level | Claude Code | Antigravity | Verification | Title |",
        "| :--- | :--- | :--- | :---: | :---: | :--- | :--- | :--- | :--- |",
    ])

    status_icons = {
        "pending": "⏳ pending",
        "in_progress": "🔄 in_progress",
        "done": "✅ done",
        "blocked": "🛑 blocked",
    }

    for task in tasks:
        ts = state["tasks"][task["id"]]
        lv = ts.get("last_verification")
        if lv is None:
            v_str = "—"
        elif lv.get("passed"):
            v_str = f"✅ pass (att {lv.get('attempt')})"
        else:
            v_str = f"❌ fail (att {lv.get('attempt')})"
        lvl_label = ts.get("current_capability") or ts["current_effort"]
        lines.append(
            f"| `{task['id']}` | `{task['phase']}` | {status_icons.get(ts['status'], ts['status'])} "
            f"| `{ts['attempt']}/{task['max_attempts']}` | `{lvl_label}` "
            f"| `{ts['current_models'].get('claude_code', 'inherit')}` | `{ts['current_models'].get('antigravity', 'inherit')}` "
            f"| {v_str} | {task['title']} |"
        )
    lines.append("")
    return "\n".join(lines)


def persist_state(root: pathlib.Path, state: dict[str, Any], tasks_doc: dict[str, Any], now: dt.datetime | None = None) -> None:
    state["updated_at"] = iso_format(now or utc_now())
    rebuild_active_locks(state)
    hdir = state_dir(root)
    atomic_write_json(hdir / STATE_FILE_NAME, state)
    atomic_write_text(hdir / STATUS_FILE_NAME, render_status_markdown(state, tasks_doc))


def receipt_digest(receipt_body: dict[str, Any]) -> str:
    payload = {k: v for k, v in receipt_body.items() if k not in ("digest", "hmac")}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def receipt_path_for(root: pathlib.Path, task_id: str, attempt: int) -> pathlib.Path:
    return state_dir(root) / RECEIPTS_DIR_NAME / f"{task_id}-attempt-{attempt}.json"


def resolve_worktree_path(root: pathlib.Path, worktree_rel: str) -> pathlib.Path:
    """Resolve a task worktree path against the primary checkout root (safe even when invoked from inside a worktree)."""
    base = main_checkout_root(root) if _git_repo(root) else root
    return (base / worktree_rel).resolve()


def _read_worktree_provision_overrides(root: pathlib.Path) -> dict[str, Any]:
    """Read optional adaptive worktree settings from `local.json` (repo or stealth `harness_home`)."""
    cfg_path = _local_config_path(root)
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    wt_cfg = raw.get("worktree") if isinstance(raw.get("worktree"), dict) else {}
    overrides: dict[str, Any] = {}
    mode = raw.get("worktree_mode") or wt_cfg.get("mode")
    if isinstance(mode, str) and mode.strip():
        overrides["worktree_mode"] = mode.strip().lower()
    file_thr = raw.get("sparse_file_threshold")
    if file_thr is None:
        file_thr = wt_cfg.get("file_threshold")
    if isinstance(file_thr, (int, float)) and not isinstance(file_thr, bool):
        overrides["file_threshold"] = int(file_thr)
    size_thr = raw.get("sparse_size_mb_threshold")
    if size_thr is None:
        size_thr = wt_cfg.get("size_mb_threshold")
    if isinstance(size_thr, (int, float)) and not isinstance(size_thr, bool):
        overrides["size_mb_threshold"] = float(size_thr)
    snap_deps = raw.get("snapshot_deps", wt_cfg.get("snapshot_deps"))
    if isinstance(snap_deps, bool):
        overrides["snapshot_deps"] = snap_deps
    return overrides


def _provision_git_worktree(
    root: pathlib.Path,
    task_id: str,
    owned_paths: list[str] | tuple[str, ...] = (),
    readonly_paths: list[str] | tuple[str, ...] = (),
) -> runner_core.WorktreeInfo:
    """Provision an adaptive worktree (full or sparse + dependency isolation) preserving `task/<id>` commits."""
    wt_root = main_checkout_root(root) if _git_repo(root) else root
    wt_dir = _worktrees_dir(root)
    spec = TaskSpec(
        id=task_id,
        title=task_id,
        owned_paths=tuple(owned_paths),
        readonly_paths=tuple(readonly_paths),
    )
    overrides = _read_worktree_provision_overrides(root)
    return runner_core.provision_worktree(
        wt_root,
        spec,
        base_ref="HEAD",
        worktrees_dir=wt_dir,
        preserve_branch=True,
        state_dir=state_dir(root),
        worktree_mode=overrides.get("worktree_mode"),
        file_threshold=overrides.get("file_threshold"),
        size_mb_threshold=overrides.get("size_mb_threshold"),
        snapshot_deps=bool(overrides.get("snapshot_deps", False)),
    )


def create_git_worktree(
    root: pathlib.Path,
    task_id: str,
    owned_paths: list[str] | tuple[str, ...] = (),
    readonly_paths: list[str] | tuple[str, ...] = (),
) -> tuple[str, str]:
    """Provision an adaptive worktree preserving prior `task/<id>` commits and dependency isolation."""
    info = _provision_git_worktree(root, task_id, owned_paths=owned_paths, readonly_paths=readonly_paths)
    return info.relative_path, info.branch


def cleanup_git_worktree(root: pathlib.Path, worktree_rel: str | None) -> None:
    """Safely remove a task worktree without deleting `task/<id>` or following symlinked `node_modules`."""
    wt_root = main_checkout_root(root) if _git_repo(root) else root
    runner_core.cleanup_worktree(wt_root, worktree_rel, remove_branch=False)


def check_git_owned_boundaries(exec_cwd: pathlib.Path, owned_paths: list[str]) -> list[str]:
    if not shutil.which("git"):
        return []
    check_repo = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=str(exec_cwd), capture_output=True, text=True)
    if check_repo.returncode != 0:
        return []
    # Check both tracked modifications and untracked files
    res = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=str(exec_cwd), capture_output=True, text=True)
    if res.returncode != 0:
        return []
    violations: list[str] = []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        raw_path = raw_path.strip('"')
        norm = normalize_pattern(raw_path)
        if norm.startswith(f"{HARNESS_DIR_NAME}/") or norm.startswith(f"{WORKTREES_DIR_NAME}/"):
            continue
        if _is_managed_dep_symlink(exec_cwd, norm):
            continue
        if not any(path_matches_pattern(norm, pat) for pat in owned_paths):
            violations.append(norm)
    return violations


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


TASK_KINDS = ("feature", "fix", "hotfix", "ops", "chore")


def validate_plan_docs(tasks_doc: dict[str, Any], routing_doc: dict[str, Any]) -> list[str]:
    """Return a list of validation errors for a tasks document (empty list == valid)."""
    tasks = tasks_doc.get("tasks", [])
    errors: list[str] = []

    if not tasks:
        errors.append("tasks.json has no tasks.")

    seen_ids: set[str] = set()
    tasks_by_id: dict[str, dict[str, Any]] = {}
    for t in tasks:
        tid = t.get("id")
        if not tid:
            errors.append("Task missing 'id'.")
            continue
        if tid in seen_ids:
            errors.append(f"Duplicate task id: {tid}")
        seen_ids.add(tid)
        tasks_by_id[tid] = t

    allowed_efforts = {"low", "medium", "high"}
    for t in tasks:
        tid = t.get("id")
        if not tid:
            continue
        for field in ("title", "phase", "plan_doc"):
            if not t.get(field):
                errors.append(f"{tid}: '{field}' is required")
        effort = t.get("effort")
        if effort not in allowed_efforts:
            errors.append(f"{tid}: invalid effort '{effort}'")
        if "kind" in t and t["kind"] not in TASK_KINDS:
            errors.append(f"{tid}: invalid kind '{t['kind']}' (allowed: {', '.join(TASK_KINDS)})")
        if "request" in t and not isinstance(t["request"], str):
            errors.append(f"{tid}: 'request' must be a string")
        models = t.get("models", {})
        for eco, eco_cfg in routing_doc["ecosystems"].items():
            if "allowed_models" not in eco_cfg:  # v2 capability routing: no vendor SKUs to validate
                continue
            m = models.get(eco)
            if m not in eco_cfg["allowed_models"]:
                errors.append(f"{tid}: model '{m}' not allowed for ecosystem '{eco}'")
            expected = eco_cfg["effort_to_model"].get(effort, {}).get("model")
            if expected and m != expected:
                errors.append(f"{tid}: model '{m}' for '{eco}' does not match routing.json '{expected}' for effort '{effort}'")
        if not t.get("owned_paths"):
            errors.append(f"{tid}: owned_paths cannot be empty")
        if "exclusive_resources" in t:
            res_tags = t["exclusive_resources"]
            if not isinstance(res_tags, list) or any(not isinstance(r, str) or not r.strip() for r in res_tags):
                errors.append(f"{tid}: 'exclusive_resources' must be a list of non-empty strings")
        if not t.get("verify_commands"):
            errors.append(f"{tid}: verify_commands cannot be empty (objective verification mandatory)")
        if not t.get("dod"):
            errors.append(f"{tid}: dod cannot be empty")
        for dep in t.get("depends_on", []):
            if dep not in tasks_by_id:
                errors.append(f"{tid}: unknown dependency '{dep}'")
            if dep == tid:
                errors.append(f"{tid}: self-dependency")

    # Cycle detection (Kahn's algorithm)
    in_degree = {tid: len([d for d in tasks_by_id[tid].get("depends_on", []) if d in tasks_by_id]) for tid in tasks_by_id}
    children: dict[str, list[str]] = {tid: [] for tid in tasks_by_id}
    for tid, t in tasks_by_id.items():
        for dep in t.get("depends_on", []):
            if dep in children:
                children[dep].append(tid)

    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        curr = queue.pop(0)
        visited += 1
        for nxt in children[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if visited != len(tasks_by_id):
        errors.append("Dependency cycle detected in tasks.json!")

    # Check if potentially parallel tasks (neither depends transitively on the other) overlap owned_paths
    ancestors: dict[str, set[str]] = {}

    def get_ancestors(tid: str) -> set[str]:
        if tid in ancestors:
            return ancestors[tid]
        res: set[str] = set()
        for dep in tasks_by_id[tid].get("depends_on", []):
            if dep in tasks_by_id:
                res.add(dep)
                res.update(get_ancestors(dep))
        ancestors[tid] = res
        return res

    if not errors:
        tids = list(tasks_by_id.keys())
        for i in range(len(tids)):
            for j in range(i + 1, len(tids)):
                a, b = tids[i], tids[j]
                if a in get_ancestors(b) or b in get_ancestors(a):
                    continue
                overlaps = owned_sets_overlap(tasks_by_id[a]["owned_paths"], tasks_by_id[b]["owned_paths"])
                if overlaps:
                    errors.append(f"Parallel tasks {a} and {b} have overlapping owned_paths: {overlaps}")
    return errors


def cmd_validate_plan(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    tasks_doc, routing_doc = load_tasks_and_routing(root)
    errors = validate_plan_docs(tasks_doc, routing_doc)
    if errors:
        for e in errors:
            print(f"[ERROR] {e}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "valid": True,
                "tasks_count": len(tasks_doc.get("tasks", [])),
                "isolation_mode": detect_isolation_mode(root),
                "ecosystems": list(routing_doc["ecosystems"].keys()),
            },
            indent=2,
        )
    )
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        persist_state(root, state, tasks_doc, now=now)
        append_event(root, "HARNESS_INITIALIZED", {"tasks_count": len(tasks_doc["tasks"]), "isolation_mode": state["isolation_mode"]}, now=now)
    print(f"Harness initialized: {len(tasks_doc['tasks'])} tasks, isolation={state['isolation_mode']}")
    return 0


def _eligible_pending_tasks(state: dict[str, Any], tasks_doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Return pending tasks whose dependencies are satisfied and that do not conflict with active leases."""
    tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
    in_progress_paths: list[str] = []
    in_progress_resources: list[str] = []
    for tid, ts in state["tasks"].items():
        if ts["status"] == "in_progress" and ts.get("lease"):
            in_progress_paths.extend(ts["lease"].get("owned_paths", []))
            lease_res = ts["lease"].get("exclusive_resources")
            if lease_res is None and tid in tasks_by_id:
                lease_res = tasks_by_id[tid].get("exclusive_resources", [])
            in_progress_resources.extend(lease_res or [])

    candidates: list[dict[str, Any]] = []
    for task in tasks_doc["tasks"]:
        tid = task["id"]
        ts = state["tasks"][tid]
        if ts["status"] != "pending":
            continue
        deps_done = all(_is_dep_satisfied(state["tasks"][dep], state, tasks_doc) for dep in task.get("depends_on", []))
        if not deps_done:
            continue
        if owned_sets_overlap(task["owned_paths"], in_progress_paths):
            continue
        if runner_core.resources_overlap(task.get("exclusive_resources", []), in_progress_resources):
            continue
        candidates.append(task)
    return candidates


def cmd_next(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    eco = args.ecosystem
    session_spec = getattr(args, "session", None)
    allow_overcost = _allow_overcost(args)
    live_gate = _has_live_session_signal(session_spec=session_spec, runtime=eco)

    output: list[dict[str, Any]] = []
    blocked_by_capability: list[dict[str, Any]] = []
    session_info: dict[str, Any] | None = None

    with harness_lock(root):
        state, tasks_doc, routing_doc = load_or_init_state(root, now=now)
        cfg = _capability_config(root)

        if live_gate:
            router = _capability_router(root, config=cfg)
            session = _build_live_session(root, runtime=eco, session_spec=session_spec, config=cfg)
            p_class, p_effort = router.resolve_parent_pair(session)
            session_info = {
                "runtime": session.runtime,
                "parent_model": session.parent_model,
                "parent_effort": p_effort,
                "parent_class": p_class,
                "session_source": session.session_source,
                "declared_model": session.declared_model,
                "fingerprint": router.session_fingerprint(session),
            }
            candidates = _eligible_pending_tasks(state, tasks_doc)
            selected_paths: list[str] = []
            selected_resources: list[str] = []
            for task in candidates:
                ts = state["tasks"][task["id"]]
                decision = router.evaluate_dispatch(
                    _task_dict_to_spec(task),
                    session,
                    task_id=task["id"],
                    attempt=ts["attempt"],
                    allow_overcost=allow_overcost,
                    now=now,
                )
                if not decision.allowed:
                    blocked_by_capability.append(
                        {
                            "id": task["id"],
                            "phase": task["phase"],
                            "title": task["title"],
                            "attempt": ts["attempt"],
                            "status": decision.status,
                            "code": decision.code,
                            "required_level": decision.required_level,
                            "effective_level": decision.effective_level,
                            "cost_weight": decision.cost_weight,
                            "cost_ceiling": decision.cost_ceiling,
                            "reason": decision.reason,
                            "rejected_candidates": list(decision.rejected_candidates),
                        }
                    )
                    continue
                if owned_sets_overlap(task["owned_paths"], selected_paths):
                    continue
                if runner_core.resources_overlap(task.get("exclusive_resources", []), selected_resources):
                    continue
                if args.max is not None and len(output) >= args.max:
                    continue
                if decision.grant is not None:
                    persist_grant(root, decision.grant)
                item: dict[str, Any] = {
                    "id": task["id"],
                    "capability": decision.effective_level,
                    "required_level": decision.required_level,
                    "effective_level": decision.effective_level,
                    "phase": task["phase"],
                    "title": task["title"],
                    "attempt": ts["attempt"],
                    "max_attempts": task["max_attempts"],
                    "effort": ts["current_effort"],
                    "models": ts["current_models"],
                    "recommended_model": decision.selector,
                    "recommended_selector": decision.selector,
                    "recommended_effort": decision.resolved_effort,
                    "resolved_class": decision.resolved_class,
                    "cost_weight": decision.cost_weight,
                    "cost_ceiling": decision.cost_ceiling,
                    "used_inherit": decision.used_inherit,
                    "grant_id": decision.grant.grant_id if decision.grant is not None else None,
                    "grant": decision.grant.to_dict() if decision.grant is not None else None,
                    "capability_decision": decision.to_dict(),
                    "owned_paths": task["owned_paths"],
                    "exclusive_resources": list(task.get("exclusive_resources", [])),
                    "plan_doc": task["plan_doc"],
                    "timeout_sec": task["timeout_sec"],
                    "heartbeat_ttl_sec": task["heartbeat_ttl_sec"],
                    "max_iterations": task["max_iterations"],
                }
                if eco:
                    item["ecosystem"] = eco
                output.append(item)
                selected_paths.extend(task["owned_paths"])
                selected_resources.extend(task.get("exclusive_resources", []))
        else:
            wave = compute_ready_wave(state, tasks_doc, max_tasks=args.max)
            for task in wave:
                ts = state["tasks"][task["id"]]
                base_lvl = task_base_capability(task, cfg)
                eff_lvl = ts.get("current_capability") or cap.escalated_level(base_lvl, ts["attempt"])
                item = {
                    "id": task["id"],
                    "capability": eff_lvl,
                    "phase": task["phase"],
                    "title": task["title"],
                    "attempt": ts["attempt"],
                    "max_attempts": task["max_attempts"],
                    "effort": ts["current_effort"],
                    "models": ts["current_models"],
                    "owned_paths": task["owned_paths"],
                    "exclusive_resources": list(task.get("exclusive_resources", [])),
                    "plan_doc": task["plan_doc"],
                    "timeout_sec": task["timeout_sec"],
                    "heartbeat_ttl_sec": task["heartbeat_ttl_sec"],
                    "max_iterations": task["max_iterations"],
                }
                if eco:
                    item["recommended_model"] = model_for_runtime(
                        ts, eco, routing_doc=routing_doc, level=eff_lvl, cfg=cfg
                    )
                    if routing_doc.get("_source") != "routing_json":
                        item["recommended_effort"] = cap.default_selector_for_level(eco, eff_lvl, cfg).effort
                    item["ecosystem"] = eco
                output.append(item)

    if args.json:
        payload: dict[str, Any] = {
            "isolation_mode": state["isolation_mode"],
            "ready_wave": output,
            "blocked_by_capability": blocked_by_capability,
        }
        if session_info is not None:
            payload["session"] = session_info
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        if not output:
            print("No conflict-free ready tasks available right now.")
        else:
            print(f"Ready parallel wave ({len(output)} task(s), isolation={state['isolation_mode']}):")
            for item in output:
                if live_gate and item.get("recommended_selector"):
                    grant_suffix = f" grant={item['grant_id']}" if item.get("grant_id") else ""
                    model_label = (
                        f"{item['recommended_selector']} ({item.get('resolved_class')}:{item.get('recommended_effort')}, "
                        f"{item['effective_level']}{grant_suffix})"
                    )
                elif eco:
                    model_label = f"{eco}:{item['recommended_model']} ({item['effort']})"
                else:
                    model_label = " | ".join(f"{k}={v}" for k, v in item["models"].items()) + f" ({item['effort']})"
                print(f"  - {item['id']} [{item['phase']}] attempt {item['attempt']}/{item['max_attempts']} | {model_label} | {item['title']}")
        if blocked_by_capability:
            print(f"Blocked by capability gate ({len(blocked_by_capability)} task(s)):")
            for b in blocked_by_capability:
                print(f"  - {b['id']} [{b['code']}] {b['effective_level']} | {b['reason']}")
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    session_spec = getattr(args, "session", None)
    grant_arg = getattr(args, "grant", None)
    allow_overcost = _allow_overcost(args)
    live_gate = _has_live_session_signal(
        session_spec=session_spec,
        grant_arg=grant_arg,
        runtime=args.ecosystem,
    )

    verified_grant: DispatchGrant | None = None
    cap_decision: cap.CapabilityDecision | None = None

    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1

        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        if ts["status"] != "pending":
            print(f"Task {tid} cannot be claimed (current status: {ts['status']})", file=sys.stderr)
            return 2

        unmet = [dep for dep in task.get("depends_on", []) if not _is_dep_satisfied(state["tasks"][dep], state, tasks_doc)]
        if unmet:
            print(f"Task {tid} has unmet dependencies: {unmet}", file=sys.stderr)
            return 2

        # Check owned_paths and exclusive_resources conflicts against all active tasks
        task_resources = list(task.get("exclusive_resources", []))
        for other_id, other_ts in state["tasks"].items():
            if other_id == tid or other_ts["status"] != "in_progress" or not other_ts.get("lease"):
                continue
            conflicts = owned_sets_overlap(task["owned_paths"], other_ts["lease"].get("owned_paths", []))
            if conflicts:
                print(f"Ownership conflict between {tid} and active task {other_id}: {conflicts}", file=sys.stderr)
                return 2
            other_res = other_ts["lease"].get("exclusive_resources")
            if other_res is None and other_id in tasks_by_id:
                other_res = tasks_by_id[other_id].get("exclusive_resources", [])
            res_conflicts = runner_core.resources_overlap(task_resources, other_res or [])
            if res_conflicts:
                print(
                    f"Exclusive resource conflict between {tid} and active task {other_id}: {res_conflicts}",
                    file=sys.stderr,
                )
                return 2

        # 2D Capability x Effort & Mid-Session Drift Gate (active whenever session/transcript/grant is supplied)
        if live_gate:
            cfg = _capability_config(root)
            router = _capability_router(root, config=cfg)
            base_level = task_base_capability(task, cfg)
            effective_level = cap.escalated_level(base_level, ts["attempt"])
            live_session = _build_live_session(root, runtime=args.ecosystem, session_spec=session_spec, config=cfg)
            if grant_arg is not None and str(grant_arg).strip():
                grant = load_grant_arg(root, grant_arg, tid)
                if grant is None:
                    msg = f"Dispatch grant '{grant_arg}' not found or malformed for task {tid}."
                    append_event(
                        root,
                        "CAPABILITY_GATE_REJECTED",
                        {"task_id": tid, "agent_id": args.agent, "code": cap.CODE_GRANT_INVALID_SIGNATURE, "reason": msg},
                        now=now,
                    )
                    print(f"CAPABILITY GATE REJECTED ({cap.CODE_GRANT_INVALID_SIGNATURE}): {msg}", file=sys.stderr)
                    return cap.EXIT_BLOCKED
                ver = router.verify_grant(
                    grant,
                    live_session,
                    task_id=tid,
                    required_level=effective_level,
                    now=now,
                )
                if not ver.valid:
                    append_event(
                        root,
                        "CAPABILITY_GATE_REJECTED",
                        {
                            "task_id": tid,
                            "agent_id": args.agent,
                            "code": ver.code,
                            "reason": ver.message,
                            "grant_id": grant.grant_id,
                        },
                        now=now,
                    )
                    print(f"CAPABILITY GATE REJECTED ({ver.code}): {ver.message}", file=sys.stderr)
                    return ver.exit_code
                verified_grant = grant
            else:
                cap_decision = router.evaluate_dispatch(
                    _task_dict_to_spec(task),
                    live_session,
                    task_id=tid,
                    attempt=ts["attempt"],
                    allow_overcost=allow_overcost,
                    now=now,
                )
                if not cap_decision.allowed:
                    append_event(
                        root,
                        "CAPABILITY_GATE_REJECTED",
                        {
                            "task_id": tid,
                            "agent_id": args.agent,
                            "code": cap_decision.code,
                            "reason": cap_decision.reason,
                            "effective_level": cap_decision.effective_level,
                        },
                        now=now,
                    )
                    print(f"CAPABILITY GATE REJECTED ({cap_decision.code}): {cap_decision.reason}", file=sys.stderr)
                    return cap_decision.exit_code
                verified_grant = cap_decision.grant
                if verified_grant is not None:
                    persist_grant(root, verified_grant)

        use_worktree = False
        if not args.no_worktree:
            if args.worktree:
                if not git_available_with_head(root):
                    print("Requested --worktree, but git with an existing HEAD commit is unavailable.", file=sys.stderr)
                    return 2
                use_worktree = True
            elif task.get("isolation", "auto") in ("auto", "worktree") and git_available_with_head(root):
                use_worktree = True

        timeout_sec = task["timeout_sec"]
        ttl_sec = task["heartbeat_ttl_sec"]
        expires_at = min(now + dt.timedelta(seconds=timeout_sec), now + dt.timedelta(seconds=ttl_sec))

        coord = None
        sync_coord = use_worktree or _has_explicit_coordinator_uri(root)
        if sync_coord and (use_worktree or not _is_git_coordinator_uri(root)):
            coord = _coordinator(root, offline=getattr(args, "offline", False), now=now)
            try:
                _with_coord_offline_fallback(
                    coord,
                    lambda: coord.claim(
                        tid,
                        args.agent,
                        ttl_sec=ttl_sec,
                        timeout_sec=timeout_sec,
                        owned_paths=tuple(task["owned_paths"]),
                        exclusive_resources=tuple(task_resources),
                        runtime=args.ecosystem or "agnostic",
                        attempt=ts["attempt"],
                    ),
                )
            except LeaseConflictError as exc:
                print(f"Lease conflict for {tid}: {exc}", file=sys.stderr)
                return 2

        wt_rel: str | None = None
        branch: str | None = None
        wt_info: runner_core.WorktreeInfo | None = None
        if use_worktree:
            try:
                wt_info = _provision_git_worktree(
                    root,
                    tid,
                    owned_paths=task["owned_paths"],
                    readonly_paths=task.get("readonly_paths", ()),
                )
                wt_rel, branch = wt_info.relative_path, wt_info.branch
            except Exception as exc:
                if coord is not None:
                    with contextlib.suppress(Exception):
                        coord.release(tid, args.agent, status=TaskStatus.FAILED, reason=str(exc), preserve_work=True)
                if isinstance(exc, (runner_core.WorktreeError, ValueError)):
                    print(f"Worktree provisioning failed for {tid}: {exc}", file=sys.stderr)
                    return 2
                raise
            wt_event: dict[str, Any] = {
                "task_id": tid,
                "agent_id": args.agent,
                "worktree": wt_rel,
                "branch": branch,
                "worktree_mode": wt_info.worktree_mode,
            }
            if wt_info.sparse_paths:
                wt_event["sparse_paths"] = list(wt_info.sparse_paths)
            if wt_info.dep_isolation:
                wt_event["dep_isolation"] = dict(wt_info.dep_isolation)
            append_event(root, "WORKTREE_CREATED", wt_event, now=now)

        ts["status"] = "in_progress"
        ts["iterations"] = 0
        ts["consecutive_error_sigs"] = []
        ts["blocked_reason"] = None
        lease_doc: dict[str, Any] = {
            "agent_id": args.agent,
            "ecosystem": args.ecosystem or "agnostic",
            "claimed_at": iso_format(now),
            "last_heartbeat": iso_format(now),
            "expires_at": iso_format(expires_at),
            "hard_deadline": iso_format(now + dt.timedelta(seconds=timeout_sec)),
            "worktree_path": wt_rel,
            "branch": branch,
            "no_worktree": not use_worktree,
            "owned_paths": list(task["owned_paths"]),
            "exclusive_resources": list(task_resources),
        }
        if wt_info is not None:
            lease_doc["worktree_mode"] = wt_info.worktree_mode
            if wt_info.sparse_paths:
                lease_doc["sparse_paths"] = list(wt_info.sparse_paths)
        if verified_grant is not None:
            lease_doc["capability"] = verified_grant.required_level
            lease_doc["selector"] = verified_grant.selector
            lease_doc["resolved_class"] = verified_grant.resolved_class
            lease_doc["resolved_effort"] = verified_grant.resolved_effort
            lease_doc["grant_id"] = verified_grant.grant_id
        ts["lease"] = lease_doc

        persist_state(root, state, tasks_doc, now=now)
        append_event(
            root,
            "TASK_CLAIMED",
            {
                "task_id": tid,
                "agent_id": args.agent,
                "ecosystem": ts["lease"]["ecosystem"],
                "attempt": ts["attempt"],
                "effort": ts["current_effort"],
                "capability": ts.get("current_capability"),
                "models": ts["current_models"],
                "worktree": wt_rel,
                **({"worktree_mode": wt_info.worktree_mode} if wt_info else {}),
                **({"grant_id": verified_grant.grant_id, "selector": verified_grant.selector} if verified_grant else {}),
            },
            now=now,
        )

    out: dict[str, Any] = {
        "claimed": True,
        "task_id": tid,
        "attempt": ts["attempt"],
        "lease": ts["lease"],
        "models": ts["current_models"],
    }
    if wt_info is not None:
        out["worktree"] = {
            "path": wt_info.relative_path,
            "branch": wt_info.branch,
            "mode": wt_info.worktree_mode,
            "sparse_paths": list(wt_info.sparse_paths),
            "dep_isolation": dict(wt_info.dep_isolation),
            "dep_snapshots": dict(wt_info.dep_snapshots),
            "cache_env": dict(wt_info.cache_env),
        }
    if verified_grant is not None:
        out["grant"] = verified_grant.to_dict()
    if cap_decision is not None:
        out["capability_decision"] = cap_decision.to_dict()
    print(json.dumps(out, indent=2))
    return 0


def cmd_heartbeat(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, routing_doc = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1

        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        lease = ts.get("lease")
        if ts["status"] != "in_progress" or not lease or lease.get("agent_id") != args.agent:
            print(f"Agent '{args.agent}' does not hold active lease for {tid}", file=sys.stderr)
            return 2

        hard_deadline = parse_iso(lease["hard_deadline"])
        if hard_deadline and now > hard_deadline:
            append_event(root, "TIMEOUT_EXCEEDED", {"task_id": tid, "agent_id": args.agent}, now=now)
            print(f"Task {tid} exceeded hard timeout ({lease['hard_deadline']}). Abort and call fail.", file=sys.stderr)
            return 4

        ttl_sec = task["heartbeat_ttl_sec"]
        next_exp = now + dt.timedelta(seconds=ttl_sec)
        if hard_deadline and next_exp > hard_deadline:
            next_exp = hard_deadline
        lease["last_heartbeat"] = iso_format(now)
        lease["expires_at"] = iso_format(next_exp)

        if args.iteration:
            ts["iterations"] = int(ts.get("iterations", 0)) + 1

        max_iter = task["max_iterations"]
        if ts["iterations"] > max_iter:
            persist_state(root, state, tasks_doc, now=now)
            append_event(
                root,
                "ITERATION_LIMIT_EXCEEDED",
                {"task_id": tid, "agent_id": args.agent, "iterations": ts["iterations"], "max_iterations": max_iter},
                now=now,
            )
            print(f"Iteration limit exceeded ({ts['iterations']}/{max_iter}) for {tid}. Stop and call fail.", file=sys.stderr)
            return 4

        max_same_err = routing_doc["escalation"].get("max_consecutive_same_error", 2)
        if args.error_sig:
            sigs = list(ts.get("consecutive_error_sigs", []))
            if sigs and sigs[-1] == args.error_sig:
                sigs.append(args.error_sig)
            else:
                sigs = [args.error_sig]
            ts["consecutive_error_sigs"] = sigs
            if len(sigs) >= max_same_err:
                persist_state(root, state, tasks_doc, now=now)
                append_event(
                    root,
                    "LOOP_DETECTED",
                    {"task_id": tid, "agent_id": args.agent, "error_sig": args.error_sig, "repeats": len(sigs)},
                    now=now,
                )
                print(
                    f"LOOP_DETECTED on {tid}: error signature '{args.error_sig}' repeated {len(sigs)} times. Stop looping and call fail to escalate.",
                    file=sys.stderr,
                )
                return 4
        else:
            ts["consecutive_error_sigs"] = []

        if _should_sync_coordinator(root, lease):
            coord = _coordinator(root, now=now)
            existing_lease = coord.get_lease(tid)
            if existing_lease is not None and existing_lease.agent_id == args.agent and existing_lease.status == TaskStatus.IN_PROGRESS:
                with contextlib.suppress(LeaseConflictError):
                    _with_coord_offline_fallback(
                        coord,
                        lambda: coord.heartbeat(
                            tid,
                            args.agent,
                            ttl_sec=ttl_sec,
                            increment_iteration=bool(args.iteration),
                            error_sig=args.error_sig,
                            note=args.note or "",
                        ),
                    )

        persist_state(root, state, tasks_doc, now=now)
        append_event(
            root,
            "ITERATION_LOGGED" if args.iteration else "HEARTBEAT",
            {"task_id": tid, "agent_id": args.agent, "iterations": ts["iterations"], "note": args.note or ""},
            now=now,
        )

    print(json.dumps({"ok": True, "task_id": tid, "iterations": ts["iterations"], "expires_at": lease["expires_at"]}))
    return 0


def escalate_or_block_task(
    root: pathlib.Path,
    state: dict[str, Any],
    task: dict[str, Any],
    routing_doc: dict[str, Any],
    reason: str,
    error_sig: str | None,
    now: dt.datetime,
    *,
    sync_coordinator: bool = True,
) -> dict[str, Any]:
    tid = task["id"]
    ts = state["tasks"][tid]
    lease = ts.get("lease")
    if lease and lease.get("worktree_path"):
        cleanup_git_worktree(root, lease["worktree_path"])
        append_event(root, "WORKTREE_CLEANED", {"task_id": tid, "worktree": lease["worktree_path"]}, now=now)

    will_escalate = ts["attempt"] < task["max_attempts"]
    if sync_coordinator and _should_sync_coordinator(root, lease):
        coord = _coordinator(root, now=now)
        release_agent = (lease or {}).get("agent_id") or "*"
        target_status = TaskStatus.FAILED if will_escalate else TaskStatus.BLOCKED
        with contextlib.suppress(LeaseConflictError):
            _with_coord_offline_fallback(
                coord,
                lambda: coord.release(tid, release_agent, status=target_status, reason=reason, preserve_work=True),
            )

    ts["error_history"].append(
        {
            "ts": iso_format(now),
            "attempt": ts["attempt"],
            "effort": ts["current_effort"],
            "models": ts["current_models"],
            "reason": reason,
            "error_sig": error_sig,
        }
    )
    ts["lease"] = None
    ts["iterations"] = 0
    ts["consecutive_error_sigs"] = []
    clear_grant(root, tid)

    if will_escalate:
        next_attempt = ts["attempt"] + 1
        next_effort = compute_escalated_effort(routing_doc, ts["base_effort"], next_attempt)
        cfg = _capability_config(root)
        next_capability, next_models = resolve_models_for_task(routing_doc, task, next_attempt, next_effort, cfg=cfg)
        router = _capability_router(root, config=cfg)
        base_level = task_base_capability(task, cfg)
        prior_sigs = [str(e["error_sig"]) for e in ts["error_history"] if e.get("error_sig")]
        esc_plan = router.build_escalation_plan(
            next_attempt,
            base_level,
            error_sigs=prior_sigs,
            stderr_tail=reason,
        )
        ts["attempt"] = next_attempt
        ts["current_effort"] = next_effort
        ts["current_capability"] = next_capability
        ts["current_models"] = next_models
        ts["escalation_stage"] = {
            "stage": esc_plan.stage,
            "mode": esc_plan.mode,
            "label": esc_plan.label,
            "effective_level": esc_plan.effective_level,
        }
        ts["status"] = "pending"
        append_event(
            root,
            "TASK_ESCALATED",
            {
                "task_id": tid,
                "next_attempt": next_attempt,
                "next_effort": next_effort,
                "next_capability": next_capability,
                "next_models": next_models,
                "escalation_stage": esc_plan.stage,
                "escalation_mode": esc_plan.mode,
                "reason": reason,
            },
            now=now,
        )
        return {
            "action": "escalated",
            "next_attempt": next_attempt,
            "next_effort": next_effort,
            "next_capability": next_capability,
            "next_models": next_models,
            "escalation": {
                "stage": esc_plan.stage,
                "mode": esc_plan.mode,
                "label": esc_plan.label,
                "directives": list(esc_plan.directives),
            },
        }
    else:
        ts["status"] = "blocked"
        ts["blocked_reason"] = reason
        sync_board_status(root, tid, "blocked")
        append_event(
            root,
            "TASK_BLOCKED",
            {"task_id": tid, "attempts": ts["attempt"], "reason": reason},
            now=now,
        )
        return {"action": "blocked", "attempts": ts["attempt"], "reason": reason}


def cmd_reap_stale(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    reaped: list[dict[str, Any]] = []

    with harness_lock(root):
        state, tasks_doc, routing_doc = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        reaped_ids: set[str] = set()

        for tid, ts in state["tasks"].items():
            if ts["status"] != "in_progress" or not ts.get("lease"):
                continue
            lease = ts["lease"]
            exp = parse_iso(lease.get("expires_at"))
            hard = parse_iso(lease.get("hard_deadline"))
            reason = None
            if hard and now > hard:
                reason = f"Hard timeout exceeded ({lease['hard_deadline']})"
            elif exp and now > exp:
                reason = f"Stale heartbeat lock expired ({lease['expires_at']})"
            if not reason:
                continue

            entry = {"task_id": tid, "agent_id": lease.get("agent_id"), "reason": reason}
            if not args.dry_run:
                append_event(root, "STALE_LOCK_REAPED", entry, now=now)
                outcome = escalate_or_block_task(root, state, tasks_by_id[tid], routing_doc, reason, "STALE_LOCK", now)
                entry["outcome"] = outcome
            reaped.append(entry)
            reaped_ids.add(tid)

        if _git_repo(root) or _has_explicit_coordinator_uri(root):
            coord = _coordinator(root, now=now)
            if args.dry_run:
                for rec in coord.list_leases():
                    if rec.task_id in reaped_ids or rec.status not in (TaskStatus.RESERVED, TaskStatus.IN_PROGRESS):
                        continue
                    exp = parse_iso(rec.expires_at)
                    hard = parse_iso(rec.hard_deadline)
                    if (hard and now >= hard) or (exp and now >= exp):
                        reaped.append({
                            "task_id": rec.task_id,
                            "agent_id": rec.agent_id,
                            "reason": f"Stale coordinator lease expired ({rec.expires_at or rec.hard_deadline})",
                        })
            else:
                for rec in _with_coord_offline_fallback(coord, lambda: coord.reap_stale(iso_format(now))):
                    if rec.task_id not in reaped_ids:
                        entry = {
                            "task_id": rec.task_id,
                            "agent_id": rec.agent_id,
                            "reason": f"Stale coordinator lease reaped ({rec.expires_at or rec.hard_deadline})",
                        }
                        append_event(root, "STALE_LOCK_REAPED", entry, now=now)
                        reaped.append(entry)

        if reaped and not args.dry_run:
            persist_state(root, state, tasks_doc, now=now)

    print(json.dumps({"reaped_count": len(reaped), "dry_run": args.dry_run, "reaped": reaped}, indent=2))
    return 0


def build_verification_receipt(
    root: pathlib.Path,
    task: dict[str, Any],
    exec_cwd: pathlib.Path,
    agent: str,
    attempt: int,
    claimed_at: str,
    *,
    cmd_timeout: int | None = None,
    keep_going: bool = False,
    now_override: str | None = None,
) -> dict[str, Any]:
    """Run `verify_commands` + the committed/uncommitted owned_paths boundary check and build a signed receipt.

    Shared by `cli.py verify` and the headless runner path (`run-task`/`run-wave`) so both produce
    byte-compatible receipts that `complete`/`merge` accept.
    """
    commands = list(task["verify_commands"])
    results: list[dict[str, Any]] = []
    all_passed = True
    for cmd in commands:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(exec_cwd),
                capture_output=True,
                text=True,
                timeout=cmd_timeout,
            )
            dur_ms = int((time.monotonic() - t0) * 1000)
            rc = proc.returncode
            stdout_tail = proc.stdout[-2000:] if proc.stdout else ""
            stderr_tail = proc.stderr[-2000:] if proc.stderr else ""
        except subprocess.TimeoutExpired as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            rc = 124
            stdout_tail = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))[-2000:]
            stderr_tail = f"Command timed out after {cmd_timeout}s"

        results.append(
            {
                "command": cmd,
                "exit_code": rc,
                "duration_ms": dur_ms,
                "stdout_tail": stdout_tail,
                "stderr_tail": stderr_tail,
            }
        )
        if rc != 0:
            all_passed = False
            if not keep_going:
                break

    boundary_errors = committed_boundary_violations(root, exec_cwd, task["owned_paths"])
    if boundary_errors:
        all_passed = False
        results.append({"command": "<harness: committed + uncommitted owned_paths boundary>", "exit_code": 3,
                        "duration_ms": 0, "stdout_tail": "", "stderr_tail": "; ".join(boundary_errors)})

    verified_now = utc_now(now_override)
    receipt: dict[str, Any] = {
        "task_id": task["id"],
        "attempt": attempt,
        "agent_id": agent,
        "claimed_at": claimed_at,
        "verified_at": iso_format(verified_now),
        "cwd": str(exec_cwd),
        "commands": commands,
        "results": results,
        "passed": all_passed,
    }
    receipt.update(tree_binding(exec_cwd))
    receipt["digest"] = receipt_digest(receipt)
    receipt["hmac"] = receipt_hmac(root, receipt)

    return receipt


def cmd_verify(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1
        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        lease = ts.get("lease")
        if ts["status"] != "in_progress" or not lease or lease.get("agent_id") != args.agent:
            print(f"Agent '{args.agent}' does not hold active lease for {tid}", file=sys.stderr)
            return 2

        attempt = ts["attempt"]
        claimed_at = lease["claimed_at"]
        if lease.get("worktree_path"):
            assigned_wt = resolve_worktree_path(root, lease["worktree_path"])
            try:
                exec_cwd = sec.lock_verify_cwd(
                    assigned_wt,
                    requested_cwd=args.cwd,
                    expected_branch=lease.get("branch"),
                )
            except sec.SecurityViolation as exc:
                print(f"HARD GATE REJECTED: {exc}", file=sys.stderr)
                return 3
        else:
            if args.cwd is not None and pathlib.Path(args.cwd).resolve() != root.resolve():
                print(
                    f"HARD GATE REJECTED: CWD_LOCKED: verify must run in assigned workspace {root}, not {args.cwd}",
                    file=sys.stderr,
                )
                return 3
            exec_cwd = root
        commands = list(task["verify_commands"])
        append_event(root, "VERIFY_STARTED", {"task_id": tid, "agent_id": args.agent, "attempt": attempt, "cwd": str(exec_cwd)}, now=now)

    # Execute verification commands OUTSIDE the global harness lock so other parallel subagents are never blocked!
    receipt = build_verification_receipt(root, task, exec_cwd, args.agent, attempt, claimed_at,
                                         cmd_timeout=args.cmd_timeout, keep_going=args.keep_going, now_override=args.now)
    all_passed = bool(receipt["passed"])
    results = receipt["results"]
    verified_now = utc_now(args.now)

    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=verified_now)
        ts = state["tasks"][tid]
        # Only update if same lease still active
        if ts.get("lease") and ts["lease"].get("agent_id") == args.agent and ts["lease"].get("claimed_at") == claimed_at:
            rpath = receipt_path_for(root, tid, attempt)
            atomic_write_json(rpath, receipt)
            ts["last_verification"] = {
                "attempt": attempt,
                "passed": all_passed,
                "verified_at": receipt["verified_at"],
                "receipt": str(display_path(rpath, root)),
                "exit_codes": [r["exit_code"] for r in results],
            }
            # Renew heartbeat automatically on verify
            ts["lease"]["last_heartbeat"] = iso_format(verified_now)
            persist_state(root, state, tasks_doc, now=verified_now)
            append_event(
                root,
                "VERIFY_PASSED" if all_passed else "VERIFY_FAILED",
                {
                    "task_id": tid,
                    "agent_id": args.agent,
                    "attempt": attempt,
                    "exit_codes": [r["exit_code"] for r in results],
                },
                now=verified_now,
            )

    print(json.dumps(receipt, indent=2, ensure_ascii=False))
    return 0 if all_passed else 1


def cmd_complete(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1

        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        lease = ts.get("lease")
        if ts["status"] != "in_progress" or not lease or lease.get("agent_id") != args.agent:
            print(f"HARD GATE REJECTED: Agent '{args.agent}' does not hold active lease for {tid}.", file=sys.stderr)
            return 3

        attempt = ts["attempt"]
        rpath = receipt_path_for(root, tid, attempt)
        if not rpath.exists():
            print(
                f"HARD GATE REJECTED: No objective verification receipt found at {display_path(rpath, root)}. "
                f"Textual completion claims are forbidden; run `verify {tid} --agent {args.agent}` first.",
                file=sys.stderr,
            )
            return 3

        receipt = load_json(rpath)
        expected_digest = receipt_digest(receipt)
        if receipt.get("digest") != expected_digest:
            print("HARD GATE REJECTED: Verification receipt digest mismatch (tampered receipt).", file=sys.stderr)
            return 3
        if not receipt.get("passed"):
            print("HARD GATE REJECTED: Latest verification receipt did not pass (non-zero exit code).", file=sys.stderr)
            return 3
        exec_cwd = resolve_worktree_path(root, lease["worktree_path"]) if lease.get("worktree_path") else root
        binding_problem = receipt_binding_problem(root, receipt, exec_cwd)
        if binding_problem:
            print(f"HARD GATE REJECTED: {binding_problem}", file=sys.stderr)
            return 3
        if receipt.get("agent_id") != args.agent or receipt.get("claimed_at") != lease["claimed_at"]:
            print("HARD GATE REJECTED: Verification receipt belongs to a different lease/agent.", file=sys.stderr)
            return 3
        verified_dt = parse_iso(receipt.get("verified_at"))
        claimed_dt = parse_iso(lease["claimed_at"])
        if not verified_dt or not claimed_dt or verified_dt < claimed_dt:
            print("HARD GATE REJECTED: Verification receipt predates current claim.", file=sys.stderr)
            return 3
        if receipt.get("commands") != task["verify_commands"] or len(receipt.get("results", [])) != len(task["verify_commands"]):
            print("HARD GATE REJECTED: Receipt commands do not match task verify_commands.", file=sys.stderr)
            return 3
        if any(r.get("exit_code") != 0 for r in receipt["results"]):
            print("HARD GATE REJECTED: One or more verification commands failed.", file=sys.stderr)
            return 3

        # Ownership boundary enforcement when git is active
        if not args.skip_ownership_check:
            violations = check_git_owned_boundaries(exec_cwd, task["owned_paths"]) + committed_boundary_violations(root, exec_cwd, task["owned_paths"])
            if violations:
                print(
                    f"HARD GATE REJECTED: Modified files outside owned_paths for {tid}: {violations}",
                    file=sys.stderr,
                )
                return 3

        worktree_info = {"worktree_path": lease.get("worktree_path"), "branch": lease.get("branch")}
        no_worktree_claim = bool(lease.get("no_worktree") or not lease.get("worktree_path"))
        if _should_sync_coordinator(root, lease):
            coord = _coordinator(root, now=now)
            existing_lease = coord.get_lease(tid)
            if existing_lease is not None and existing_lease.agent_id == args.agent and existing_lease.status == TaskStatus.IN_PROGRESS:
                typed_receipt = VerificationReceipt(
                    task_id=tid,
                    agent_id=args.agent,
                    attempt=attempt,
                    verified_at=str(receipt.get("verified_at") or iso_format(now)),
                    head_sha=str(receipt.get("head_sha") or ""),
                    tree_sha=str(receipt.get("tree_sha") or ""),
                    commands=tuple(receipt.get("commands") or ()),
                    passed=bool(receipt.get("passed")),
                    exit_codes=tuple(int(r.get("exit_code", 0)) for r in (receipt.get("results") or ())),
                    worktree_path=str(exec_cwd),
                    hmac_sha256=str(receipt.get("hmac") or ""),
                    summary=args.summary or "",
                )
                _with_coord_offline_fallback(coord, lambda: coord.mark_verified(tid, args.agent, typed_receipt))

        ts["status"] = "done"
        ts["summary"] = args.summary or ""
        ts["completed_at"] = iso_format(now)
        ts["lease"] = None
        if worktree_info["worktree_path"]:
            ts["completed_worktree"] = worktree_info
            ts.pop("completed_no_worktree", None)
        elif no_worktree_claim:
            ts["completed_no_worktree"] = True

        persist_state(root, state, tasks_doc, now=now)
        sync_board_status(root, tid, "verified")
        append_event(
            root,
            "TASK_COMPLETED",
            {
                "task_id": tid,
                "agent_id": args.agent,
                "attempt": attempt,
                "receipt": str(display_path(rpath, root)),
                "summary": ts["summary"],
            },
            now=now,
        )

    print(json.dumps({"completed": True, "task_id": tid, "attempt": attempt, "receipt": str(display_path(rpath, root))}, indent=2))
    return 0


def cmd_fail(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, routing_doc = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1

        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        lease = ts.get("lease")
        if ts["status"] != "in_progress" or not lease or (not args.force and lease.get("agent_id") != args.agent):
            print(f"Agent '{args.agent}' does not hold active lease for {tid}", file=sys.stderr)
            return 2

        outcome = escalate_or_block_task(root, state, task, routing_doc, args.reason, args.error_sig, now)
        persist_state(root, state, tasks_doc, now=now)

    print(json.dumps({"task_id": tid, **outcome}, indent=2))
    return 0


def cmd_unblock(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, routing_doc = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1
        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        if ts["status"] != "blocked":
            print(f"Task {tid} is not blocked (status: {ts['status']})", file=sys.stderr)
            return 2
        effort = args.effort or ts["current_effort"]
        cfg = _capability_config(root) if routing_doc.get("_source") != "routing_json" else None
        unblock_task = dict(task)
        if args.effort:
            unblock_task["effort"] = effort
            unblock_task["capability"] = {"low": "L2", "medium": "L3", "high": "L4"}.get(effort, "L3")
        eff_cap, models = resolve_models_for_task(routing_doc, unblock_task, 1, effort, cfg=cfg)
        ts["status"] = "pending"
        ts["attempt"] = 1
        ts["current_effort"] = effort
        ts["current_capability"] = eff_cap
        ts["current_models"] = models
        ts["blocked_reason"] = None
        ts.pop("escalation_stage", None)
        clear_grant(root, tid)
        persist_state(root, state, tasks_doc, now=now)
        sync_board_status(root, tid, "pending")
        append_event(root, "TASK_UNBLOCKED", {"task_id": tid, "effort": effort, "note": args.note or ""}, now=now)
    print(f"Task {tid} unblocked and re-queued at effort={effort}.")
    return 0


def _collect_prior_diagnostics(root: pathlib.Path, tid: str, ts: dict[str, Any]) -> tuple[list[str], str, str]:
    """Gather prior error signatures, failed verification stderr tail, and branch diff summary for stage 2-3 escalation."""
    error_sigs: list[str] = []
    for err in ts.get("error_history") or []:
        sig = err.get("error_sig")
        if sig:
            error_sigs.append(str(sig))

    stderr_parts: list[str] = []
    attempt = int(ts.get("attempt") or 1)
    if attempt >= 2:
        prev_rpath = receipt_path_for(root, tid, attempt - 1)
        if prev_rpath.is_file():
            try:
                prev_receipt = load_json(prev_rpath)
                for res in prev_receipt.get("results") or []:
                    if res.get("exit_code") != 0:
                        tail = (res.get("stderr_tail") or res.get("stdout_tail") or "").strip()
                        if tail:
                            stderr_parts.append(f"[{res.get('command')}] {tail[-600:]}")
            except Exception:
                pass
        if not stderr_parts and ts.get("error_history"):
            last_reason = str(ts["error_history"][-1].get("reason") or "").strip()
            if last_reason:
                stderr_parts.append(last_reason)

    diff_summary = ""
    if attempt >= 2 and _git_repo(root):
        branch = f"task/{tid.lower()}"
        if run_git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            protected = load_governance(root).get("protected_branch", "main")
            if run_git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{protected}").returncode == 0:
                diff_res = run_git(root, "diff", "--stat", f"{protected}...{branch}")
                if diff_res.returncode == 0 and diff_res.stdout.strip():
                    diff_summary = "\n".join(diff_res.stdout.strip().splitlines()[:20])

    return error_sigs, "\n".join(stderr_parts), diff_summary


def cmd_dispatch_prompt(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        state, tasks_doc, routing_doc = load_or_init_state(root, now=now)
    tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
    tid = args.task_id
    if tid not in tasks_by_id:
        print(f"Unknown task: {tid}", file=sys.stderr)
        return 1

    task = tasks_by_id[tid]
    ts = state["tasks"][tid]
    eco = args.ecosystem
    cfg = _capability_config(root)
    router = _capability_router(root, config=cfg)
    base_level = task_base_capability(task, cfg)
    effective_level = cap.escalated_level(base_level, ts["attempt"])

    session_spec = getattr(args, "session", None)
    allow_overcost = _allow_overcost(args)
    live_gate = _has_live_session_signal(session_spec=session_spec, runtime=eco)

    grant_id: str | None = None
    single_model = len(cap.default_selectors_for_runtime(eco)) <= 1
    if live_gate:
        live_session = _build_live_session(root, runtime=eco, session_spec=session_spec, config=cfg)
        single_model = len(live_session.selectors) <= 1
        decision = router.evaluate_dispatch(
            _task_dict_to_spec(task),
            live_session,
            task_id=tid,
            attempt=ts["attempt"],
            allow_overcost=allow_overcost,
            now=now,
        )
        if not decision.allowed:
            print(f"CAPABILITY GATE BLOCKED ({decision.code}): {decision.reason}", file=sys.stderr)
            return decision.exit_code
        model = decision.selector or "inherit"
        effort_display = decision.resolved_effort or ts["current_effort"]
        if decision.grant is not None:
            with harness_lock(root):
                persist_grant(root, decision.grant)
            grant_id = decision.grant.grant_id
    else:
        model = model_for_runtime(ts, eco, routing_doc=routing_doc, level=effective_level, cfg=cfg)
        effort_display = (
            cap.default_selector_for_level(eco, effective_level, cfg).effort
            if routing_doc.get("_source") != "routing_json"
            else ts["current_effort"]
        )

    agent_id = args.agent or f"{eco}-{tid.lower()}-att{ts['attempt']}"
    prior_sigs, prior_stderr, prior_diff = _collect_prior_diagnostics(root, tid, ts)
    esc_plan = router.build_escalation_plan(
        ts["attempt"],
        base_level,
        error_sigs=prior_sigs,
        stderr_tail=prior_stderr,
        diff_summary=prior_diff,
        single_model_runtime=single_model,
    )

    claim_cmd = f"{CLI_CMD} claim {tid} --agent {agent_id} --ecosystem {eco}"
    if session_spec:
        claim_cmd += f" --session {session_spec}"
    if allow_overcost:
        claim_cmd += " --allow-overcost"
    if grant_id:
        claim_cmd += f" --grant {grant_id}"

    lines = [
        f"# Subagent Assignment — {tid}: {task['title']}",
        "",
        f"- **Ecosystem:** `{eco}`",
        f"- **Recommended Model:** `{model}` (effort: `{effort_display}` | capability: `{effective_level}`)",
        *([f"- **Dispatch Grant:** `{grant_id}`"] if grant_id else []),
        f"- **Attempt:** `{ts['attempt']}/{task['max_attempts']}` (escalation stage `{esc_plan.stage}/3`: `{esc_plan.label}`)",
        f"- **Agent ID:** `{agent_id}`",
        f"- **Kind:** `{task.get('kind', 'feature')}`",
        *([f"- **Request:** {task['request']}"] if task.get("request") else []),
        f"- **Plan Specification:** `{task['plan_doc']}`",
        f"- **Limits:** timeout `{task['timeout_sec']}s` | heartbeat TTL `{task['heartbeat_ttl_sec']}s` | max iterations `{task['max_iterations']}`",
        "",
        "## Strict File Ownership",
        "- **Owned (Writable) Paths — ONLY edit files matching these patterns:**",
        *[f"  - `{p}`" for p in task["owned_paths"]],
        "- **Read-Only Reference Paths:**",
        *[f"  - `{p}`" for p in task.get("readonly_paths", [])],
        "",
        "## Definition of Done (Objective)",
        *[f"- [ ] {d}" for d in task["dod"]],
        "",
        "## Mandatory Verification Commands",
        *[f"- `{c}`" for c in task["verify_commands"]],
        "",
        esc_plan.prompt_block,
        "",
    ]

    if ts["error_history"]:
        lines.extend([
            "## Prior Attempt Failures (Escalated Context)",
            "Avoid repeating previous root causes:",
        ])
        for err in ts["error_history"]:
            lines.append(f"- Attempt {err['attempt']} ({err['effort']}): `{err['reason']}` (sig: `{err.get('error_sig')}`)")
        lines.append("")

    lines.extend([
        "## Mandatory Execution Protocol",
        "1. Claim lock immediately before touching any file:",
        f"   `{claim_cmd}`",
        "   (If a `worktree_path` is returned, perform all edits and commands inside that directory.)",
        f"2. Read `{task['plan_doc']}` and referenced architecture/spec files.",
        "3. Implement strictly within `owned_paths`. Send heartbeat every cycle (at least every 90–120s):",
        f"   `{CLI_CMD} heartbeat {tid} --agent {agent_id} --iteration --note \"<short progress>\"`",
        "   If you hit a repeated error, pass `--error-sig \"<short_code>\"`. If exit code is `4` (loop/limit), STOP and run step 6.",
        "4. Run objective verification gate (NEVER claim completion by prose alone):",
        f"   `{CLI_CMD} verify {tid} --agent {agent_id}`",
        "5. ONLY after `verify` exits `0`, release lock and mark complete:",
        f"   `{CLI_CMD} complete {tid} --agent {agent_id} --summary \"<concise factual summary>\"`",
        "6. If blocked or verification cannot pass, fail cleanly to trigger escalation:",
        f"   `{CLI_CMD} fail {tid} --agent {agent_id} --reason \"<root cause>\" --error-sig \"<short_code>\"`",
    ])
    print("\n".join(lines))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root)
    if args.json:
        print(json.dumps(state, indent=2, ensure_ascii=False))
    else:
        print(render_status_markdown(state, tasks_doc))
    return 0


def cmd_state_dir(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    print(state_dir(root))
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    epath = state_file(root, EVENTS_FILE_NAME)
    if not epath.exists():
        print("No events logged yet.")
        return 0
    lines = epath.read_text(encoding="utf-8").splitlines()
    for line in lines[-args.tail :]:
        print(line)
    return 0


# ---------------------------------------------------------------------------
# Governance: work intake, merge, audit & commit guard
# ---------------------------------------------------------------------------

GOVERNANCE_FILE_NAME = "governance.json"

DEFAULT_GOVERNANCE: dict[str, Any] = {
    "protected_branch": "main",
    "enforcement": "strict",
    "audit_since": None,
    "guarded_paths": [
        "src/**",
        "scripts/**",
        ".harness/config.json",
        ".harness/governance.json",
        ".harness/capabilities.json",
        ".githooks/**",
        "AGENTS.md",
        "CLAUDE.md",
        ".agents/**",
        ".claude/**",
        ".github/**",
        ".gitignore",
    ],
    "orchestrator_paths": [
        ".harness/tasks.json", ".harness/state.json", ".harness/STATUS.md",
        ".harness/events.jsonl", ".harness/receipts/**", ".harness/local.json",
        "docs/plans/**", "docs/tasks/**",
    ],
    "exemptions": [],
}

INTAKE_HINT = (
    f"Register the work first: `{CLI_CMD} add-task ...` -> `claim` -> `verify` -> "
    f"`complete` -> `merge` (run `{CLI_CMD} protocol` for section 0 'Work Intake')."
)


def load_governance(root: pathlib.Path) -> dict[str, Any]:
    gov = json.loads(json.dumps(DEFAULT_GOVERNANCE))
    lay = resolve_layout(root)
    if lay is not None:
        cfg_gov = lay.config.get("governance")
        if isinstance(cfg_gov, dict):
            for key in ("protected_branch", "enforcement", "audit_since", "guarded_paths", "respect_existing_hooks"):
                if key in cfg_gov and cfg_gov[key] is not None:
                    gov[key] = cfg_gov[key]
    gov_path = lay.governance_path if lay is not None else (root / HARNESS_DIR_NAME / GOVERNANCE_FILE_NAME)
    if not gov_path.exists():
        fallback = root / HARNESS_DIR_NAME / GOVERNANCE_FILE_NAME
        if fallback.exists():
            gov_path = fallback
    if gov_path.exists():
        gov.update(load_json(gov_path))
    enf = str(gov.get("enforcement") or (lay.enforcement if lay is not None else "strict")).strip().lower()
    gov["enforcement"] = enf if enf in layout_core.ENFORCEMENT_MODES else "strict"
    return gov


def run_git(cwd: pathlib.Path, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res


def main_checkout_root(root: pathlib.Path) -> pathlib.Path:
    """Primary worktree of the repository (parent of the common .git dir), even when called from a task worktree."""
    res = run_git(root, "rev-parse", "--git-common-dir")
    if res.returncode != 0:
        return root
    common = pathlib.Path(res.stdout.strip())
    if not common.is_absolute():
        common = (root / common).resolve()
    return common.parent


def matches_any(rel_path: str, patterns: list[str]) -> bool:
    return any(path_matches_pattern(rel_path, pat) for pat in patterns)


def is_guarded_path(rel_path: str, gov: dict[str, Any]) -> bool:
    rel = normalize_pattern(rel_path)
    if rel.startswith(f"{WORKTREES_DIR_NAME}/"):
        return False
    if matches_any(rel, gov.get("orchestrator_paths", [])):
        return False
    return matches_any(rel, gov.get("guarded_paths", []))


def next_task_id(tasks: list[dict[str, Any]]) -> str:
    nums = [int(m.group(1)) for t in tasks if (m := re.fullmatch(r"T(\d+)", str(t.get("id", ""))))]
    n = (max(nums) + 1) if nums else 1
    return f"T{n:02d}"


def plan_section_regex(tid: str) -> re.Pattern[str]:
    return re.compile(r"^#+ .*Task `" + re.escape(tid) + r"`", re.MULTILINE)


def render_plan_stub(task: dict[str, Any]) -> str:
    lines = [
        f"## Task `{task['id']}` — {task['title']}",
        "",
        f"- **Kind:** `{task.get('kind', 'feature')}` · **Effort:** `{task['effort']}`",
    ]
    if task.get("request"):
        lines.append(f"- **Request:** \"{task['request']}\"")
    lines.append("- **Owned Paths:** " + ", ".join(f"`{p}`" for p in task["owned_paths"]))
    lines.append("- **Verification:** " + " · ".join(f"`{c}`" for c in task["verify_commands"]))
    lines.append("- **Definition of Done:**")
    lines.extend(f"  - {d}" for d in task["dod"])
    return "\n".join(lines) + "\n"


def cmd_add_task(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    with harness_lock(root):
        tasks_doc, routing_doc = load_tasks_and_routing(root)
        tasks = tasks_doc.setdefault("tasks", [])
        tid = args.id or next_task_id(tasks)
        if any(t.get("id") == tid for t in tasks):
            print(f"[ERROR] Task id already exists: {tid}", file=sys.stderr)
            return 1
        phase = args.phase or (tasks[-1]["phase"] if tasks else "phase-1")
        hotfix = args.kind == "hotfix"
        try:
            models = resolve_models_for_effort(routing_doc, args.effort)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        task: dict[str, Any] = {
            "id": tid,
            "phase": phase,
            "title": args.title,
            "kind": args.kind,
        }
        if args.request:
            task["request"] = args.request
        task.update({
            "plan_doc": normalize_pattern(args.plan_doc),
            "depends_on": list(args.depends_on or []),
            "effort": args.effort,
            "capability": getattr(args, "capability", None) or {"low": "L2", "medium": "L3", "high": "L4"}.get(args.effort, "L3"),
            "models": models,
            "owned_paths": [normalize_pattern(p) for p in args.owned],
            "readonly_paths": list(args.readonly or []),
            "exclusive_resources": list(getattr(args, "exclusive_resource", None) or []),
            "isolation": "auto",
            "timeout_sec": args.timeout_sec or (600 if hotfix else 900),
            "heartbeat_ttl_sec": 240,
            "max_iterations": args.max_iterations or (8 if hotfix else 10),
            "max_attempts": 3,
            "verify_commands": list(args.verify),
            "dod": list(args.dod),
        })
        new_doc = dict(tasks_doc)
        new_doc["tasks"] = [*tasks, task]
        errors = validate_plan_docs(new_doc, routing_doc)
        if errors:
            for e in errors:
                print(f"[ERROR] {e}", file=sys.stderr)
            print("add-task aborted: nothing was written.", file=sys.stderr)
            return 1

        lay = resolve_layout(root)
        hdir = _harness_home(root, lay)
        plan_path = _resolve_plan_doc_path(root, task["plan_doc"], layout=lay)
        plan_text = plan_path.read_text(encoding="utf-8") if plan_path.exists() else ""
        stub_appended = not plan_section_regex(tid).search(plan_text)
        if args.dry_run:
            print(json.dumps({"dry_run": True, "task": task, "plan_stub_appended": stub_appended}, indent=2, ensure_ascii=False))
            return 0

        if stub_appended:
            if not plan_text or plan_text.endswith("\n\n"):
                sep = ""
            else:
                sep = "\n" if plan_text.endswith("\n") else "\n\n"
            atomic_write_text(plan_path, plan_text + sep + render_plan_stub(task))
        legacy_tasks_file = hdir / TASKS_FILE_NAME
        if not legacy_tasks_file.exists():
            legacy_tasks_file = root / HARNESS_DIR_NAME / TASKS_FILE_NAME
        if legacy_tasks_file.exists() and not _has_explicit_board_uri(root):
            atomic_write_json(legacy_tasks_file, new_doc)
        if _board_active(root) or (lay is not None and not legacy_tasks_file.exists()):
            board_for(root).save_task(legacy_task_to_spec(task))
        state, synced_doc, _ = load_or_init_state(root, now=now)
        persist_state(root, state, synced_doc, now=now)
        append_event(
            root,
            "TASK_REGISTERED",
            {"task_id": tid, "kind": args.kind, "effort": args.effort, "plan_doc": task["plan_doc"], "request": args.request or ""},
            now=now,
        )
    print(json.dumps({"registered": True, "plan_stub_appended": stub_appended, "task": task}, indent=2, ensure_ascii=False))
    return 0


def latest_receipt_check(root: pathlib.Path, tid: str, ts: dict[str, Any], *, require_hmac: bool = False) -> str | None:
    """Return None when the current attempt has a passing, untampered receipt; else an error message."""
    rpath = receipt_path_for(root, tid, ts.get("attempt", 1))
    if not rpath.exists():
        return f"no receipt at {display_path(rpath, root)}"
    try:
        receipt = load_json(rpath)
    except Exception as exc:  # pragma: no cover - defensive
        return f"unreadable receipt {display_path(rpath, root)}: {exc}"
    if receipt.get("digest") != receipt_digest(receipt):
        return f"receipt digest mismatch in {display_path(rpath, root)}"
    if (require_hmac or "hmac" in receipt) and not hmac_matches(root, receipt):
        return f"receipt HMAC mismatch in {display_path(rpath, root)} (forged or signed with another secret)"
    results = receipt.get("results") or []
    if not receipt.get("passed") or not results or any(r.get("exit_code") != 0 for r in results):
        return f"receipt {display_path(rpath, root)} did not pass"
    return None


def delete_merged_task_branch(
    root: pathlib.Path,
    branch: str,
    *,
    local_only: bool = False,
) -> dict[str, Any]:
    """Delete the merged local `task/<id>` branch and, unless `local_only=True`, its remote twin.

    Never raises: remote failures are reported via the `warning` key only.
    """
    result: dict[str, Any] = {"local": False, "remote": False, "warning": None}
    result["local"] = run_git(root, "branch", "-d", branch).returncode == 0
    if local_only:
        return result
    remotes = run_git(root, "remote").stdout.split()
    if not remotes:
        return result
    remote = "origin" if "origin" in remotes else remotes[0]
    try:
        probe = run_git(root, "ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{branch}")
        if probe.returncode == 2:  # reachable, branch was never pushed (or already gone)
            return result
        if probe.returncode != 0:
            result["warning"] = f"could not query remote '{remote}' for {branch}: {probe.stderr.strip()}"
            return result
        res = run_git(root, "push", remote, "--delete", branch)
        if res.returncode == 0:
            result["remote"] = True
        else:
            result["warning"] = f"failed to delete remote branch {remote}/{branch}: {res.stderr.strip()}"
    except Exception as exc:  # remote cleanup must never fail the merge
        result["warning"] = f"remote branch cleanup error for {branch}: {exc}"
    return result


def cmd_merge(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    lay = resolve_layout(root)
    trailer_mode = lay.trailers if lay is not None else "commit"
    is_stealth = bool(lay is not None and lay.is_stealth)
    local_only = bool(lay is not None and lay.lease_sync == "local-only")
    gov = load_governance(root)
    into = args.into or gov.get("protected_branch", "main")
    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1
        task = tasks_by_id[tid]
        ts = state["tasks"][tid]
        if ts["status"] != "done":
            print(f"MERGE REJECTED: {tid} is not done (status: {ts['status']}).", file=sys.stderr)
            return 3
        problem = latest_receipt_check(root, tid, ts, require_hmac=True)
        if problem:
            print(f"MERGE REJECTED: {tid}: {problem}.", file=sys.stderr)
            return 3

        branch = f"task/{tid.lower()}"
        if run_git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
            print(f"MERGE REJECTED: branch {branch} does not exist.", file=sys.stderr)
            return 2
        cur = run_git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur != into:
            print(f"MERGE REJECTED: checkout {root} is on '{cur}', expected '{into}'.", file=sys.stderr)
            return 2
        # Harness bookkeeping files (state.json, STATUS.md, events.jsonl, ...) are always dirty after
        # `complete`; only non-orchestrator tracked changes block the merge.
        dirty = [
            ln for ln in run_git(root, "status", "--porcelain", "--untracked-files=no").stdout.splitlines()
            if len(ln) > 3 and not matches_any(ln[3:].strip().strip('"').split(" -> ")[-1], gov.get("orchestrator_paths", []))
        ]
        if dirty:
            print(f"MERGE REJECTED: {root} has uncommitted tracked changes:\n" + "\n".join(dirty), file=sys.stderr)
            return 2
        default_wt = str(lay.worktrees_dir / tid) if lay is not None else f"{WORKTREES_DIR_NAME}/{tid}"
        wt_rel = (ts.get("completed_worktree") or {}).get("worktree_path") or default_wt
        wt_dir = resolve_worktree_path(root, wt_rel)
        if wt_dir.exists():
            wt_dirty = [
                ln for ln in run_git(wt_dir, "status", "--porcelain").stdout.splitlines()
                if ln.strip() and not _is_managed_dep_symlink(wt_dir, ln[3:].strip().strip('"').split(" -> ")[-1])
            ]
            if wt_dirty:
                print(f"MERGE REJECTED: worktree {wt_rel} has uncommitted changes (commit them on {branch} first):\n" + "\n".join(wt_dirty), file=sys.stderr)
                return 2
        receipt = load_json(receipt_path_for(root, tid, ts.get("attempt", 1)))
        if not receipt.get("head_sha") or not receipt.get("tree_sha"):
            print(
                f"MERGE REJECTED: {tid}: verification receipt missing mandatory head_sha/tree_sha binding.",
                file=sys.stderr,
            )
            return 3
        branch_head = run_git(root, "rev-parse", f"{branch}^{{commit}}").stdout.strip()
        branch_tree = run_git(root, "rev-parse", f"{branch}^{{tree}}").stdout.strip()
        if receipt["tree_sha"] != branch_tree:
            print(f"MERGE REJECTED: {branch} tree {branch_tree[:10]} differs from verified tree {receipt['tree_sha'][:10]} (moved after verify).", file=sys.stderr)
            return 3
        if run_git(root, "merge-base", "--is-ancestor", receipt["head_sha"], branch_head).returncode != 0:
            print(
                f"MERGE REJECTED: {branch} head {branch_head[:10]} is not descended from verified head {receipt['head_sha'][:10]} (moved after verify).",
                file=sys.stderr,
            )
            return 3
        try:
            bad = sec.check_owned_boundaries(root, task["owned_paths"], into, head=branch, include_uncommitted=False).violations
        except Exception:
            bad = ()
        if bad:
            print(f"MERGE REJECTED: {branch} commits files outside owned_paths: {list(bad)}", file=sys.stderr)
            return 3
        ahead = run_git(root, "log", "--oneline", f"{into}..{branch}").stdout.splitlines()
        message = f"Merge {branch}: {task['title']}"
        capability_val = str(task.get("capability") or task.get("effort", ""))
        trailer_map: dict[str, str] = {
            "Harness-Task": tid,
            "Harness-Capability": capability_val,
        }
        if receipt.get("tree_sha"):
            trailer_map["Harness-Verified-Tree"] = str(receipt["tree_sha"])
        if receipt.get("hmac"):
            trailer_map["Harness-Receipt-HMAC"] = str(receipt["hmac"])

        extra_trailers = list(args.trailer or [])
        if trailer_mode == "commit":
            trailers = [f"{k}: {v}" for k, v in trailer_map.items() if v]
            message += "\n\n" + "\n".join(trailers + extra_trailers)
        elif extra_trailers:
            # external-ledger / git-notes: keep commit message clean of Harness-* trailers
            message += "\n\n" + "\n".join(extra_trailers)

        if args.dry_run:
            print(json.dumps({
                "dry_run": True,
                "task_id": tid,
                "branch": branch,
                "into": into,
                "commits": ahead,
                "message": message,
                "trailer_mode": trailer_mode,
            }, indent=2, ensure_ascii=False))
            return 0

        # Prepare optional tracked in-repo Markdown task file to fold `status: merged` into the single merge commit.
        # In stealth profiles (`in-repo-untracked`, `external-home`), NEVER stage or commit board files into Git.
        board = board_for(root) if _board_active(root) else None
        md_board_file: pathlib.Path | None = None
        md_rel: str | None = None
        prior_md_bytes: bytes | None = None
        if not is_stealth and isinstance(board, MarkdownBoardProvider) and board.get_task(tid) is not None:
            candidate_path = board.task_path(tid).resolve()
            try:
                md_rel = str(candidate_path.relative_to(root.resolve()))
                md_board_file = candidate_path
                prior_md_bytes = candidate_path.read_bytes()
            except ValueError:
                md_board_file = None
                md_rel = None

        # If `branch` itself modified `md_rel` AND working tree has unstaged `status: verified`, reset working tree copy first.
        if md_rel is not None:
            branch_touched = run_git(root, "diff", "--name-only", f"{into}...{branch}", "--", md_rel).stdout.strip()
            if branch_touched:
                run_git(root, "checkout", "--", md_rel)

        def _abort_merge() -> None:
            run_git(root, "merge", "--abort")
            if md_board_file is not None and prior_md_bytes is not None:
                with contextlib.suppress(OSError):
                    md_board_file.write_bytes(prior_md_bytes)

        res = run_git(root, "merge", "--no-ff", "--no-commit", branch)
        if res.returncode != 0:
            _abort_merge()
            print(f"MERGE FAILED (aborted): {res.stderr.strip() or res.stdout.strip()}", file=sys.stderr)
            return 1

        folded_board = False
        if isinstance(board, MarkdownBoardProvider) and md_rel is not None:
            existing_spec = board.get_task(tid)
            if existing_spec is not None:
                merged_spec = dataclasses.replace(existing_spec, status=TaskStatus.MERGED, merge_commit=None)
                board.save_task(merged_spec)
                add_res = run_git(root, "add", md_rel)
                if add_res.returncode != 0:
                    _abort_merge()
                    print(f"MERGE FAILED staging {md_rel} (aborted): {add_res.stderr.strip() or add_res.stdout.strip()}", file=sys.stderr)
                    return 1
                folded_board = True

        commit_res = run_git(root, "commit", "-m", message)
        if commit_res.returncode != 0:
            _abort_merge()
            print(f"MERGE COMMIT FAILED (aborted): {commit_res.stderr.strip() or commit_res.stdout.strip()}", file=sys.stderr)
            return 1

        merge_commit = run_git(root, "rev-parse", "HEAD").stdout.strip()
        if trailer_mode == "external-ledger":
            ledger_path = lay.external_ledger_path if lay is not None else (state_dir(root) / "ledger.jsonl")
            sec.record_external_ledger(
                ledger_path,
                commit_sha=merge_commit,
                task_id=tid,
                tree_sha=str(receipt.get("tree_sha") or ""),
                receipt_hmac=str(receipt.get("hmac") or ""),
                capability=capability_val,
            )
        elif trailer_mode == "git-notes":
            sec.write_git_note(root, merge_commit, trailer_map)

        if wt_dir.exists():
            cleanup_git_worktree(root, wt_rel)
        run_git(root, "worktree", "prune")
        deleted_branch = {"local": False, "remote": False, "warning": None}
        if getattr(args, "keep_branch", False):
            coord = _coordinator(root, now=now)
            if coord.get_lease(tid) is not None:
                with contextlib.suppress(Exception):
                    coord.mark_merged(tid, merge_commit)
        else:
            deleted_branch = delete_merged_task_branch(root, branch, local_only=local_only)
            if deleted_branch["warning"]:
                print(f"WARNING: {deleted_branch['warning']}", file=sys.stderr)
        ts["merged_at"] = iso_format(now)
        ts["merge_commit"] = merge_commit
        persist_state(root, state, tasks_doc, now=now)
        if not folded_board:
            sync_board_status(root, tid, "merged", merge_commit)
        append_event(
            root,
            "TASK_MERGED",
            {
                "task_id": tid,
                "branch": branch,
                "into": into,
                "merge_commit": merge_commit,
                "commits": len(ahead),
                "trailer_mode": trailer_mode,
            },
            now=now,
        )
    print(json.dumps({
        "merged": True,
        "task_id": tid,
        "branch": branch,
        "into": into,
        "merge_commit": merge_commit,
        "commits": ahead,
        "branch_deleted": deleted_branch,
        "trailer_mode": trailer_mode,
    }, indent=2, ensure_ascii=False))
    return 0


def collect_audit_findings(root: pathlib.Path) -> list[dict[str, Any]]:
    lay = resolve_layout(root)
    gov = load_governance(root)
    protected = gov.get("protected_branch", "main")
    trailer_mode = lay.trailers if lay is not None else "commit"
    ledger_path = lay.external_ledger_path if lay is not None else (state_dir(root) / "ledger.jsonl")
    enforcement = str(gov.get("enforcement") or (lay.enforcement if lay is not None else "strict")).strip().lower()
    if enforcement not in layout_core.ENFORCEMENT_MODES:
        enforcement = "strict"
    default_severity = "warning" if enforcement == "advisory" else "error"
    findings: list[dict[str, Any]] = []

    tasks_doc, _ = load_tasks_and_routing(root)
    state_path = state_file(root, STATE_FILE_NAME)
    state_tasks = load_json(state_path).get("tasks", {}) if state_path.exists() else {}
    known_ids = {t["id"].lower(): t["id"] for t in tasks_doc.get("tasks", [])}

    git_ok = shutil.which("git") and run_git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{protected}").returncode == 0
    board = _load_board_specs_map(root) if _board_active(root) else {}
    git_merges = _git_merged_tasks(root, known_ids, protected_branch=protected) if git_ok else {}
    merged_on_protected: set[str] = set()
    if git_ok:
        # Single-pass stateless audit (T46) with v2 trailer_mode & enforcement support.
        audit_tasks: dict[str, dict[str, Any]] = {}
        for task in tasks_doc.get("tasks", []):
            tid = task["id"]
            st = state_tasks.get(tid, {})
            spec = board.get(tid)
            gm = git_merges.get(tid)
            merge_commit = st.get("merge_commit") or (spec.merge_commit if spec else None)
            status = st.get("status") or (spec.status.value if spec else "pending")
            if spec is not None and spec.status == TaskStatus.MERGED:
                status = "merged"
                if not merge_commit and gm is not None:
                    merge_commit = gm["merge_commit"]
            elif spec is not None and spec.status.value in {"verified", "merged"}:
                if status in {"pending", "in_progress"} and merge_commit:
                    status = "done"
            elif not st and spec is None and gm is not None and gm["has_trailer"]:
                # Fresh clone without state.json on legacy board: reconstruct from Harness-Task trailers.
                status = "merged"
                merge_commit = gm["merge_commit"]
            elif status in {"done", "merged"} and not merge_commit and gm is not None and gm["has_trailer"]:
                merge_commit = gm["merge_commit"]
            if merge_commit and status in {"done", "merged"}:
                merged_on_protected.add(tid)
            audit_tasks[tid] = {"status": status, "merge_commit": merge_commit, "owned_paths": task.get("owned_paths", [])}
        for f in sec.audit_history(
            root,
            gov,
            audit_tasks,
            require_trailers=bool(gov.get("require_trailers", False)),
            trailer_mode=trailer_mode,
            ledger_path=ledger_path,
            enforcement=enforcement,
        ):
            findings.append({
                "type": f.code,
                "severity": f.severity,
                "commit": (f.commit_sha or "")[:10],
                "task": f.task_id or "",
                "detail": f.message,
                **({"files": list(f.paths)[:20]} if f.paths else {}),
            })

    for task in tasks_doc.get("tasks", []):
        tid = task["id"]
        ts = state_tasks.get(tid)
        spec = board.get(tid)
        legacy_verified_on_board = (
            spec is not None
            and spec.status == TaskStatus.DONE
            and bool(((spec.metadata.get("legacy_state") or {}).get("last_verification") or {}).get("passed"))
        )
        if ts and ts.get("status") == "done":
            rpath = receipt_path_for(root, tid, ts.get("attempt", 1))
            if rpath.exists() or (tid not in merged_on_protected and not legacy_verified_on_board):
                problem = latest_receipt_check(root, tid, ts)
                if problem:
                    findings.append({
                        "type": "done_without_receipt",
                        "severity": default_severity,
                        "task": tid,
                        "detail": problem,
                    })
        plan_path = _resolve_plan_doc_path(root, task.get("plan_doc", ""), layout=lay)
        text = plan_path.read_text(encoding="utf-8") if plan_path.is_file() else ""
        if not plan_section_regex(tid).search(text):
            findings.append({
                "type": "missing_plan_section",
                "severity": default_severity,
                "task": tid,
                "detail": f"{task.get('plan_doc')} lacks a 'Task `{tid}`' heading",
            })

    if git_ok:
        main_root = main_checkout_root(root)
        st = run_git(main_root, "status", "--porcelain", "-uall")
        dirty: list[str] = []
        for line in st.stdout.splitlines():
            if len(line) < 4:
                continue
            raw = line[3:].strip()
            if " -> " in raw:
                raw = raw.split(" -> ", 1)[1].strip()
            raw = raw.strip('"')
            if is_guarded_path(raw, gov):
                dirty.append(normalize_pattern(raw))
        if dirty:
            findings.append({
                "type": "uncommitted_guarded_changes",
                "severity": default_severity,
                "checkout": str(main_root),
                "detail": "guarded files changed in the main checkout outside any task worktree",
                "files": dirty[:50],
            })
    return findings


def cmd_audit(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    gov = load_governance(root)
    enforcement = str(gov.get("enforcement") or "strict").strip().lower()
    if enforcement not in layout_core.ENFORCEMENT_MODES:
        enforcement = "strict"
    findings = collect_audit_findings(root)
    if findings and enforcement == "advisory":
        with contextlib.suppress(Exception):
            append_event(
                main_checkout_root(root) if _git_repo(root) else root,
                "AUDIT_ADVISORY",
                {"enforcement": "advisory", "findings_count": len(findings), "types": sorted({f["type"] for f in findings})},
            )
    if args.json:
        print(json.dumps({
            "clean": not findings,
            "enforcement": enforcement,
            "findings_count": len(findings),
            "findings": findings,
        }, indent=2, ensure_ascii=False))
    elif not findings:
        print("Harness audit clean: all guarded work on the protected branch is mapped to harness tasks.")
    elif enforcement == "advisory":
        print(f"Harness audit (advisory): {len(findings)} warning(s) (non-blocking):")
        for f in findings:
            ref = f.get("commit") or f.get("task") or f.get("checkout", "")
            extra = f" [{f['subject']}]" if f.get("subject") else ""
            files = f" files={f['files']}" if f.get("files") else ""
            print(f"  - [warning] {f['type']}: {ref}{extra} — {f['detail']}{files}")
    else:
        print(f"Harness audit ({enforcement}): {len(findings)} finding(s) (unmapped work):")
        for f in findings:
            ref = f.get("commit") or f.get("task") or f.get("checkout", "")
            extra = f" [{f['subject']}]" if f.get("subject") else ""
            files = f" files={f['files']}" if f.get("files") else ""
            print(f"  - {f['type']}: {ref}{extra} — {f['detail']}{files}")
        print("Fix: register the work retroactively (add-task + claim --no-worktree + verify + complete) "
              "and add a governance.json exemption pointing at that task, or revert it.")
    if not findings or enforcement == "advisory":
        return 0
    return 1


def cmd_guard_commit(args: argparse.Namespace) -> int:
    cwd = pathlib.Path(args.cwd).resolve() if args.cwd else pathlib.Path.cwd()
    top = run_git(cwd, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return 0
    checkout = pathlib.Path(top.stdout.strip())
    gov = load_governance(pathlib.Path(args.root).resolve())
    protected = gov.get("protected_branch", "main")
    enforcement = str(gov.get("enforcement") or "strict").strip().lower()
    if enforcement not in layout_core.ENFORCEMENT_MODES:
        enforcement = "strict"
    branch = run_git(checkout, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != protected:
        return 0
    git_dir = run_git(checkout, "rev-parse", "--git-dir").stdout.strip()
    git_dir_path = pathlib.Path(git_dir) if os.path.isabs(git_dir) else checkout / git_dir
    if (git_dir_path / "MERGE_HEAD").exists():
        return 0
    staged = [f for f in run_git(checkout, "diff", "--cached", "--name-only").stdout.splitlines() if f]
    offending = [f for f in staged if is_guarded_path(f, gov)]
    if not offending:
        return 0
    if enforcement == "advisory":
        with contextlib.suppress(Exception):
            append_event(
                main_checkout_root(checkout),
                "DIRECT_COMMIT_ADVISORY",
                {"branch": branch, "files": offending, "enforcement": "advisory"},
            )
        print(
            f"[harness guard-commit] ADVISORY WARNING: direct commit on protected branch '{protected}' "
            f"stages guarded paths: {offending} (enforcement=advisory; commit allowed).",
            file=sys.stderr,
        )
        return 0
    if os.environ.get("HARNESS_ALLOW_DIRECT_COMMIT") == "1":
        with contextlib.suppress(Exception):
            append_event(main_checkout_root(checkout), "DIRECT_COMMIT_BYPASS", {"branch": branch, "files": offending})
        print(
            "[harness guard-commit] WARNING: HARNESS_ALLOW_DIRECT_COMMIT=1 bypass used for guarded files on "
            f"'{protected}': {offending}. Register this work retroactively in this session "
            "(add-task + claim --no-worktree + verify + complete) and add a governance.json exemption.",
            file=sys.stderr,
        )
        return 0
    print(
        f"[harness guard-commit] BLOCKED (enforcement={enforcement}): direct commit on protected branch "
        f"'{protected}' stages guarded paths:",
        file=sys.stderr,
    )
    for f in offending:
        print(f"  - {f}", file=sys.stderr)
    print(
        "Every change to guarded paths must flow through a harness task:\n"
        f"  1. {CLI_CMD} add-task --title ... --plan-doc ... --owned ... --verify ... --dod ...\n"
        f"  2. {CLI_CMD} claim <ID> --agent <AGENT>   (work inside .worktrees/<ID>)\n"
        f"  3. {CLI_CMD} verify <ID> --agent <AGENT>\n"
        f"  4. {CLI_CMD} complete <ID> --agent <AGENT> --summary ...\n"
        f"  5. {CLI_CMD} merge <ID>\n"
        "Emergency bypass: HARNESS_ALLOW_DIRECT_COMMIT=1 (must be followed by retroactive registration).",
        file=sys.stderr,
    )
    return 1


def cmd_install_hooks(args: argparse.Namespace) -> int:
    from agent_harness.bootstrap import install_git_pre_commit_hook

    root = pathlib.Path(args.root).resolve()
    target = main_checkout_root(root)
    lay = resolve_layout(root)
    if lay is not None and lay.is_stealth:
        common = layout_core.git_common_dir_for(target)
        if common is None:
            print(f"install-hooks failed: {target} is not a Git repository", file=sys.stderr)
            return 1
        res = install_git_pre_commit_hook(common, CLI_CMD, respect_existing_hooks=True)
        print(json.dumps({
            "hooks_path": str(common / "hooks"),
            "changed": True,
            "pre_commit_present": True,
            "strategy": res["strategy"],
            "chained": res["chained"],
            "repo": str(target),
        }, indent=2))
        return 0
    hook = target / ".githooks" / "pre-commit"
    current = run_git(target, "config", "--get", "core.hooksPath").stdout.strip()
    changed = current != ".githooks"
    if changed:
        res = run_git(target, "config", "core.hooksPath", ".githooks")
        if res.returncode != 0:
            print(f"install-hooks failed: {res.stderr.strip()}", file=sys.stderr)
            return 1
    if hook.exists() and not os.access(hook, os.X_OK):
        hook.chmod(hook.stat().st_mode | 0o111)
    print(json.dumps({"hooks_path": ".githooks", "changed": changed, "pre_commit_present": hook.exists(), "repo": str(target)}, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Harness v2 wiring: security gates, board sync, runtime-agnostic subcommands
# ---------------------------------------------------------------------------


def _git_repo(path: pathlib.Path) -> bool:
    return shutil.which("git") is not None and run_git(path, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0


def committed_boundary_violations(root: pathlib.Path, exec_cwd: pathlib.Path, owned_paths: list[str]) -> list[str]:
    """Committed (`<merge-base>..HEAD`) files outside owned_paths; empty outside git or on the base branch itself."""
    if not _git_repo(exec_cwd):
        return []
    protected = load_governance(root).get("protected_branch", "main")
    if run_git(exec_cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{protected}").returncode != 0:
        return []
    if run_git(exec_cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == protected:
        return []
    try:
        report = sec.check_owned_boundaries(exec_cwd, owned_paths, protected, include_uncommitted=False)
    except Exception as exc:  # pragma: no cover - defensive
        return [f"boundary check failed: {exc}"]
    return [f"committed out-of-bounds: {p}" for p in report.committed_violations]


def tree_binding(exec_cwd: pathlib.Path) -> dict[str, str]:
    if not _git_repo(exec_cwd):
        return {}
    head, tree = sec.head_and_tree(exec_cwd)
    return {"head_sha": head, "tree_sha": tree}


def _secret(root: pathlib.Path) -> bytes | None:
    if not _git_repo(root):
        return None
    try:
        return sec.load_or_create_secret(root)
    except Exception:  # pragma: no cover - defensive
        return None


def receipt_hmac(root: pathlib.Path, receipt: dict[str, Any]) -> str | None:
    key = _secret(root)
    if key is None:
        return None
    payload = {k: v for k, v in receipt.items() if k != "hmac"}
    return sec.hmac_hex(key, sec.canonical_json(payload))


def hmac_matches(root: pathlib.Path, receipt: dict[str, Any]) -> bool:
    if receipt.get("hmac") is None:
        return _secret(root) is None
    expected = receipt_hmac(root, receipt)
    return expected is not None and hmac.compare_digest(expected, str(receipt["hmac"]))


def _is_managed_dep_symlink(cwd: pathlib.Path, rel_path: str) -> bool:
    """True when `rel_path` is a harness-managed dependency symlink (node_modules / .venv)."""
    norm = rel_path.strip().rstrip("/")
    return norm in ("node_modules", ".venv") and (cwd / norm).is_symlink()


def receipt_binding_problem(root: pathlib.Path, receipt: dict[str, Any], exec_cwd: pathlib.Path) -> str | None:
    if not hmac_matches(root, receipt):
        return "Verification receipt HMAC mismatch (missing or forged receipt)."
    if _git_repo(exec_cwd):
        if not receipt.get("head_sha") or not receipt.get("tree_sha"):
            return "Verification receipt missing mandatory head_sha/tree_sha binding for git repository; re-run verify."
        head, tree = sec.head_and_tree(exec_cwd)
        if head != receipt["head_sha"] or tree != receipt["tree_sha"]:
            return "HEAD/tree moved after verify; re-run verify."
        if [
            p for p in sec.uncommitted_changes(exec_cwd)
            if not p.startswith(".worktrees/") and not _is_managed_dep_symlink(exec_cwd, p)
        ]:
            return "Worktree has uncommitted changes after verify; commit them and re-run verify."
    return None


def sync_board_status(root: pathlib.Path, tid: str, status: str, merge_commit: str | None = None) -> None:
    """Mirror lifecycle transitions into the active TaskBoardProvider on the primary checkout."""
    target = main_checkout_root(root)
    if not _board_active(target):
        return
    board = board_for(target)
    if board.get_task(tid) is None:
        return
    with contextlib.suppress(Exception):
        board.update_status(tid, TaskStatus.coerce(status), merge_commit=merge_commit)


def cmd_migrate_tasks(args: argparse.Namespace) -> int:
    """Losslessly import `.harness/tasks.json` + `state.json` into docs/tasks/*.md (idempotent)."""
    root = pathlib.Path(args.root).resolve()
    hdir = root / HARNESS_DIR_NAME
    if not (hdir / TASKS_FILE_NAME).exists():
        print("migrate-tasks: no legacy .harness/tasks.json; docs/tasks is already authoritative.")
        return 0
    board = board_for(root)
    legacy_state = state_file(root, STATE_FILE_NAME)
    if not legacy_state.exists():
        legacy_state = hdir / STATE_FILE_NAME
    specs = board.import_legacy_json(hdir / TASKS_FILE_NAME, legacy_state, overwrite=True)
    backfilled = backfill_merge_commits(root, board, specs)
    print(json.dumps({"migrated": len(specs), "dir": DOCS_TASKS_DIR, "merge_commits_backfilled": backfilled,
                      "tasks": [t.id for t in specs]}, indent=2))
    return 0


def backfill_merge_commits(root: pathlib.Path, board: MarkdownBoardProvider, specs: list[TaskSpec]) -> list[str]:
    """Recover `merge_commit` for legacy done tasks from `Merge task/<id>` subjects on the protected branch."""
    if not _git_repo(root):
        return []
    protected = load_governance(root).get("protected_branch", "main")
    log = run_git(root, "log", "--first-parent", "--merges", "--format=%H%x09%s", f"refs/heads/{protected}")
    found: dict[str, str] = {}
    for line in log.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        m = re.match(r"Merge (?:branch ')?task/(t\d+)\b", subject, re.IGNORECASE)
        if m:
            found.setdefault(m.group(1).upper(), sha)  # newest first; keep the latest merge per task
    done: list[str] = []
    for spec in specs:
        if spec.merge_commit or spec.id not in found or spec.status.value not in {"done", "verified", "merged"}:
            continue
        board.update_status(spec.id, TaskStatus.MERGED, merge_commit=found[spec.id])
        done.append(spec.id)
    return done


def _board_and_leases(root: pathlib.Path) -> tuple[list[TaskSpec], list[Any]]:
    state, tasks_doc, _ = load_or_init_state(root)
    state_tasks = state.get("tasks", {})
    specs: list[TaskSpec] = []
    active: list[Any] = []
    for t in tasks_doc.get("tasks", []):
        st = state_tasks.get(t["id"], {})
        spec = legacy_task_to_spec(t, st or None)
        specs.append(spec)
        if st.get("status") == "in_progress":
            active.append(type("Lease", (), {"task_id": t["id"], "status": TaskStatus.IN_PROGRESS})())
    return specs, active


def cmd_session_brief(args: argparse.Namespace) -> int:
    from agent_harness.core.runner import render_session_brief

    root = pathlib.Path(args.root).resolve()
    try:
        specs, leases = _board_and_leases(root)
    except Exception as exc:
        print(f"[Agent Harness] unavailable: {exc}")
        return 0
    print(render_session_brief(specs, leases, runtime=args.runtime))
    ready = [t["id"] for t in compute_ready_wave(*load_or_init_state(root)[:2], max_tasks=8)] if specs else []
    print(f"ready: {','.join(ready) or 'none'} | dispatch: {CLI_CMD} next --runtime <name> --json")
    return 0


def _is_git_coordinator_uri(root: pathlib.Path, uri: str | None = None) -> bool:
    resolved = uri or resolve_provider_uris(root=_config_root(root))[1]
    return resolved.strip().lower().startswith("git://")


def _should_sync_coordinator(root: pathlib.Path, lease: dict[str, Any] | None) -> bool:
    if _has_explicit_coordinator_uri(root) and not _is_git_coordinator_uri(root):
        return True
    return bool(lease and lease.get("branch") and _git_repo(root))


def _local_main_ahead_of_remote(repo_root: pathlib.Path, remote: str, main_branch: str) -> bool:
    """Return True when local `main_branch` has unpushed commits strictly ahead of `<remote>/<main_branch>`."""
    local_res = run_git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{main_branch}^{{commit}}")
    remote_res = run_git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{main_branch}^{{commit}}")
    if local_res.returncode != 0 or remote_res.returncode != 0:
        return False
    local_sha = local_res.stdout.strip()
    remote_sha = remote_res.stdout.strip()
    if not local_sha or not remote_sha or local_sha == remote_sha:
        return False
    return run_git(repo_root, "merge-base", "--is-ancestor", remote_sha, local_sha).returncode == 0


def _with_coord_offline_fallback(coord: Any, fn: Any) -> Any:
    """Run a coordinator operation, falling back to offline local CAS on transport/auth GitCommandError only.

    Genuine distributed contention (`LeaseConflictError`) is NEVER swallowed.
    """
    try:
        return fn()
    except GitCommandError as exc:
        if isinstance(coord, GitBranchLeaseCoordinator) and not coord.offline:
            print(f"[harness] remote git sync failed ({exc}); falling back to offline local CAS", file=sys.stderr)
            coord.offline = True
            return fn()
        raise


def _coordinator(
    root: pathlib.Path,
    offline: bool = False,
    *,
    uri: str | None = None,
    now: dt.datetime | None = None,
) -> Any:
    resolved_uri = uri or resolve_provider_uris(root=_config_root(root))[1]
    main_root = main_checkout_root(root)
    lay = resolve_layout(root)
    coord = load_lease_coordinator(resolved_uri, root=main_root)
    if isinstance(coord, GitBranchLeaseCoordinator):
        if lay is not None and lay.lease_sync == "local-only":
            coord.lease_sync = "local-only"
            coord.offline = True
        if offline:
            coord.offline = True
        if "main=" not in resolved_uri:
            gov = load_governance(root)
            coord.main_branch = gov.get("protected_branch", "main")
        if not coord.offline and _local_main_ahead_of_remote(main_root, coord.remote, coord.main_branch):
            coord.offline = True
        if now is not None:
            coord._clock = lambda: now
    return coord


def cmd_exec(args: argparse.Namespace) -> int:
    """Run a long command while renewing the legacy lease heartbeat in the background (no LLM turns)."""
    import threading

    root = pathlib.Path(args.root).resolve()
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(args.interval):
            main(["--root", str(root), "heartbeat", args.task_id, "--agent", args.agent, "--note", "exec-heartbeat"])

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
        rc = subprocess.run(cmd, cwd=args.cwd or None).returncode
    finally:
        stop.set()
        thread.join(timeout=5)
    return rc


def cmd_reserve_wave(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    state, tasks_doc, _ = load_or_init_state(root)
    wave = compute_ready_wave(state, tasks_doc, max_tasks=args.max)
    coord = _coordinator(root, args.offline)
    out = []
    for t in wave:
        try:
            lease = coord.reserve(
                t["id"],
                args.agent or f"{args.runtime}-orchestrator",
                ttl_sec=args.ttl,
                owned_paths=tuple(t["owned_paths"]),
                exclusive_resources=tuple(t.get("exclusive_resources", ())),
                runtime=args.runtime,
            )
            out.append({"id": t["id"], "reserved": True, "expires_at": getattr(lease, "expires_at", None)})
        except Exception as exc:
            out.append({"id": t["id"], "reserved": False, "error": str(exc)})
    print(json.dumps({"runtime": args.runtime, "reservations": out}, indent=2, default=str))
    return 0


class StateMirroredCoordinator:
    """Lease coordinator used by `run-task`/`run-wave` that keeps state.json the single source of truth.

    Design (T54): the headless runner keeps driving a `GitBranchLeaseCoordinator` (so remote/peer
    harnesses still observe `refs/harness/leases/*`), but every lease transition is first validated
    against and then written to `state.json` under `harness_lock`, using the same rules as the
    `claim`/`heartbeat`/`verify`/`complete`/`fail` subcommands:

      * claim/reserve  -> rejected unless state.json says `pending`, deps are `done` and owned_paths are
                          disjoint from every in_progress lease; then state.json gets an `in_progress`
                          lease pointing at the runner-provisioned `.worktrees/<ID>` (the runner is the
                          only worktree provisioner on this path; `cli.py claim` refuses in_progress tasks).
      * heartbeat      -> renews both leases.
      * verify         -> `verify_fn` runs `build_verification_receipt` (same commands + committed/
                          uncommitted owned_paths boundary check as `cli.py verify`) and stores the receipt
                          in `<state_dir>/receipts/`.
      * mark_verified  -> the `complete` transition: state.json `done` + `completed_worktree`, board
                          `verified`, so `cli.py merge` accepts the task.
      * release        -> `escalate_or_block_task` (attempt+1 or `blocked`), preserving the worktree.

    Attempt numbers always come from state.json, so both systems agree on escalation/blocking.
    """

    def __init__(self, inner: Any, root: pathlib.Path, worktrees_dir: str = WORKTREES_DIR_NAME) -> None:
        self._inner = inner
        self._root = root
        self._worktrees_dir = worktrees_dir
        self._claims: dict[str, str] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _check_claimable(self, task_id: str) -> None:
        from agent_harness.core.ports import LeaseConflictError

        state, tasks_doc, _ = load_or_init_state(self._root)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        if task_id not in tasks_by_id:
            raise LeaseConflictError(f"Unknown task: {task_id}")
        ts = state["tasks"][task_id]
        if ts["status"] != "pending":
            raise LeaseConflictError(f"Task {task_id} cannot be claimed (state.json status: {ts['status']})")
        task = tasks_by_id[task_id]
        unmet = [d for d in task.get("depends_on", []) if not _is_dep_satisfied(state["tasks"][d], state, tasks_doc)]
        if unmet:
            raise LeaseConflictError(f"Task {task_id} has unmet dependencies: {unmet}")
        task_resources = list(task.get("exclusive_resources", []))
        for other_id, other_ts in state["tasks"].items():
            if other_id == task_id or other_ts["status"] != "in_progress" or not other_ts.get("lease"):
                continue
            conflicts = owned_sets_overlap(task["owned_paths"], other_ts["lease"].get("owned_paths", []))
            if conflicts:
                raise LeaseConflictError(f"Ownership conflict between {task_id} and active task {other_id}: {conflicts}")
            other_res = other_ts["lease"].get("exclusive_resources")
            if other_res is None and other_id in tasks_by_id:
                other_res = tasks_by_id[other_id].get("exclusive_resources", [])
            res_conflicts = runner_core.resources_overlap(task_resources, other_res or [])
            if res_conflicts:
                raise LeaseConflictError(
                    f"Exclusive resource conflict between {task_id} and active task {other_id}: {res_conflicts}"
                )

    def reserve(self, task_id: str, agent_id: str, **kwargs: Any) -> Any:
        with harness_lock(self._root):
            self._check_claimable(task_id)
        return self._inner.reserve(task_id, agent_id, **kwargs)

    def claim(self, task_id: str, agent_id: str, **kwargs: Any) -> Any:
        now = utc_now()
        with harness_lock(self._root):
            self._check_claimable(task_id)
            record = self._inner.claim(task_id, agent_id, **kwargs)
            state, tasks_doc, _ = load_or_init_state(self._root, now=now)
            task = next(t for t in tasks_doc["tasks"] if t["id"] == task_id)
            ts = state["tasks"][task_id]
            timeout_sec = int(kwargs.get("timeout_sec") or task["timeout_sec"])
            ttl_sec = int(kwargs.get("ttl_sec") or task["heartbeat_ttl_sec"])
            use_wt = git_available_with_head(self._root)  # the runner provisions a worktree whenever git has a HEAD
            ts["status"] = "in_progress"
            ts["iterations"] = 0
            ts["consecutive_error_sigs"] = []
            ts["blocked_reason"] = None
            ts["lease"] = {
                "agent_id": agent_id,
                "ecosystem": kwargs.get("runtime") or "agnostic",
                "claimed_at": iso_format(now),
                "last_heartbeat": iso_format(now),
                "expires_at": iso_format(min(now + dt.timedelta(seconds=timeout_sec), now + dt.timedelta(seconds=ttl_sec))),
                "hard_deadline": iso_format(now + dt.timedelta(seconds=timeout_sec)),
                "worktree_path": f"{self._worktrees_dir}/{task_id}" if use_wt else None,
                "branch": f"task/{task_id.lower()}" if use_wt else None,
                "no_worktree": not use_wt,
                "owned_paths": list(task["owned_paths"]),
                "exclusive_resources": list(task.get("exclusive_resources", [])),
                "source": "runner",
            }
            self._claims[task_id] = ts["lease"]["claimed_at"]
            persist_state(self._root, state, tasks_doc, now=now)
            append_event(self._root, "TASK_CLAIMED", {"task_id": task_id, "agent_id": agent_id, "ecosystem": ts["lease"]["ecosystem"],
                                                       "attempt": ts["attempt"], "effort": ts["current_effort"],
                                                       "models": ts["current_models"], "worktree": ts["lease"]["worktree_path"],
                                                       "source": "runner"}, now=now)
        return record

    def heartbeat(self, task_id: str, agent_id: str, **kwargs: Any) -> Any:
        record = self._inner.heartbeat(task_id, agent_id, **kwargs)
        now = utc_now()
        with harness_lock(self._root):
            state, tasks_doc, _ = load_or_init_state(self._root, now=now)
            ts = state["tasks"].get(task_id) or {}
            lease = ts.get("lease")
            if lease and lease.get("agent_id") == agent_id:
                ttl = int(kwargs.get("ttl_sec") or 240)
                hard = parse_iso(lease.get("hard_deadline"))
                exp = now + dt.timedelta(seconds=ttl)
                lease["last_heartbeat"] = iso_format(now)
                lease["expires_at"] = iso_format(min(exp, hard) if hard else exp)
                if kwargs.get("increment_iteration"):
                    ts["iterations"] = ts.get("iterations", 0) + 1
                persist_state(self._root, state, tasks_doc, now=now)
        return record

    def verify_fn(self, task: TaskSpec, exec_cwd: pathlib.Path, agent_id: str, attempt: int) -> Any:
        """Runner `verify_fn`: CLI-identical verification + receipt persisted in the state dir."""
        from agent_harness.core.ports import VerificationReceipt

        with harness_lock(self._root):
            state, tasks_doc, _ = load_or_init_state(self._root)
            legacy = next(t for t in tasks_doc["tasks"] if t["id"] == task.id)
            ts = state["tasks"][task.id]
            lease = ts.get("lease") or {}
            claimed_at = lease.get("claimed_at") or self._claims.get(task.id, "")
            attempt = ts["attempt"]
        receipt = build_verification_receipt(self._root, legacy, pathlib.Path(exec_cwd), agent_id, attempt, claimed_at,
                                             cmd_timeout=max(30, int(legacy["timeout_sec"])))
        now = utc_now()
        with harness_lock(self._root):
            state, tasks_doc, _ = load_or_init_state(self._root, now=now)
            ts = state["tasks"][task.id]
            if ts.get("lease") and ts["lease"].get("agent_id") == agent_id and ts["lease"].get("claimed_at") == claimed_at:
                rpath = receipt_path_for(self._root, task.id, attempt)
                atomic_write_json(rpath, receipt)
                ts["last_verification"] = {"attempt": attempt, "passed": receipt["passed"], "verified_at": receipt["verified_at"],
                                           "receipt": str(display_path(rpath, self._root)),
                                           "exit_codes": [r["exit_code"] for r in receipt["results"]]}
                persist_state(self._root, state, tasks_doc, now=now)
                append_event(self._root, "VERIFY_PASSED" if receipt["passed"] else "VERIFY_FAILED",
                             {"task_id": task.id, "agent_id": agent_id, "attempt": attempt,
                              "exit_codes": [r["exit_code"] for r in receipt["results"]], "source": "runner"}, now=now)
        failures = [f"`{r['command']}` failed ({r['exit_code']}): {(r.get('stderr_tail') or r.get('stdout_tail') or '').strip()[-200:]}"
                    for r in receipt["results"] if r["exit_code"] != 0]
        typed = VerificationReceipt(
            task_id=task.id, agent_id=agent_id, attempt=attempt, verified_at=receipt["verified_at"],
            head_sha=receipt.get("head_sha", ""), tree_sha=receipt.get("tree_sha", ""),
            commands=tuple(receipt["commands"]), passed=bool(receipt["passed"]),
            exit_codes=tuple(r["exit_code"] for r in receipt["results"]), worktree_path=str(exec_cwd),
            summary="all verification commands passed" if receipt["passed"] else "; ".join(failures),
        )
        key = _secret(self._root)
        return sec.sign_receipt(typed, key) if key is not None else typed

    def mark_verified(self, task_id: str, agent_id: str, receipt: Any) -> Any:
        """The `complete` transition: re-check the stored receipt, then state.json `done` + board `verified`."""
        from agent_harness.core.ports import HarnessError

        now = utc_now()
        with harness_lock(self._root):
            state, tasks_doc, _ = load_or_init_state(self._root, now=now)
            ts = state["tasks"][task_id]
            lease = ts.get("lease")
            if ts["status"] != "in_progress" or not lease or lease.get("agent_id") != agent_id:
                raise HarnessError(f"Agent {agent_id} does not hold the state.json lease for {task_id}")
            problem = latest_receipt_check(self._root, task_id, ts, require_hmac=True)
            if problem:
                raise HarnessError(f"Cannot complete {task_id}: {problem}")
            record = self._inner.mark_verified(task_id, agent_id, receipt)
            rpath = receipt_path_for(self._root, task_id, ts["attempt"])
            ts["status"] = "done"
            ts["summary"] = f"headless runner ({lease.get('ecosystem')}) verified tree {getattr(receipt, 'tree_sha', '')}"
            ts["completed_at"] = iso_format(now)
            ts["lease"] = None
            if lease.get("worktree_path"):
                ts["completed_worktree"] = {"worktree_path": lease["worktree_path"], "branch": lease.get("branch")}
            persist_state(self._root, state, tasks_doc, now=now)
            sync_board_status(self._root, task_id, "verified")
            append_event(self._root, "TASK_COMPLETED", {"task_id": task_id, "agent_id": agent_id, "attempt": ts["attempt"],
                                                         "receipt": str(display_path(rpath, self._root)),
                                                         "summary": ts["summary"], "source": "runner"}, now=now)
        return record

    def release(self, task_id: str, agent_id: str, **kwargs: Any) -> Any:
        result = self._inner.release(task_id, agent_id, **kwargs)
        now = utc_now()
        with harness_lock(self._root):
            state, tasks_doc, routing_doc = load_or_init_state(self._root, now=now)
            ts = state["tasks"].get(task_id)
            lease = (ts or {}).get("lease")
            if ts and ts["status"] == "in_progress" and lease and (lease.get("agent_id") == agent_id or agent_id == "*"):
                task = next(t for t in tasks_doc["tasks"] if t["id"] == task_id)
                lease["worktree_path"] = None  # the runner preserves the worktree/branch for the next attempt
                reason = str(kwargs.get("reason") or "runner failure")
                escalate_or_block_task(
                    self._root, state, task, routing_doc, reason, kwargs.get("error_sig"), now, sync_coordinator=False
                )
                persist_state(self._root, state, tasks_doc, now=now)
        return result


def _runner_attempts(root: pathlib.Path) -> tuple[dict[str, int], dict[str, int]]:
    state, tasks_doc, _ = load_or_init_state(root)
    attempts = {tid: int(ts.get("attempt", 1)) for tid, ts in state["tasks"].items()}
    max_attempts = {t["id"]: int(t.get("max_attempts", 3)) for t in tasks_doc["tasks"]}
    return attempts, max_attempts


def _result_dict(result: Any) -> dict[str, Any]:
    return getattr(result, "__dict__", {"result": str(result)})


def cmd_run_task(args: argparse.Namespace) -> int:
    from agent_harness.core import runner
    from agent_harness.core.ports import HarnessError

    root = pathlib.Path(args.root).resolve()
    specs = {t.id: t for t in _board_and_leases(root)[0]}
    if args.task_id not in specs:
        print(f"Unknown task: {args.task_id}", file=sys.stderr)
        return 1
    attempts, max_attempts = _runner_attempts(root)
    wt_dir = _worktrees_dir(root)
    coord = StateMirroredCoordinator(_coordinator(root, args.offline), main_checkout_root(root), worktrees_dir=wt_dir)
    board = board_for(root) if _board_active(root) else None
    try:
        result = runner.run_task(specs[args.task_id], coord, main_checkout_root(root),
                                 runner_cmd=args.runner_cmd, runtime=args.runtime, profile_name=args.profile,
                                 board=board, attempt=attempts.get(args.task_id, 1),
                                 max_attempts=max_attempts.get(args.task_id, 3), verify_fn=coord.verify_fn)
    except HarnessError as exc:
        print(json.dumps({"task_id": args.task_id, "status": "rejected", "error": str(exc)}, indent=2), file=sys.stdout)
        return 2
    print(json.dumps(_result_dict(result), indent=2, default=str))
    return 0 if getattr(result, "ok", getattr(result, "success", False)) else 1


def cmd_run_wave(args: argparse.Namespace) -> int:
    from agent_harness.core import runner

    root = pathlib.Path(args.root).resolve()
    if not _board_active(root):
        print("run-wave requires a TaskBoardProvider (e.g. docs/tasks/; run migrate-tasks first).", file=sys.stderr)
        return 1
    attempts, max_attempts = _runner_attempts(root)
    wt_dir = _worktrees_dir(root)
    coord = StateMirroredCoordinator(_coordinator(root, args.offline), main_checkout_root(root), worktrees_dir=wt_dir)
    results = runner.run_wave(board_for(root), coord, main_checkout_root(root),
                              runner_cmd=args.runner_cmd, runtime=args.runtime, profile_name=args.profile,
                              max_tasks=args.max, attempt_lookup=attempts, max_attempts_lookup=max_attempts,
                              verify_fn=coord.verify_fn)
    results = list(results or [])
    print(json.dumps([_result_dict(r) for r in results], indent=2, default=str))
    return 0 if all(getattr(r, "ok", False) for r in results) else 1


def cmd_bootstrap(args: argparse.Namespace) -> int:
    from agent_harness.bootstrap import bootstrap_project

    root = pathlib.Path(args.root).resolve()
    try:
        result = bootstrap_project(
            root,
            preset=args.preset,
            runtimes=args.runtimes,
            protected_branch=args.branch,
            project_name=args.name,
            cli_cmd=args.cli_cmd,
            github_repo=args.github_repo,
            harness_ref=args.harness_ref,
            force=args.force,
            install_hooks=not args.no_hooks,
            with_ci=not args.no_ci,
            commit=args.commit,
            baseline_tag=args.baseline_tag,
            profile=args.profile,
            target_dir=args.target_dir,
            docs_dir=args.docs_dir,
            enforcement=args.enforcement,
            respect_existing_hooks=args.respect_existing_hooks,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"bootstrap error: {exc}", file=sys.stderr)
        return 2
    _STATE_DIR_CACHE.clear()
    print(json.dumps(result, indent=2))
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    report = inspect_core.inspect_repository(root)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(inspect_core.render_inspection_text(report))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    report = doctor_core.run_doctor(root)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(doctor_core.render_doctor_text(report))
    return 0 if report.ok else 1


def cmd_storage_status(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    canon = layout_core.canonical_repo_root(root)
    resolver = layout_core.ProjectResolver()
    lay = resolver.resolve(root)
    if lay is None:
        payload = {"configured": False, "repo_root": str(canon), "layout": None}
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"No agent-harness storage configuration found for {canon}.")
        return 0

    registered = any(str(p.get("repo_root", "")) == str(lay.repo_root) for p in resolver.list_projects())
    has_git = layout_core.git_common_dir_for(lay.repo_root) is not None
    status_lines: list[str] = []
    managed_excludes: list[str] = []
    if has_git:
        st = run_git(lay.repo_root, "status", "--porcelain")
        if st.returncode == 0:
            status_lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
        with contextlib.suppress(Exception):
            managed_excludes = layout_core.read_managed_git_excludes(lay.repo_root)

    payload = {
        "configured": True,
        **lay.to_dict(),
        "registered_in_xdg": registered,
        "git_status_clean": len(status_lines) == 0,
        "git_status_entries": status_lines,
        "managed_excludes": managed_excludes,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        lines = [
            f"Agent Harness Storage Status ({lay.project_name})",
            f"  Profile:          {lay.profile}{' (stealth)' if lay.is_stealth else ''}",
            f"  Repo root:        {lay.repo_root}",
            f"  Harness home:     {lay.harness_home}",
            f"  Config path:      {lay.config_path}",
            f"  Docs dir:         {lay.docs_dir}",
            f"  Tasks dir:        {lay.tasks_dir}",
            f"  Worktrees dir:    {lay.worktrees_dir}",
            f"  State dir:        {lay.state_dir}",
            f"  Trailers mode:    {lay.trailers}",
            f"  Lease sync:       {lay.lease_sync}",
            f"  Enforcement:      {lay.enforcement}",
            f"  XDG registered:   {'yes' if registered else 'no'}",
            f"  Git status clean: {'yes' if not status_lines else f'no ({len(status_lines)} entries)'}",
        ]
        if managed_excludes:
            lines.append(f"  Managed excludes: {', '.join(managed_excludes)}")
        print("\n".join(lines))
    return 0


def cmd_storage_migrate(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    try:
        result = layout_core.migrate_storage(
            root,
            args.to,
            target_dir=args.target,
            docs_dir=args.docs_dir,
            include_docs=args.include_docs,
            dry_run=args.dry_run,
        )
    except (ValueError, HarnessError) as exc:
        print(f"storage migrate error: {exc}", file=sys.stderr)
        return 1
    if not args.dry_run:
        _STATE_DIR_CACHE.clear()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_storage(args: argparse.Namespace) -> int:
    if args.storage_command == "status":
        return cmd_storage_status(args)
    if args.storage_command == "migrate":
        return cmd_storage_migrate(args)
    print(f"Unknown storage subcommand: {args.storage_command}", file=sys.stderr)
    return 1


def cmd_worktree_include(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    tid = args.task_id

    with harness_lock(root):
        try:
            state, tasks_doc, _ = load_or_init_state(root, now=now)
        except FileNotFoundError as exc:
            print(f"worktree include error: {exc}", file=sys.stderr)
            return 1

        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1

        ts = state["tasks"].get(tid, {})
        lease = ts.get("lease") if isinstance(ts.get("lease"), dict) else None
        wt_rel: str | None = None
        if lease is not None:
            if lease.get("no_worktree") or not lease.get("worktree_path"):
                print(f"Task {tid} does not have an active worktree (claimed with --no-worktree).", file=sys.stderr)
                return 1
            wt_rel = str(lease["worktree_path"])
        else:
            default_rel = str(pathlib.Path(_worktrees_dir(root)) / tid)
            candidate = resolve_worktree_path(root, default_rel)
            if candidate.is_dir():
                wt_rel = default_rel
            else:
                print(f"Task {tid} does not have an active worktree directory ({candidate}).", file=sys.stderr)
                return 1

        wt_dir = resolve_worktree_path(root, wt_rel)
        if not wt_dir.is_dir():
            print(f"Worktree directory for task {tid} does not exist: {wt_dir}", file=sys.stderr)
            return 1

        try:
            result = runner_core.expand_worktree_readonly(wt_dir, args.path)
        except (runner_core.WorktreeError, HarnessError, ValueError) as exc:
            print(f"worktree include error: {exc}", file=sys.stderr)
            return 1

        if lease is not None and result.get("sparse_enabled"):
            lease["sparse_paths"] = list(result.get("sparse_paths", []))
            persist_state(root, state, tasks_doc, now=now)

        append_event(
            root,
            "WORKTREE_INCLUDED",
            {
                "task_id": tid,
                "worktree": wt_rel,
                "requested_path": result["requested_path"],
                "added_path": result["added_path"],
                "sparse_enabled": result["sparse_enabled"],
                "sparse_paths": list(result.get("sparse_paths", [])),
            },
            now=now,
        )

    payload = {"ok": True, "task_id": tid, **result}
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        if result.get("already_full"):
            print(
                f"Worktree for {tid} ({wt_dir}) is already a full checkout; "
                f"'{result['requested_path']}' is already available read-only."
            )
        else:
            added = result.get("added_path") or result["requested_path"]
            print(f"Included read-only path '{added}' in sparse worktree for {tid} ({wt_dir}).")
            if result.get("sparse_paths"):
                print(f"Active sparse paths: {', '.join(result['sparse_paths'])}")
            print("Note: owned_paths write boundaries remain strictly enforced.")
    return 0


def cmd_worktree(args: argparse.Namespace) -> int:
    if args.worktree_command == "include":
        return cmd_worktree_include(args)
    print(f"Unknown worktree subcommand: {args.worktree_command}", file=sys.stderr)
    return 1


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KiB"
    return f"{num_bytes / (1024.0 * 1024.0):.2f} MiB"


def cmd_deps_gc(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    wt_root = main_checkout_root(root) if _git_repo(root) else root
    sdir = state_dir(root)

    try:
        result = runner_core.gc_dep_snapshots(wt_root, state_dir=sdir, dry_run=bool(args.dry_run))
    except (HarnessError, OSError, ValueError) as exc:
        print(f"deps gc error: {exc}", file=sys.stderr)
        return 1

    if not args.dry_run and result.get("removed_count", 0) > 0:
        with contextlib.suppress(OSError):
            append_event(
                root,
                "DEPS_SNAPSHOTS_GC",
                {
                    "deps_dir": result["deps_dir"],
                    "kept_count": result["kept_count"],
                    "removed_count": result["removed_count"],
                    "freed_bytes": result["freed_bytes"],
                    "removed": [entry["name"] for entry in result["removed"]],
                },
                now=now,
            )

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        prefix = "[dry-run] " if result["dry_run"] else ""
        action = "Would remove" if result["dry_run"] else "Removed"
        lines = [
            f"{prefix}Dependency snapshot GC ({result['deps_dir']}):",
            f"  Kept:    {result['kept_count']} snapshot(s)",
            f"  {action}: {result['removed_count']} snapshot(s) ({_format_bytes(result['freed_bytes'])})",
        ]
        for entry in result["kept"]:
            reasons = ", ".join(entry.get("reasons", []))
            lines.append(f"  [keep]   {entry['name']} ({reasons})")
        for entry in result["removed"]:
            lines.append(f"  [remove] {entry['name']} ({_format_bytes(int(entry.get('size_bytes', 0)))})")
        print("\n".join(lines))
    return 0


def cmd_deps(args: argparse.Namespace) -> int:
    if args.deps_command == "gc":
        return cmd_deps_gc(args)
    print(f"Unknown deps subcommand: {args.deps_command}", file=sys.stderr)
    return 1


def cmd_install_runtime_hooks(args: argparse.Namespace) -> int:
    from agent_harness.bootstrap import install_runtime_hooks

    root = pathlib.Path(args.root).resolve() if args.root else pathlib.Path.cwd().resolve()
    try:
        result = install_runtime_hooks(
            global_install=args.global_install,
            root=root,
            runtimes=args.runtimes,
            claude_dir=args.claude_dir,
            antigravity_dir=args.antigravity_dir,
            dry_run=args.dry_run,
        )
    except ValueError as exc:
        print(f"install-runtime-hooks error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    from agent_harness.hooks import claude_session_start, claude_subagent_stop, session_start

    root_override = pathlib.Path(args.root).resolve() if args.root else None
    hooks = {
        "session-start": session_start.main,
        "claude-session-start": claude_session_start.main,
        "claude-subagent-stop": claude_subagent_stop.main,
    }
    return hooks[args.hook_name](root_override=root_override)


def cmd_protocol(args: argparse.Namespace) -> int:
    if args.path:
        print(str(BUNDLED_PROTOCOL_PATH))
        return 0
    print(BUNDLED_PROTOCOL_PATH.read_text(encoding="utf-8"), end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=CLI_CMD,
        description="Universal, vendor-neutral AI agent orchestration & Git governance harness CLI",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--root", default=None, help="Workspace root directory (default: git top-level or cwd)")
    parser.add_argument("--now", default=None, help="Override UTC ISO timestamp (for deterministic testing)")
    parser.add_argument("--state-dir", default=None,
                        help=f"Override runtime state dir (default: <git-common-dir>/harness; env ${STATE_DIR_ENV})")
    parser.add_argument("--board", default=None,
                        help=f"Override TaskBoardProvider URI (default: {DEFAULT_BOARD_URI}; env ${ENV_BOARD_URI})")
    parser.add_argument("--coordinator", default=None,
                        help=f"Override LeaseCoordinator URI (default: git://origin; env ${ENV_COORDINATOR_URI})")
    sub = parser.add_subparsers(dest="command", required=True)

    p_boot = sub.add_parser("bootstrap", help="Scaffold harness config, git hooks, runtime adapters, and CI into a repo")
    p_boot.add_argument("--preset", default="auto", help="Stack preset: auto, generic, node, python, go, rust (comma-separated)")
    p_boot.add_argument("--runtimes", default="all", help="Runtime adapters to scaffold: all, none, claude, antigravity")
    p_boot.add_argument("--branch", default=None, help="Protected branch name (default: current branch or main)")
    p_boot.add_argument("--name", default=None, help="Project display name (default: directory name)")
    p_boot.add_argument("--cli-cmd", default=None, help=f"CLI command written into templates (default: {CLI_CMD})")
    p_boot.add_argument("--github-repo", default=None, help="Optional OWNER/REPO hosting agent-harness for Reusable Workflow CI")
    p_boot.add_argument("--harness-ref", default="v1", help="Git ref/tag used by generated CI workflow (default: v1)")
    p_boot.add_argument("--profile", choices=list(layout_core.STORAGE_PROFILES), default="in-repo-tracked",
                        help="Storage profile (default: in-repo-tracked)")
    p_boot.add_argument("--target-dir", default=None, help="External target directory (for external-home or external-docs)")
    p_boot.add_argument("--docs-dir", default=None, help="Custom documentation directory")
    p_boot.add_argument("--enforcement", choices=list(layout_core.ENFORCEMENT_MODES), default="strict",
                        help="Governance enforcement mode: advisory, scoped, strict (default: strict)")
    p_boot.add_argument("--respect-existing-hooks", dest="respect_existing_hooks", action="store_true", default=True,
                        help="Chain/preserve existing Git hooks instead of overwriting core.hooksPath (default)")
    p_boot.add_argument("--overwrite-hooks", dest="respect_existing_hooks", action="store_false",
                        help="Overwrite existing Git hooks and set core.hooksPath=.githooks")
    p_boot.add_argument("--force", action="store_true", help="Overwrite existing scaffolded files")
    p_boot.add_argument("--no-hooks", action="store_true", help="Do not configure git hooks")
    p_boot.add_argument("--no-ci", action="store_true", help="Do not generate .github/workflows/harness-governance.yml")
    p_boot.add_argument("--commit", action="store_true", help="Commit scaffolded files and tag harness-baseline as audit_since")
    p_boot.add_argument("--baseline-tag", default="harness-baseline", help="Git tag name used with --commit (default: harness-baseline)")

    p_inspect = sub.add_parser("inspect", help="Read-only repository inspection (stacks, CI, hooks, agent docs, recommendations)")
    p_inspect.add_argument("--json", action="store_true", help="Output structured JSON report")

    p_doctor = sub.add_parser("doctor", help="Run live environment diagnostics (runtime, storage/stealth leaks, hooks, worktrees)")
    p_doctor.add_argument("--json", action="store_true", help="Output structured JSON report")

    p_storage = sub.add_parser("storage", help="Inspect or migrate project storage profile")
    storage_sub = p_storage.add_subparsers(dest="storage_command", required=True)
    p_st_status = storage_sub.add_parser("status", help="Show active storage layout, profile, trailers, and footprint status")
    p_st_status.add_argument("--json", action="store_true", help="Output structured JSON status")
    p_st_migrate = storage_sub.add_parser("migrate", help="Atomically migrate project between storage profiles")
    p_st_migrate.add_argument("--to", required=True, choices=list(layout_core.STORAGE_PROFILES), help="Target storage profile")
    p_st_migrate.add_argument("--target", default=None, help="Target external directory (for external-home or external-docs)")
    p_st_migrate.add_argument("--docs-dir", default=None, help="Target docs directory")
    p_st_migrate.add_argument("--include-docs", dest="include_docs", action="store_true", default=True,
                              help="Include docs directory in migration (default)")
    p_st_migrate.add_argument("--no-include-docs", dest="include_docs", action="store_false",
                              help="Exclude docs directory from migration")
    p_st_migrate.add_argument("--dry-run", action="store_true", help="Preview migration plan without modifying disk")

    p_wt = sub.add_parser("worktree", help="Manage isolated task worktrees")
    wt_sub = p_wt.add_subparsers(dest="worktree_command", required=True)
    p_wt_inc = wt_sub.add_parser(
        "include",
        help="Materialize an extra path read-only inside a task's sparse worktree (owned_paths unchanged)",
    )
    p_wt_inc.add_argument("task_id", help="Task ID owning the active worktree")
    p_wt_inc.add_argument("path", help="Relative directory or file path to materialize read-only")
    p_wt_inc.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_deps = sub.add_parser("deps", help="Manage immutable lockfile-hash dependency snapshots")
    deps_sub = p_deps.add_subparsers(dest="deps_command", required=True)
    p_deps_gc = deps_sub.add_parser(
        "gc",
        help="Garbage-collect unused lockfile-hash dependency snapshots under <state_dir>/deps/",
    )
    p_deps_gc.add_argument("--dry-run", action="store_true", help="Preview snapshots to remove without deleting them")
    p_deps_gc.add_argument("--json", action="store_true", help="Output structured JSON report")

    p_rh = sub.add_parser("install-runtime-hooks", help="Idempotently install Claude Code and Antigravity SessionStart hooks")
    p_rh.add_argument("--global", dest="global_install", action="store_true",
                      help="Install into user-level global runtime configs (~/.claude/settings.json, ~/.gemini/antigravity/hooks.json)")
    p_rh.add_argument("--runtimes", default="all", help="Target runtimes: all, claude, antigravity (comma-separated)")
    p_rh.add_argument("--claude-dir", default=None, help="Override Claude config directory containing settings.json")
    p_rh.add_argument("--antigravity-dir", default=None, help="Override Antigravity config directory containing hooks.json")
    p_rh.add_argument("--dry-run", action="store_true", help="Preview hook changes without writing files")

    p_hook = sub.add_parser("hook", help="Run a built-in runtime hook adapter")
    p_hook.add_argument("hook_name", choices=["session-start", "claude-session-start", "claude-subagent-stop"])

    p_proto = sub.add_parser("protocol", help="Print the bundled normative PROTOCOL.md specification")
    p_proto.add_argument("--path", action="store_true", help="Print the filesystem path to bundled PROTOCOL.md")

    sub.add_parser("validate-plan", help="Validate tasks.json DAG, routing, and parallel ownership safety")
    sub.add_parser("init", help="Initialize or synchronize runtime state.json and STATUS.md")

    p_next = sub.add_parser("next", help="Compute next conflict-free parallel wave of ready tasks")
    p_next.add_argument("--runtime", "--ecosystem", dest="ecosystem", default=None, help="Free-form runtime name (alias: --ecosystem)")
    p_next.add_argument("--session", default=None, help="Live session spec formatted as <model>:<effort> (env: HARNESS_SESSION)")
    p_next.add_argument("--allow-overcost", action="store_true", help="Allow dispatch exceeding task cost ceiling (env: HARNESS_ALLOW_OVERCOST=1)")
    p_next.add_argument("--max", type=int, default=None, help="Max tasks in wave")
    p_next.add_argument("--json", action="store_true")

    p_claim = sub.add_parser("claim", help="Atomically claim a task and lock its owned_paths")
    p_claim.add_argument("task_id")
    p_claim.add_argument("--agent", required=True)
    p_claim.add_argument("--runtime", "--ecosystem", dest="ecosystem", default=None, help="Free-form runtime name (alias: --ecosystem)")
    p_claim.add_argument("--session", default=None, help="Live session spec formatted as <model>:<effort> (env: HARNESS_SESSION)")
    p_claim.add_argument("--allow-overcost", action="store_true", help="Allow claim exceeding task cost ceiling (env: HARNESS_ALLOW_OVERCOST=1)")
    p_claim.add_argument("--grant", default=None, help="Signed DispatchGrant (JSON, file path, or grant_id in <state-dir>/grants/<ID>.json)")
    p_claim.add_argument("--worktree", action="store_true", help="Require git worktree creation")
    p_claim.add_argument("--no-worktree", action="store_true", help="Force ownership_lock mode without git worktree")
    p_claim.add_argument("--offline", action="store_true", help="Skip remote git fetch/push for lease sync")

    p_hb = sub.add_parser("heartbeat", help="Renew lease TTL, log iteration, and run loop detection")
    p_hb.add_argument("task_id")
    p_hb.add_argument("--agent", required=True)
    p_hb.add_argument("--iteration", action="store_true", help="Increment iteration counter")
    p_hb.add_argument("--note", default="")
    p_hb.add_argument("--error-sig", default=None, help="Normalized error signature for loop detection")

    p_reap = sub.add_parser("reap-stale", help="Reap expired heartbeat or timed-out leases and escalate")
    p_reap.add_argument("--dry-run", action="store_true")

    p_ver = sub.add_parser("verify", help="Run objective verify_commands and write signed receipt")
    p_ver.add_argument("task_id")
    p_ver.add_argument("--agent", required=True)
    p_ver.add_argument("--cwd", default=None)
    p_ver.add_argument("--cmd-timeout", type=int, default=300)
    p_ver.add_argument("--keep-going", action="store_true")

    p_comp = sub.add_parser("complete", help="Complete task (HARD GATE: requires passing receipt)")
    p_comp.add_argument("task_id")
    p_comp.add_argument("--agent", required=True)
    p_comp.add_argument("--summary", default="")
    p_comp.add_argument("--skip-ownership-check", action="store_true")

    p_fail = sub.add_parser("fail", help="Release lock, log failure, and escalate or block")
    p_fail.add_argument("task_id")
    p_fail.add_argument("--agent", required=True)
    p_fail.add_argument("--reason", required=True)
    p_fail.add_argument("--error-sig", default=None)
    p_fail.add_argument("--force", action="store_true", help="Orchestrator force-fail for unresponsive subagent")

    p_unblock = sub.add_parser("unblock", help="Unblock a blocked task after human intervention")
    p_unblock.add_argument("task_id")
    p_unblock.add_argument("--effort", choices=["low", "medium", "high"], default=None)
    p_unblock.add_argument("--note", default="")

    p_dp = sub.add_parser("dispatch-prompt", help="Render self-contained subagent brief for a task")
    p_dp.add_argument("task_id")
    p_dp.add_argument("--runtime", "--ecosystem", dest="ecosystem", default="agnostic", help="Free-form runtime name (alias: --ecosystem)")
    p_dp.add_argument("--session", default=None, help="Live session spec formatted as <model>:<effort> (env: HARNESS_SESSION)")
    p_dp.add_argument("--allow-overcost", action="store_true", help="Allow dispatch exceeding task cost ceiling (env: HARNESS_ALLOW_OVERCOST=1)")
    p_dp.add_argument("--agent", default=None)

    p_st = sub.add_parser("status", help="Display live progress dashboard")
    p_st.add_argument("--json", action="store_true")

    sub.add_parser("state-dir", help="Print the resolved runtime state directory (runs legacy migration if needed)")

    p_ev = sub.add_parser("events", help="Display recent harness events")
    p_ev.add_argument("--tail", type=int, default=25)

    p_add = sub.add_parser("add-task", help="Register a new request as a harness task (work intake)")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--plan-doc", required=True)
    p_add.add_argument("--owned", action="append", required=True, help="Owned path pattern (repeatable)")
    p_add.add_argument("--verify", action="append", required=True, help="Verification command (repeatable)")
    p_add.add_argument("--dod", action="append", required=True, help="Definition-of-done item (repeatable)")
    p_add.add_argument("--id", default=None, help="Task id (default: next T<n>)")
    p_add.add_argument("--phase", default=None, help="Phase (default: phase of the last task)")
    p_add.add_argument("--depends-on", action="append", default=[])
    p_add.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    p_add.add_argument("--capability", choices=list(cap.CAPABILITY_LEVELS), default=None, help="Semantic capability level (L1..L5)")
    p_add.add_argument("--kind", choices=list(TASK_KINDS), default="feature")
    p_add.add_argument("--request", default=None, help="User request (verbatim, short) for traceability")
    p_add.add_argument("--readonly", action="append", default=[])
    p_add.add_argument("--exclusive-resource", action="append", default=[], help="Exclusive resource tag (repeatable)")
    p_add.add_argument("--timeout-sec", type=int, default=None)
    p_add.add_argument("--max-iterations", type=int, default=None)
    p_add.add_argument("--dry-run", action="store_true")

    p_merge = sub.add_parser("merge", help="Merge a done task branch into the protected branch (--no-ff)")
    p_merge.add_argument("task_id")
    p_merge.add_argument("--into", default=None)
    p_merge.add_argument("--trailer", action="append", default=[], help="Trailer line appended to the merge message")
    p_merge.add_argument("--dry-run", action="store_true")
    p_merge.add_argument("--keep-branch", action="store_true", help="Do not delete the task/<id> branch (local or remote) after merging")

    p_audit = sub.add_parser("audit", help="Detect work on the protected branch that bypassed the harness")
    p_audit.add_argument("--json", action="store_true")

    p_guard = sub.add_parser("guard-commit", help="pre-commit guard: block guarded commits on the protected branch")
    p_guard.add_argument("--cwd", default=None)

    sub.add_parser("install-hooks", help="Point core.hooksPath at .githooks (idempotent)")
    sub.add_parser("migrate-tasks", help="Import legacy tasks.json + state.json into docs/tasks/*.md (lossless)")
    p_sb = sub.add_parser("session-brief", help="One-line low-token harness snapshot for session hooks")
    p_sb.add_argument("--runtime", "--ecosystem", dest="runtime", default=None)
    p_exec = sub.add_parser("exec", help="Run a long command with automatic background lease heartbeats")
    p_exec.add_argument("task_id")
    p_exec.add_argument("--agent", required=True)
    p_exec.add_argument("--interval", type=float, default=60.0)
    p_exec.add_argument("--cwd", default=None)
    p_exec.add_argument("cmd", nargs=argparse.REMAINDER)
    for name, helptext in (("reserve-wave", "Pre-reserve the next ready wave on the git lease coordinator"),
                           ("run-task", "Headless: spawn HARNESS_RUNNER_CMD for one task with auto-heartbeat"),
                           ("run-wave", "Headless: spawn HARNESS_RUNNER_CMD for the ready wave in parallel")):
        sp = sub.add_parser(name, help=helptext)
        if name == "run-task":
            sp.add_argument("task_id")
        sp.add_argument("--runtime", "--ecosystem", dest="runtime", default="generic")
        sp.add_argument("--agent", default=None)
        sp.add_argument("--max", type=int, default=None)
        sp.add_argument("--ttl", type=int, default=120)
        sp.add_argument("--runner-cmd", default=None)
        sp.add_argument("--profile", default=None)
        sp.add_argument("--offline", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "hook" and not args.root:
        args.root = str(default_root())
    if args.state_dir:
        # Exported so child processes (exec/run-task/hooks) resolve the same state directory.
        os.environ[STATE_DIR_ENV] = str(pathlib.Path(args.state_dir).expanduser().resolve())
    if args.board:
        os.environ[ENV_BOARD_URI] = args.board
    if args.coordinator:
        os.environ[ENV_COORDINATOR_URI] = args.coordinator
    dispatch = {
        "bootstrap": cmd_bootstrap,
        "inspect": cmd_inspect,
        "doctor": cmd_doctor,
        "storage": cmd_storage,
        "worktree": cmd_worktree,
        "deps": cmd_deps,
        "install-runtime-hooks": cmd_install_runtime_hooks,
        "hook": cmd_hook,
        "protocol": cmd_protocol,
        "state-dir": cmd_state_dir,
        "validate-plan": cmd_validate_plan,
        "init": cmd_init,
        "next": cmd_next,
        "claim": cmd_claim,
        "heartbeat": cmd_heartbeat,
        "reap-stale": cmd_reap_stale,
        "verify": cmd_verify,
        "complete": cmd_complete,
        "fail": cmd_fail,
        "unblock": cmd_unblock,
        "dispatch-prompt": cmd_dispatch_prompt,
        "status": cmd_status,
        "events": cmd_events,
        "add-task": cmd_add_task,
        "merge": cmd_merge,
        "audit": cmd_audit,
        "guard-commit": cmd_guard_commit,
        "install-hooks": cmd_install_hooks,
        "migrate-tasks": cmd_migrate_tasks,
        "session-brief": cmd_session_brief,
        "exec": cmd_exec,
        "reserve-wave": cmd_reserve_wave,
        "run-task": cmd_run_task,
        "run-wave": cmd_run_wave,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
