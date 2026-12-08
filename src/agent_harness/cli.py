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
from agent_harness.core import artifacts as artifacts_core
from agent_harness.core import capability as cap
from agent_harness.core import ci_verify as ci_verify_core
from agent_harness.core import conformance as conformance_core
from agent_harness.core import delivery as delivery_core
from agent_harness.core import doctor as doctor_core
from agent_harness.core import inspect_repo as inspect_core
from agent_harness.core import layout as layout_core
from agent_harness.core import runner as runner_core
from agent_harness.core import security as sec
from agent_harness.core import workflow_diagram as wf_diagram_core
from agent_harness.core import workflow_insights as wf_insights_core
from agent_harness.core import workflows as wf_core
from agent_harness.core import workspace as ws_core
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
    ENV_CI_URI,
    ENV_COORDINATOR_URI,
    ENV_DELIVERY_URI,
    LOCAL_CONFIG_REL,
    load_board_provider,
    load_ci_provider,
    load_delivery_provider,
    load_lease_coordinator,
    resolve_delivery_and_ci_uris,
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
    if spec.workflow_id:
        task["workflow_id"] = spec.workflow_id
    if spec.pr_url:
        task["pr_url"] = spec.pr_url
    if spec.pr_number is not None:
        task["pr_number"] = spec.pr_number
    if spec.delivery_status:
        task["delivery_status"] = spec.delivery_status
    if spec.repo:
        task["repo"] = spec.repo
    if spec.cross_repo_refs:
        task["cross_repo_refs"] = list(spec.cross_repo_refs)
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


def _local_config_has_budget_profile(path: pathlib.Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    section = raw.get("capability") if isinstance(raw.get("capability"), dict) else raw
    val = section.get("budget_profile")
    return isinstance(val, str) and bool(val.strip())


def _project_budget_profile(root: pathlib.Path) -> str | None:
    cfg_doc = _load_project_config_dict(root)
    raw = cfg_doc.get("budget_profile")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _capability_config(root: pathlib.Path, env: dict[str, str] | None = None) -> cap.CapabilityConfig:
    """Load capabilities.json merged with project config.json budget_profile, workspace-local `local.json`, and env overrides."""
    env_map = os.environ if env is None else env
    hdir = _harness_home(root)
    cfg_candidate = hdir / "capabilities.json"
    if not cfg_candidate.is_file():
        cfg_candidate = root / HARNESS_DIR_NAME / "capabilities.json"
    cfg_path = cfg_candidate if cfg_candidate.is_file() else cap.DEFAULT_CONFIG_PATH

    if env_map.get("HARNESS_LOCAL_CONFIG"):
        local_override: pathlib.Path | None = pathlib.Path(env_map["HARNESS_LOCAL_CONFIG"])
        local_arg: pathlib.Path | None = None
    else:
        local_override = _local_config_path(root)
        local_arg = local_override

    # Precedence: HARNESS_BUDGET_PROFILE > local.json > project config.json > capabilities.json default
    proj_budget: str | None = None
    if not env_map.get("HARNESS_BUDGET_PROFILE", "").strip() and not _local_config_has_budget_profile(local_override):
        proj_budget = _project_budget_profile(root)

    return cap.load_capability_config(
        cfg_path,
        local_path=local_arg,
        budget_profile=proj_budget,
        env=env_map,
    )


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
    root: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True when live capability/drift gating is activated via flag, grant, registered RuntimeMenu, or HARNESS_SESSION* env."""
    env_map = os.environ if env is None else env
    if session_spec is not None:
        return True
    if grant_arg is not None and str(grant_arg).strip():
        return True
    for key in ("HARNESS_SESSION", "HARNESS_SESSION_MODEL", "HARNESS_SESSION_EFFORT", "HARNESS_TRANSCRIPT_PATH"):
        if env_map.get(key, "").strip():
            return True
    if root is not None:
        try:
            menu = cap.load_runtime_menu(state_dir(root), _capability_runtime(runtime))
            if menu is not None:
                return True
        except cap.CapabilityConfigError:
            return True
        except OSError:
            pass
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
        state_dir=state_dir(root),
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
    raw_pr_num = task.get("pr_number")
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
        repo=str(task.get("repo") or ""),
        cross_repo_refs=tuple(task.get("cross_repo_refs") or ()),
        workflow_id=str(task.get("workflow_id") or ""),
        pr_url=str(task.get("pr_url") or ""),
        pr_number=int(raw_pr_num) if raw_pr_num is not None else None,
        delivery_status=str(task.get("delivery_status") or ""),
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
        sdir = state_dir(root)
        for eco in runtimes:
            effort_map: dict[str, dict[str, str]] = {}
            for eff in ("low", "medium", "high"):
                rec = cap.default_selector_for_level(eco, eff, cfg, state_dir=sdir)
                effort_map[eff] = {"model": rec.selector, "effort": rec.effort}
            routing_doc["ecosystems"][eco] = {"effort_to_model": effort_map}
        adapters = load_runtime_adapters(hdir)
        if not adapters:
            adapters = load_runtime_adapters(_config_root(root) / HARNESS_DIR_NAME)
        routing_doc["_local_adapters"] = adapters
        for eco, mapping in adapters.items():
            routing_doc["ecosystems"][eco] = {"effort_to_model": {e: {"model": str(m)} for e, m in mapping.items()}}
    tasks_doc["_dependent_policy"] = _resolve_project_dependent_policy(root, layout=lay)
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
    state_dir_path: pathlib.Path | None = None,
) -> str:
    """Open runtime names: known runtimes map through capability selectors or routing; others get `inherit`."""
    if runtime and runtime in (ts.get("current_models") or {}):
        return str(ts["current_models"][runtime])
    if runtime and (routing_doc is None or routing_doc.get("_source") != "routing_json"):
        lvl = level or ts.get("current_capability") or ts.get("current_effort") or "L3"
        try:
            return cap.default_selector_for_level(runtime, str(lvl), cfg, state_dir=state_dir_path).selector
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
    elif spec is not None and spec.status in (TaskStatus.AWAITING_REVIEW, TaskStatus.PR_OPEN):
        ts["status"] = spec.status.value
        ts["delivery_status"] = spec.delivery_status or spec.status.value
        if spec.pr_url:
            ts["pr_url"] = spec.pr_url
        if spec.pr_number is not None:
            ts["pr_number"] = spec.pr_number
        if legacy_st.get("summary"):
            ts["summary"] = legacy_st["summary"]
        if legacy_st.get("attempt"):
            ts["attempt"] = int(legacy_st["attempt"])
    elif spec is not None and spec.status == TaskStatus.DELIVERED:
        ts["status"] = "delivered"
        ts["delivery_status"] = spec.delivery_status or "delivered"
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
    if spec is not None:
        if spec.pr_url and not ts.get("pr_url"):
            ts["pr_url"] = spec.pr_url
        if spec.pr_number is not None and ts.get("pr_number") is None:
            ts["pr_number"] = spec.pr_number
        if spec.delivery_status and not ts.get("delivery_status"):
            ts["delivery_status"] = spec.delivery_status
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
            if spec is not None:
                if spec.pr_url and not cur.get("pr_url"):
                    cur["pr_url"] = spec.pr_url
                if spec.pr_number is not None and cur.get("pr_number") is None:
                    cur["pr_number"] = spec.pr_number
                if spec.delivery_status and not cur.get("delivery_status"):
                    cur["delivery_status"] = spec.delivery_status
    return state, tasks_doc, routing_doc


def _load_project_config_dict(
    root: pathlib.Path,
    layout: layout_core.ProjectLayout | None = None,
) -> dict[str, Any]:
    lay = layout if layout is not None else resolve_layout(root)
    if lay is not None:
        if lay.config_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = load_json(lay.config_path)
                if isinstance(raw, dict):
                    return raw
        return dict(lay.config)
    cfg_path = _harness_home(root) / "config.json"
    if cfg_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = load_json(cfg_path)
            if isinstance(raw, dict):
                return raw
    return {}


def _resolve_task_workflow(
    root: pathlib.Path,
    task: dict[str, Any] | None = None,
    layout: layout_core.ProjectLayout | None = None,
) -> wf_core.WorkflowDefinition | None:
    lay = layout if layout is not None else resolve_layout(root)
    wf_id = ""
    if task is not None:
        wf_id = str(task.get("workflow_id") or "").strip()
    if not wf_id:
        cfg_doc = _load_project_config_dict(root, lay)
        wf_id = str(cfg_doc.get("default_workflow") or "").strip()
    if not wf_id:
        return None
    store = _workflow_store(root, lay)
    with contextlib.suppress(Exception):
        return store.get_workflow(wf_id)
    return None


def _workflow_delivery_block(wf: wf_core.WorkflowDefinition | None) -> dict[str, Any]:
    if wf is None:
        return {}
    for st in wf.stages:
        if st.delivery:
            return dict(st.delivery)
    return {}


def _workflow_verification_block(wf: wf_core.WorkflowDefinition | None) -> dict[str, Any]:
    if wf is None:
        return {}
    for st in wf.stages:
        if st.verification:
            return dict(st.verification)
    return {}


def _resolve_project_dependent_policy(
    root: pathlib.Path,
    task: dict[str, Any] | None = None,
    layout: layout_core.ProjectLayout | None = None,
) -> str:
    if task is not None:
        direct = str(task.get("dependent_policy") or (task.get("metadata") or {}).get("dependent_policy") or "").strip().lower()
        if direct in delivery_core.DEPENDENT_POLICIES:
            return direct
    lay = layout if layout is not None else resolve_layout(root)
    wf = _resolve_task_workflow(root, task, lay)
    wf_del = _workflow_delivery_block(wf)
    wf_pol = str(wf_del.get("dependent_policy") or "").strip().lower()
    if wf_pol in delivery_core.DEPENDENT_POLICIES:
        return wf_pol
    cfg_doc = _load_project_config_dict(root, lay)
    cfg_del = cfg_doc.get("delivery") if isinstance(cfg_doc.get("delivery"), dict) else {}
    cfg_pol = str(cfg_del.get("dependent_policy") or "").strip().lower()
    if cfg_pol in delivery_core.DEPENDENT_POLICIES:
        return cfg_pol
    return "wait_for_merge"


def _task_dependent_policy(
    task: dict[str, Any] | None,
    tasks_doc: dict[str, Any],
    *,
    override: str | None = None,
) -> str:
    if override and override.strip().lower() in delivery_core.DEPENDENT_POLICIES:
        return override.strip().lower()
    if task is not None:
        direct = str(task.get("dependent_policy") or (task.get("metadata") or {}).get("dependent_policy") or "").strip().lower()
        if direct in delivery_core.DEPENDENT_POLICIES:
            return direct
    doc_pol = str(tasks_doc.get("_dependent_policy") or "").strip().lower()
    if doc_pol in delivery_core.DEPENDENT_POLICIES:
        return doc_pol
    return "wait_for_merge"


def _is_dep_satisfied(
    dep_ts: dict[str, Any],
    state: dict[str, Any],
    tasks_doc: dict[str, Any],
    *,
    dependent_policy: str = "wait_for_merge",
) -> bool:
    """Return True when a parent task satisfies a dependent task under `dependent_policy`.

    - `stacked_pr`: unlocks once parent is `awaiting_review`, `pr_open`, `verified`, `done`, `merged`, or `delivered`.
    - `wait_for_merge` (default): in git_worktree + TaskBoardProvider mode, requires parent to be
      `merged` / `delivered` (or `done` with `merged_at`/`merge_commit`, unless `--no-worktree`);
      non-git ownership_lock / legacy json preserves `status == 'done'` (and `merged`/`delivered`).
    """
    status = str(dep_ts.get("status") or "").strip().lower()
    policy = (dependent_policy or "wait_for_merge").strip().lower()
    if policy == "stacked_pr":
        return status in ("merged", "done", "delivered", "pr_open", "awaiting_review", "verified")
    if status in ("merged", "delivered"):
        return True
    if status != "done":
        return False
    strict_merge = state.get("isolation_mode") == "git_worktree" and tasks_doc.get("board_source") == "provider"
    if not strict_merge or dep_ts.get("completed_no_worktree"):
        return True
    return bool(dep_ts.get("merged_at") or dep_ts.get("merge_commit"))


def _overlaps_any_scoped(
    repo: str | None,
    paths: list[str] | tuple[str, ...],
    existing: list[tuple[str, list[str]]],
) -> bool:
    for other_repo, other_paths in existing:
        if ws_core.repo_owned_sets_overlap(repo, paths, other_repo, other_paths):
            return True
    return False


def rebuild_active_locks(state: dict[str, Any]) -> dict[str, str]:
    locks: dict[str, str] = {}
    for tid, tstate in state["tasks"].items():
        lease = tstate.get("lease")
        if tstate.get("status") == "in_progress" and lease:
            repo_prefix = f"{lease['repo']}:" if lease.get("repo") else ""
            for p in lease.get("owned_paths", []):
                locks[f"{repo_prefix}{p}"] = tid
    state["active_locks"] = locks
    return locks


def compute_ready_wave(
    state: dict[str, Any],
    tasks_doc: dict[str, Any],
    max_tasks: int | None = None,
    *,
    dependent_policy: str | None = None,
) -> list[dict[str, Any]]:
    tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
    in_progress_scoped: list[tuple[str, list[str]]] = []
    in_progress_resources: list[str] = []
    for tid, ts in state["tasks"].items():
        if ts["status"] == "in_progress" and ts.get("lease"):
            lease_repo = ts["lease"].get("repo")
            if lease_repo is None and tid in tasks_by_id:
                lease_repo = tasks_by_id[tid].get("repo", "")
            in_progress_scoped.append((str(lease_repo or ""), list(ts["lease"].get("owned_paths", []))))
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
        dep_pol = _task_dependent_policy(task, tasks_doc, override=dependent_policy)
        deps_done = all(
            _is_dep_satisfied(state["tasks"][dep], state, tasks_doc, dependent_policy=dep_pol)
            for dep in task.get("depends_on", [])
        )
        if not deps_done:
            continue
        if _overlaps_any_scoped(task.get("repo"), task["owned_paths"], in_progress_scoped):
            continue
        if runner_core.resources_overlap(task.get("exclusive_resources", []), in_progress_resources):
            continue
        candidates.append(task)

    selected: list[dict[str, Any]] = []
    selected_scoped: list[tuple[str, list[str]]] = []
    selected_resources: list[str] = []
    for task in candidates:
        task_repo = str(task.get("repo") or "")
        if _overlaps_any_scoped(task_repo, task["owned_paths"], selected_scoped):
            continue
        if runner_core.resources_overlap(task.get("exclusive_resources", []), selected_resources):
            continue
        selected.append(task)
        selected_scoped.append((task_repo, list(task["owned_paths"])))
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
    completed_count = counts.get("done", 0) + counts.get("merged", 0) + counts.get("delivered", 0)
    pct = int(round((completed_count / total) * 100)) if total else 100
    wave = compute_ready_wave(state, tasks_doc)
    wave_ids = ", ".join(t["id"] for t in wave) if wave else "No ready tasks right now"

    lines = [
        f"# Harness Status — `{state['project']}`",
        "",
        f"> Updated at: `{state['updated_at']}` | Isolation Mode: `{state['isolation_mode']}`",
        "",
        "## Real-Time Summary",
        "",
        f"- **Progress:** `{completed_count}/{total}` completed (`{pct}%`)",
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
        "verified": "🔎 verified",
        "awaiting_review": "👀 awaiting_review",
        "pr_open": "🔀 pr_open",
        "delivered": "📦 delivered",
        "merged": "✅ merged",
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
    *,
    base_ref: str = "HEAD",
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
        base_ref=base_ref,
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
        if "repo" in t and t["repo"] not in (None, ""):
            if not isinstance(t["repo"], str):
                errors.append(f"{tid}: 'repo' must be a string")
            else:
                try:
                    ws_core._validate_alias(t["repo"])
                except ws_core.WorkspaceError as exc:
                    errors.append(f"{tid}: {exc.message}")
        if "cross_repo_refs" in t and t["cross_repo_refs"]:
            raw_refs = t["cross_repo_refs"]
            if not isinstance(raw_refs, (list, tuple)):
                errors.append(f"{tid}: 'cross_repo_refs' must be a list of '<repo>@<ref>:<path>' strings")
            else:
                for raw_ref in raw_refs:
                    if not isinstance(raw_ref, str):
                        errors.append(f"{tid}: cross_repo_ref {raw_ref!r} must be a string")
                        continue
                    try:
                        ws_core.parse_cross_repo_ref(raw_ref)
                    except ws_core.InvalidCrossRepoRefError as exc:
                        errors.append(f"{tid}: {exc.message}")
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
                overlaps = ws_core.repo_owned_sets_overlap(
                    tasks_by_id[a].get("repo"),
                    tasks_by_id[a]["owned_paths"],
                    tasks_by_id[b].get("repo"),
                    tasks_by_id[b]["owned_paths"],
                )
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
    in_progress_scoped: list[tuple[str, list[str]]] = []
    in_progress_resources: list[str] = []
    for tid, ts in state["tasks"].items():
        if ts["status"] == "in_progress" and ts.get("lease"):
            lease_repo = ts["lease"].get("repo")
            if lease_repo is None and tid in tasks_by_id:
                lease_repo = tasks_by_id[tid].get("repo", "")
            in_progress_scoped.append((str(lease_repo or ""), list(ts["lease"].get("owned_paths", []))))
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
        dep_pol = _task_dependent_policy(task, tasks_doc)
        deps_done = all(
            _is_dep_satisfied(state["tasks"][dep], state, tasks_doc, dependent_policy=dep_pol)
            for dep in task.get("depends_on", [])
        )
        if not deps_done:
            continue
        if _overlaps_any_scoped(task.get("repo"), task["owned_paths"], in_progress_scoped):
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
    live_gate = _has_live_session_signal(session_spec=session_spec, runtime=eco, root=root)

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
                "budget_profile": cfg.budget_profile,
                "handshake_recommended": session.handshake_recommended,
                "fingerprint": router.session_fingerprint(session),
            }
            candidates = _eligible_pending_tasks(state, tasks_doc)
            selected_scoped: list[tuple[str, list[str]]] = []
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
                task_repo = str(task.get("repo") or "")
                if _overlaps_any_scoped(task_repo, task["owned_paths"], selected_scoped):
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
                if task_repo:
                    item["repo"] = task_repo
                if task.get("cross_repo_refs"):
                    item["cross_repo_refs"] = list(task["cross_repo_refs"])
                if eco:
                    item["ecosystem"] = eco
                output.append(item)
                selected_scoped.append((task_repo, list(task["owned_paths"])))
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
                if task.get("repo"):
                    item["repo"] = task["repo"]
                if task.get("cross_repo_refs"):
                    item["cross_repo_refs"] = list(task["cross_repo_refs"])
                if eco:
                    sdir = state_dir(root)
                    item["recommended_model"] = model_for_runtime(
                        ts, eco, routing_doc=routing_doc, level=eff_lvl, cfg=cfg, state_dir_path=sdir
                    )
                    if routing_doc.get("_source") != "routing_json":
                        item["recommended_effort"] = cap.default_selector_for_level(
                            eco, eff_lvl, cfg, state_dir=sdir
                        ).effort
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
        root=root,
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

        dep_pol = _task_dependent_policy(task, tasks_doc)
        unmet = [
            dep for dep in task.get("depends_on", [])
            if not _is_dep_satisfied(state["tasks"][dep], state, tasks_doc, dependent_policy=dep_pol)
        ]
        if unmet:
            print(f"Task {tid} has unmet dependencies: {unmet}", file=sys.stderr)
            return 2

        # Check repo-scoped owned_paths and exclusive_resources conflicts against all active tasks
        task_repo = str(task.get("repo") or "")
        task_resources = list(task.get("exclusive_resources", []))
        for other_id, other_ts in state["tasks"].items():
            if other_id == tid or other_ts["status"] != "in_progress" or not other_ts.get("lease"):
                continue
            other_lease = other_ts["lease"]
            other_repo = other_lease.get("repo")
            if other_repo is None and other_id in tasks_by_id:
                other_repo = tasks_by_id[other_id].get("repo", "")
            conflicts = ws_core.repo_owned_sets_overlap(
                task_repo,
                task["owned_paths"],
                other_repo,
                other_lease.get("owned_paths", []),
            )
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
        wt_base_ref = "HEAD"
        lease_base_branch: str | None = None
        if use_worktree and dep_pol == "stacked_pr" and task.get("depends_on"):
            unmerged_parents: list[str] = []
            for dep_id in task.get("depends_on", []):
                dep_ts = state["tasks"].get(dep_id) or {}
                dep_status = str(dep_ts.get("status") or "").strip().lower()
                is_merged = dep_status in ("merged", "delivered") or bool(dep_ts.get("merged_at") or dep_ts.get("merge_commit"))
                if not is_merged:
                    unmerged_parents.append(dep_id)
            if len(unmerged_parents) == 1:
                parent_branch = delivery_core.default_task_branch(unmerged_parents[0])
                if run_git(main_checkout_root(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{parent_branch}").returncode == 0:
                    wt_base_ref = parent_branch
                    lease_base_branch = parent_branch
        wt_info: runner_core.WorktreeInfo | None = None
        if use_worktree:
            try:
                wt_info = _provision_git_worktree(
                    root,
                    tid,
                    owned_paths=task["owned_paths"],
                    readonly_paths=task.get("readonly_paths", ()),
                    base_ref=wt_base_ref,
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
        if task_repo:
            lease_doc["repo"] = task_repo
        if wt_info is not None:
            lease_doc["worktree_mode"] = wt_info.worktree_mode
            if wt_info.sparse_paths:
                lease_doc["sparse_paths"] = list(wt_info.sparse_paths)
        if lease_base_branch:
            lease_doc["base_branch"] = lease_base_branch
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
    base_ref: str | None = None,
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

    boundary_errors = committed_boundary_violations(root, exec_cwd, task["owned_paths"], base_ref=base_ref)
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


def _resolve_cli_verification_settings(
    root: pathlib.Path,
    task: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[str, list[str], bool]:
    """Resolve `(mode, ci_workflows, push_before_ci)` from CLI flags > workflow > config.json."""
    lay = resolve_layout(root)
    wf = _resolve_task_workflow(root, task, lay)
    wf_ver = _workflow_verification_block(wf)
    cfg_doc = _load_project_config_dict(root, lay)
    cfg_ver = cfg_doc.get("verification") if isinstance(cfg_doc.get("verification"), dict) else {}

    merged_ver: dict[str, Any] = {}
    merged_ver.update(cfg_ver)
    merged_ver.update(wf_ver)

    explicit_mode = getattr(args, "mode", None)
    explicit_wfs_raw = getattr(args, "ci_workflow", None) or []
    explicit_wfs = [str(w).strip() for w in explicit_wfs_raw if str(w).strip()] or None

    resolved = ci_verify_core.resolve_verification_config(
        merged_ver,
        explicit_mode=explicit_mode,
        explicit_ci_workflows=explicit_wfs,
        task=_task_dict_to_spec(task),
    )
    push_flag = bool(getattr(args, "push", False))
    push_before_ci = push_flag or bool(merged_ver.get("push", False))
    return str(resolved["mode"]), list(resolved["ci_workflows"]), push_before_ci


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
        lease_branch = str(lease.get("branch") or "")
        lease_base_branch = lease.get("base_branch")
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
        try:
            ver_mode, ci_workflows, push_before_ci = _resolve_cli_verification_settings(root, task, args)
        except ci_verify_core.CiVerificationError as exc:
            print(f"VERIFY ERROR: {exc}", file=sys.stderr)
            return 2
        commands = list(task["verify_commands"])
        append_event(
            root,
            "VERIFY_STARTED",
            {
                "task_id": tid,
                "agent_id": args.agent,
                "attempt": attempt,
                "cwd": str(exec_cwd),
                "mode": ver_mode,
            },
            now=now,
        )

    # Execute verification commands OUTSIDE the global harness lock so other parallel subagents are never blocked!
    if ver_mode == "local":
        receipt = build_verification_receipt(
            root,
            task,
            exec_cwd,
            args.agent,
            attempt,
            claimed_at,
            cmd_timeout=args.cmd_timeout,
            keep_going=args.keep_going,
            now_override=args.now,
            base_ref=lease_base_branch,
        )
    else:
        if _git_repo(exec_cwd):
            dirty = [
                p for p in sec.uncommitted_changes(exec_cwd)
                if not p.startswith(".worktrees/") and not _is_managed_dep_symlink(exec_cwd, p)
            ]
            if dirty:
                print(
                    f"HARD GATE REJECTED: DIRTY_WORKTREE: commit all changes before {ver_mode} verification: {dirty}",
                    file=sys.stderr,
                )
                return 3
        try:
            ci_provider = load_ci_provider(
                uri=getattr(args, "ci_provider", None),
                root=_config_root(root),
            )
            hybrid_res = ci_verify_core.verify_task_with_mode(
                mode=ver_mode,
                worktree=exec_cwd,
                branch=lease_branch,
                local_commands=commands if ver_mode == "hybrid" else (),
                ci_workflows=ci_workflows,
                ci_provider=ci_provider,
                push_before_ci=push_before_ci,
                require_clean_worktree=False,
                cmd_timeout=args.cmd_timeout,
                keep_going=args.keep_going,
            )
        except (ci_verify_core.CiVerificationError, HarnessError) as exc:
            print(f"VERIFY ERROR ({ver_mode}): {exc}", file=sys.stderr)
            return 1

        results: list[dict[str, Any]] = [r.to_dict() for r in hybrid_res.local_results]
        all_passed = bool(hybrid_res.passed)
        boundary_errors = committed_boundary_violations(root, exec_cwd, task["owned_paths"], base_ref=lease_base_branch)
        if boundary_errors:
            all_passed = False
            results.append(
                {
                    "command": "<harness: committed + uncommitted owned_paths boundary>",
                    "exit_code": 3,
                    "duration_ms": 0,
                    "stdout_tail": "",
                    "stderr_tail": "; ".join(boundary_errors),
                }
            )
        verified_now = utc_now(args.now)
        hybrid_dict = hybrid_res.to_dict()
        ci_ev = hybrid_dict.get("ci_evidence") or {}
        receipt = {
            "task_id": task["id"],
            "attempt": attempt,
            "agent_id": args.agent,
            "claimed_at": claimed_at,
            "verified_at": iso_format(verified_now),
            "cwd": str(exec_cwd),
            "verification_mode": ver_mode,
            "commands": commands if ver_mode == "hybrid" else [],
            "results": results,
            "passed": all_passed,
            "head_sha": hybrid_res.head_sha,
            "tree_sha": hybrid_res.tree_sha,
            "ci_evidence": ci_ev,
        }
        receipt["digest"] = receipt_digest(receipt)
        receipt["hmac"] = receipt_hmac(root, receipt)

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
            lv_entry: dict[str, Any] = {
                "attempt": attempt,
                "passed": all_passed,
                "verified_at": receipt["verified_at"],
                "receipt": str(display_path(rpath, root)),
                "exit_codes": [r["exit_code"] for r in results],
            }
            if ver_mode != "local":
                lv_entry["mode"] = ver_mode
                lv_entry["ci_passed"] = bool((receipt.get("ci_evidence") or {}).get("passed", False))
            ts["last_verification"] = lv_entry
            # Renew heartbeat automatically on verify
            ts["lease"]["last_heartbeat"] = iso_format(verified_now)
            persist_state(root, state, tasks_doc, now=verified_now)
            ev_payload: dict[str, Any] = {
                "task_id": tid,
                "agent_id": args.agent,
                "attempt": attempt,
                "exit_codes": [r["exit_code"] for r in results],
            }
            if ver_mode != "local":
                ev_payload["mode"] = ver_mode
                ev_payload["ci_passed"] = bool((receipt.get("ci_evidence") or {}).get("passed", False))
            append_event(
                root,
                "VERIFY_PASSED" if all_passed else "VERIFY_FAILED",
                ev_payload,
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
        ver_mode = str(receipt.get("verification_mode") or "local").strip().lower()
        if ver_mode == "ci":
            if not receipt.get("ci_evidence"):
                print("HARD GATE REJECTED: CI-mode receipt is missing ci_evidence.", file=sys.stderr)
                return 3
        else:
            if receipt.get("commands") != task["verify_commands"] or len(receipt.get("results", [])) != len(task["verify_commands"]):
                print("HARD GATE REJECTED: Receipt commands do not match task verify_commands.", file=sys.stderr)
                return 3
        if any(r.get("exit_code") != 0 for r in receipt.get("results", [])):
            print("HARD GATE REJECTED: One or more verification commands failed.", file=sys.stderr)
            return 3

        # Ownership boundary enforcement when git is active
        lease_base_branch = lease.get("base_branch")
        if not args.skip_ownership_check:
            violations = check_git_owned_boundaries(exec_cwd, task["owned_paths"]) + committed_boundary_violations(
                root, exec_cwd, task["owned_paths"], base_ref=lease_base_branch
            )
            if violations:
                print(
                    f"HARD GATE REJECTED: Modified files outside owned_paths for {tid}: {violations}",
                    file=sys.stderr,
                )
                return 3

        worktree_info: dict[str, Any] = {"worktree_path": lease.get("worktree_path"), "branch": lease.get("branch")}
        if lease_base_branch:
            worktree_info["base_branch"] = lease_base_branch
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
                    ci_evidence=receipt.get("ci_evidence") or {},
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
    live_gate = _has_live_session_signal(session_spec=session_spec, runtime=eco, root=root)

    grant_id: str | None = None
    sdir = state_dir(root)
    single_model = len(cap.default_selectors_for_runtime(eco, state_dir=sdir)) <= 1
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
        model = model_for_runtime(ts, eco, routing_doc=routing_doc, level=effective_level, cfg=cfg, state_dir_path=sdir)
        effort_display = (
            cap.default_selector_for_level(eco, effective_level, cfg, state_dir=sdir).effort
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
    if task.get("repo"):
        lines.append(f"- **Repo:** `{task['repo']}`")
    if task.get("request"):
        lines.append(f"- **Request:** \"{task['request']}\"")
    lines.append("- **Owned Paths:** " + ", ".join(f"`{p}`" for p in task["owned_paths"]))
    if task.get("cross_repo_refs"):
        lines.append("- **Cross-Repo Refs:** " + ", ".join(f"`{r}`" for r in task["cross_repo_refs"]))
    lines.append("- **Verification:** " + " · ".join(f"`{c}`" for c in task["verify_commands"]))
    lines.append("- **Definition of Done:**")
    lines.extend(f"  - {d}" for d in task["dod"])
    return "\n".join(lines) + "\n"


def cmd_add_task(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    raw_repo = getattr(args, "repo", None)
    repo_clean = ""
    if raw_repo is not None and str(raw_repo).strip():
        try:
            repo_clean = ws_core._validate_alias(str(raw_repo))
        except ws_core.WorkspaceError as exc:
            print(f"[ERROR] {exc.message}", file=sys.stderr)
            return 2

    validated_cross_refs: list[str] = []
    for raw_ref in getattr(args, "cross_repo_ref", None) or []:
        try:
            parsed_ref = ws_core.parse_cross_repo_ref(str(raw_ref))
        except ws_core.InvalidCrossRepoRefError as exc:
            print(f"[ERROR] {exc.message}", file=sys.stderr)
            return 2
        validated_cross_refs.append(parsed_ref.raw)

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
        if repo_clean:
            task["repo"] = repo_clean
        if validated_cross_refs:
            task["cross_repo_refs"] = validated_cross_refs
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


def _validate_receipt_ci_evidence_dict(
    receipt: dict[str, Any],
    expected_head: str,
    *,
    require_ci: bool = False,
) -> str | None:
    ci_ev = receipt.get("ci_evidence")
    problems = sec._validate_receipt_ci_evidence(
        ci_ev if isinstance(ci_ev, dict) else (ci_ev if ci_ev else None),
        current_head=expected_head,
        require_ci=require_ci,
    )
    if problems:
        return "; ".join(problems)
    return None


def latest_receipt_check(
    root: pathlib.Path,
    tid: str,
    ts: dict[str, Any],
    *,
    require_hmac: bool = False,
    expected_head: str | None = None,
    require_ci: bool = False,
) -> str | None:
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
    ci_ev = receipt.get("ci_evidence")
    ver_mode = str(receipt.get("verification_mode") or "local").strip().lower()
    if not receipt.get("passed") or any(r.get("exit_code") != 0 for r in results):
        return f"receipt {display_path(rpath, root)} did not pass"
    if not results and not (ver_mode == "ci" and ci_ev):
        return f"receipt {display_path(rpath, root)} did not pass"
    check_head = str(expected_head or receipt.get("head_sha") or "").strip()
    ci_problem = _validate_receipt_ci_evidence_dict(receipt, check_head, require_ci=require_ci)
    if ci_problem:
        return f"receipt {display_path(rpath, root)} CI evidence invalid: {ci_problem}"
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


def _build_tasks_spec_map(
    root: pathlib.Path,
    state: dict[str, Any],
    tasks_doc: dict[str, Any],
) -> dict[str, TaskSpec]:
    """Build live `TaskSpec` objects combining board definitions with current runtime `state.json`."""
    board_specs = _load_board_specs_map(root) if _board_active(main_checkout_root(root)) else {}
    specs: dict[str, TaskSpec] = {}
    for task in tasks_doc.get("tasks", []):
        tid = str(task["id"])
        base_spec = board_specs.get(tid) or _task_dict_to_spec(task)
        ts = state.get("tasks", {}).get(tid) or {}
        raw_st = str(ts.get("status") or base_spec.status.value).strip().lower()
        if raw_st == "merged" or (
            raw_st == "done" and (ts.get("merged_at") or ts.get("merge_commit") or ts.get("completed_no_worktree"))
        ):
            eff_status = TaskStatus.MERGED
        elif raw_st == "done":
            eff_status = TaskStatus.VERIFIED
        else:
            try:
                eff_status = TaskStatus.coerce(raw_st)
            except ValueError:
                eff_status = base_spec.status

        pr_url = str(ts.get("pr_url") or base_spec.pr_url or "")
        raw_pr_num = ts.get("pr_number") if ts.get("pr_number") is not None else base_spec.pr_number
        pr_number = int(raw_pr_num) if raw_pr_num is not None else None
        delivery_status = str(ts.get("delivery_status") or base_spec.delivery_status or "")
        merge_commit = ts.get("merge_commit") or base_spec.merge_commit

        specs[tid] = dataclasses.replace(
            base_spec,
            status=eff_status,
            merge_commit=merge_commit,
            pr_url=pr_url,
            pr_number=pr_number,
            delivery_status=delivery_status,
        )
    return specs


def _execute_local_merge(
    args: argparse.Namespace,
    *,
    default_into: str | None = None,
    include_strategy_field: bool = False,
) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    lay = resolve_layout(root)
    trailer_mode = lay.trailers if lay is not None else "commit"
    is_stealth = bool(lay is not None and lay.is_stealth)
    local_only = bool(lay is not None and lay.lease_sync == "local-only")
    gov = load_governance(root)
    into = (
        getattr(args, "into", None)
        or getattr(args, "base", None)
        or default_into
        or gov.get("protected_branch", "main")
    )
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
        ci_problem = _validate_receipt_ci_evidence_dict(receipt, str(receipt["head_sha"]))
        if ci_problem:
            print(f"MERGE REJECTED: {tid}: CI evidence invalid: {ci_problem}.", file=sys.stderr)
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
            dry_out: dict[str, Any] = {
                "dry_run": True,
                "task_id": tid,
                "branch": branch,
                "into": into,
                "commits": ahead,
                "message": message,
                "trailer_mode": trailer_mode,
            }
            if include_strategy_field:
                dry_out["strategy"] = "local-merge"
            print(json.dumps(dry_out, indent=2, ensure_ascii=False))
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
        ts["delivery_status"] = "merged"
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
    out: dict[str, Any] = {
        "merged": True,
        "task_id": tid,
        "branch": branch,
        "into": into,
        "merge_commit": merge_commit,
        "commits": ahead,
        "branch_deleted": deleted_branch,
        "trailer_mode": trailer_mode,
    }
    if include_strategy_field:
        out["strategy"] = "local-merge"
        out["delivered"] = True
        out["status"] = "merged"
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    """Backwards-compatible alias for `deliver --strategy local-merge`."""
    return _execute_local_merge(args, include_strategy_field=False)


def _collect_coordinated_pr_tasks(
    task_spec: TaskSpec,
    tasks_by_id: dict[str, TaskSpec],
) -> list[TaskSpec]:
    """Select sibling/connected tasks for coordinated multi-repo PR cross-linking."""
    adj: dict[str, set[str]] = {tid: set() for tid in tasks_by_id}
    for tid, spec in tasks_by_id.items():
        for dep in spec.depends_on:
            if dep in tasks_by_id:
                adj[tid].add(dep)
                adj[dep].add(tid)

    component: set[str] = set()
    stack = [task_spec.id]
    while stack:
        curr = stack.pop()
        if curr in component:
            continue
        component.add(curr)
        stack.extend(adj.get(curr, ()) - component)

    selected: dict[str, TaskSpec] = {task_spec.id: task_spec}
    for other_id, other in tasks_by_id.items():
        if other_id == task_spec.id:
            continue
        other_has_pr = other.pr_number is not None or bool(other.pr_url)
        in_comp = other_id in component
        same_scope = (
            (bool(task_spec.phase) and other.phase == task_spec.phase)
            or (bool(task_spec.plan_doc) and other.plan_doc == task_spec.plan_doc)
        )
        if in_comp and (bool(task_spec.repo) or bool(other.repo) or other_has_pr):
            selected[other_id] = other
        elif bool(task_spec.repo) and bool(other.repo) and same_scope and (other_has_pr or other.repo != task_spec.repo):
            selected[other_id] = other
        elif other_has_pr and bool(other.repo) and same_scope:
            selected[other_id] = other

    if len(selected) < 2:
        return []
    has_repo = any(bool(s.repo) for s in selected.values())
    has_sibling_pr = any(
        (s.id != task_spec.id) and (s.pr_number is not None or bool(s.pr_url))
        for s in selected.values()
    )
    if not (has_repo or has_sibling_pr):
        return []
    return list(selected.values())


def _inject_coordinated_pr_block(base_body: str, coord_block: str, *, stealth: bool) -> str:
    block = coord_block.strip()
    if not block:
        return base_body
    if not stealth and "\n\n---\n\n" in base_body:
        head, tail = base_body.rsplit("\n\n---\n\n", 1)
        return f"{head}\n\n{block}\n\n---\n\n{tail}"
    return f"{base_body}\n\n{block}".strip()


def cmd_deliver(args: argparse.Namespace) -> int:
    """Deliver a verified task branch using an explicit strategy (`local-merge`, `pull-request`, `branch-only`)."""
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    lay = resolve_layout(root)
    gov = load_governance(root)
    protected = gov.get("protected_branch", "main")
    cfg_doc = _load_project_config_dict(root, lay)
    cfg_delivery = cfg_doc.get("delivery") if isinstance(cfg_doc.get("delivery"), dict) else {}
    local_only = bool(lay is not None and lay.lease_sync == "local-only")
    default_stealth = bool(lay is not None and (lay.is_stealth or lay.trailers != "commit"))

    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        if tid not in tasks_by_id:
            print(f"Unknown task: {tid}", file=sys.stderr)
            return 1
        task = tasks_by_id[tid]
        ts = state["tasks"][tid]

        wf = _resolve_task_workflow(root, task, lay)
        wf_delivery = _workflow_delivery_block(wf)

        dep_policy_override = getattr(args, "dependent_policy", None)
        if getattr(args, "stacked", False) and not dep_policy_override:
            dep_policy_override = "stacked_pr"

        explicit_base = getattr(args, "base", None) or getattr(args, "into", None)
        remote_name = (
            str(wf_delivery.get("remote") or "").strip()
            or str(cfg_delivery.get("remote") or "").strip()
            or "origin"
        )
        push_arg = getattr(args, "push", None)
        if push_arg is not None:
            effective_push: bool | None = bool(push_arg)
        elif "push" in wf_delivery or "push" in cfg_delivery:
            effective_push = None
        elif local_only:
            effective_push = False
        else:
            remotes = run_git(main_checkout_root(root), "remote").stdout.split() if _git_repo(root) else []
            effective_push = remote_name in remotes

        try:
            policy = delivery_core.resolve_delivery_policy(
                strategy=getattr(args, "strategy", None),
                workflow_delivery=wf_delivery,
                config_delivery=cfg_delivery,
                merge_owner=getattr(args, "merge_owner", None),
                dependent_policy=dep_policy_override,
                base_branch=protected if not wf_delivery.get("base_branch") and not cfg_delivery.get("base_branch") else None,
                stealth=True if default_stealth else None,
                draft=getattr(args, "draft", None),
                push=effective_push,
            )
        except delivery_core.DeliveryError as exc:
            print(f"DELIVERY REJECTED: {exc}", file=sys.stderr)
            return 2

    if policy.strategy == "local-merge":
        return _execute_local_merge(args, default_into=policy.base_branch, include_strategy_field=True)

    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        tasks_by_id = {t["id"]: t for t in tasks_doc["tasks"]}
        tid = args.task_id
        task = tasks_by_id[tid]
        ts = state["tasks"][tid]

        allowed_statuses = {"done", "verified"}
        if policy.strategy == "pull-request":
            allowed_statuses.update({"awaiting_review", "pr_open"})
        if ts["status"] not in allowed_statuses:
            print(f"DELIVERY REJECTED: {tid} is not ready for delivery (status: {ts['status']}).", file=sys.stderr)
            return 3

        branch = (ts.get("completed_worktree") or {}).get("branch") or delivery_core.default_task_branch(tid)
        main_root = main_checkout_root(root) if _git_repo(root) else root
        if run_git(main_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
            print(f"DELIVERY REJECTED: branch {branch} does not exist.", file=sys.stderr)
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
                print(
                    f"DELIVERY REJECTED: worktree {wt_rel} has uncommitted changes (commit them on {branch} first):\n"
                    + "\n".join(wt_dirty),
                    file=sys.stderr,
                )
                return 2

        branch_head = run_git(main_root, "rev-parse", f"{branch}^{{commit}}").stdout.strip()
        branch_tree = run_git(main_root, "rev-parse", f"{branch}^{{tree}}").stdout.strip()
        problem = latest_receipt_check(root, tid, ts, require_hmac=True)
        if problem:
            print(f"DELIVERY REJECTED: {tid}: {problem}.", file=sys.stderr)
            return 3
        receipt = load_json(receipt_path_for(root, tid, ts.get("attempt", 1)))
        if not receipt.get("head_sha") or not receipt.get("tree_sha"):
            print(
                f"DELIVERY REJECTED: {tid}: verification receipt missing mandatory head_sha/tree_sha binding.",
                file=sys.stderr,
            )
            return 3
        if receipt["tree_sha"] != branch_tree:
            print(
                f"DELIVERY REJECTED: {branch} tree {branch_tree[:10]} differs from verified tree "
                f"{receipt['tree_sha'][:10]} (moved after verify).",
                file=sys.stderr,
            )
            return 3
        if run_git(main_root, "merge-base", "--is-ancestor", receipt["head_sha"], branch_head).returncode != 0:
            print(
                f"DELIVERY REJECTED: {branch} head {branch_head[:10]} is not descended from verified head "
                f"{receipt['head_sha'][:10]} (moved after verify).",
                file=sys.stderr,
            )
            return 3
        ci_problem = _validate_receipt_ci_evidence_dict(receipt, str(receipt["head_sha"]))
        if ci_problem:
            print(f"DELIVERY REJECTED: {tid}: CI evidence invalid: {ci_problem}.", file=sys.stderr)
            return 3

        tasks_by_id_specs = _build_tasks_spec_map(root, state, tasks_doc)
        task_spec = tasks_by_id_specs[tid]

        boundary_base = (ts.get("completed_worktree") or {}).get("base_branch") or explicit_base or protected
        if run_git(main_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{boundary_base}").returncode != 0:
            boundary_base = protected
        try:
            bad = sec.check_owned_boundaries(
                main_root,
                task["owned_paths"],
                boundary_base,
                head=branch,
                include_uncommitted=False,
            ).violations
        except Exception:
            bad = ()
        if bad:
            print(f"DELIVERY REJECTED: {branch} commits files outside owned_paths: {list(bad)}", file=sys.stderr)
            return 3

        provider = None
        if policy.strategy == "pull-request":
            try:
                provider = load_delivery_provider(
                    uri=getattr(args, "delivery_provider", None),
                    root=_config_root(root),
                )
            except HarnessError as exc:
                print(f"DELIVERY REJECTED: {exc}", file=sys.stderr)
                return 2

        receipt_for_pr = dict(receipt)
        if "exit_codes" not in receipt_for_pr and isinstance(receipt.get("results"), list):
            receipt_for_pr["exit_codes"] = [int(r.get("exit_code", 0)) for r in receipt["results"]]
        if "hmac_sha256" not in receipt_for_pr and receipt.get("hmac"):
            receipt_for_pr["hmac_sha256"] = receipt["hmac"]

        ci_ev_for_pr = receipt.get("ci_evidence") if isinstance(receipt.get("ci_evidence"), dict) else None
        extra_trailers = list(getattr(args, "trailer", None) or [])
        coordinated_meta: dict[str, Any] | None = None
        pr_body_override: str | None = None

        if policy.strategy == "pull-request":
            coord_tasks = _collect_coordinated_pr_tasks(task_spec, tasks_by_id_specs)
            if coord_tasks:
                try:
                    coord_data = ws_core.build_coordinated_pr_links(coord_tasks, stealth=policy.stealth)
                    coord_block = coord_data.get("pr_blocks", {}).get(tid, "").strip()
                    if coord_block:
                        resolved_base, is_stacked = delivery_core.resolve_delivery_base_branch(
                            task_spec,
                            default_base=policy.base_branch,
                            explicit_base=explicit_base,
                            dependent_policy=policy.dependent_policy,
                            tasks_by_id=tasks_by_id_specs,
                        )
                        base_pr_body = delivery_core.render_pr_body(
                            task_spec,
                            summary=str(ts.get("summary") or ""),
                            receipt=receipt_for_pr,
                            ci_evidence=ci_ev_for_pr,
                            base_branch=resolved_base,
                            stacked=is_stacked,
                            stealth=policy.stealth,
                            extra_trailers=extra_trailers,
                        )
                        pr_body_override = _inject_coordinated_pr_block(
                            base_pr_body,
                            coord_block,
                            stealth=policy.stealth,
                        )
                        coordinated_meta = {
                            "stealth": coord_data["stealth"],
                            "merge_order": coord_data["merge_order"],
                            "merge_waves": coord_data["merge_waves"],
                            "ordered_prs": coord_data["ordered_prs"],
                        }
                except ws_core.WorkspaceError:
                    coordinated_meta = None
                    pr_body_override = None

        try:
            result = delivery_core.deliver_task(
                task_spec,
                policy=policy,
                branch=branch,
                repo_root=main_root,
                delivery_provider=provider,
                receipt=receipt_for_pr,
                ci_evidence=ci_ev_for_pr,
                summary=str(ts.get("summary") or ""),
                body=pr_body_override,
                tasks_by_id=tasks_by_id_specs,
                explicit_base=explicit_base,
                extra_trailers=extra_trailers,
                dry_run=bool(getattr(args, "dry_run", False)),
            )
        except (delivery_core.DeliveryError, HarnessError) as exc:
            print(f"DELIVERY FAILED: {exc}", file=sys.stderr)
            return 1

        if getattr(args, "dry_run", False):
            out_dry = result.to_dict()
            out_dry["dry_run"] = True
            out_dry["policy"] = policy.to_dict()
            if coordinated_meta is not None:
                out_dry["coordinated_prs"] = coordinated_meta
            print(json.dumps(out_dry, indent=2, ensure_ascii=False))
            return 0

        if policy.strategy == "branch-only":
            new_status = TaskStatus.DELIVERED.value
            ts["status"] = new_status
            ts["delivery_status"] = new_status
            ts["delivered_at"] = iso_format(now)
            persist_state(root, state, tasks_doc, now=now)
            _sync_board_delivery_fields(root, tid, status=new_status, delivery_status=new_status)
            append_event(
                root,
                "TASK_DELIVERED",
                {
                    "task_id": tid,
                    "strategy": "branch-only",
                    "branch": branch,
                    "status": new_status,
                },
                now=now,
            )
        else:
            if result.merged or result.status == TaskStatus.MERGED.value:
                new_status = TaskStatus.MERGED.value
                ts["status"] = new_status
                ts["delivery_status"] = new_status
                ts["merged_at"] = iso_format(now)
                if result.merge_commit:
                    ts["merge_commit"] = result.merge_commit
                if wt_dir.exists():
                    cleanup_git_worktree(root, wt_rel)
                    run_git(main_root, "worktree", "prune")
            else:
                new_status = (
                    result.status
                    if result.status in (TaskStatus.AWAITING_REVIEW.value, TaskStatus.PR_OPEN.value)
                    else TaskStatus.AWAITING_REVIEW.value
                )
                ts["status"] = new_status
                ts["delivery_status"] = new_status
                ts["delivered_at"] = iso_format(now)

            if result.pr_url:
                ts["pr_url"] = result.pr_url
            if result.pr_number is not None:
                ts["pr_number"] = result.pr_number
            persist_state(root, state, tasks_doc, now=now)
            _sync_board_delivery_fields(
                root,
                tid,
                status=new_status,
                merge_commit=result.merge_commit or None,
                pr_url=result.pr_url or None,
                pr_number=result.pr_number,
                delivery_status=new_status,
            )
            append_event(
                root,
                "TASK_DELIVERED",
                {
                    "task_id": tid,
                    "strategy": "pull-request",
                    "branch": branch,
                    "status": new_status,
                    "pr_number": result.pr_number,
                    "pr_url": result.pr_url,
                    "merged": result.merged,
                    "stealth": policy.stealth,
                },
                now=now,
            )
            if result.merged:
                append_event(
                    root,
                    "TASK_MERGED",
                    {
                        "task_id": tid,
                        "branch": branch,
                        "merge_commit": result.merge_commit,
                        "pr_number": result.pr_number,
                        "pr_url": result.pr_url,
                        "source": "deliver",
                    },
                    now=now,
                )

    out_payload = result.to_dict()
    out_payload["delivered"] = True
    out_payload["status"] = new_status
    out_payload["policy"] = policy.to_dict()
    if coordinated_meta is not None:
        out_payload["coordinated_prs"] = coordinated_meta
    print(json.dumps(out_payload, indent=2, ensure_ascii=False))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """Synchronize open PR deliveries via DeliveryProvider, unlock dependents, and clean completed worktrees."""
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    lay = resolve_layout(root)
    main_root = main_checkout_root(root) if _git_repo(root) else root

    try:
        provider = load_delivery_provider(
            uri=getattr(args, "delivery_provider", None),
            root=_config_root(root),
        )
    except HarnessError as exc:
        print(f"SYNC ERROR: {exc}", file=sys.stderr)
        return 2

    cleaned_worktrees: list[str] = []
    with harness_lock(root):
        state, tasks_doc, _ = load_or_init_state(root, now=now)
        specs_map = _build_tasks_spec_map(root, state, tasks_doc)
        task_specs = list(specs_map.values())

        try:
            transitions = delivery_core.sync_deliveries(
                task_specs,
                delivery_provider=provider,
                branch_resolver=lambda spec: (
                    (state["tasks"].get(spec.id) or {}).get("completed_worktree") or {}
                ).get("branch")
                or delivery_core.default_task_branch(spec.id),
                board=None,
            )
        except HarnessError as exc:
            print(f"SYNC ERROR: {exc}", file=sys.stderr)
            return 1

        for tr in transitions:
            tid = tr.task_id
            ts = state["tasks"].get(tid)
            if ts is None:
                continue
            if tr.pr_url:
                ts["pr_url"] = tr.pr_url
            if tr.pr_number is not None:
                ts["pr_number"] = tr.pr_number

            if tr.merged:
                ts["status"] = TaskStatus.MERGED.value
                ts["delivery_status"] = TaskStatus.MERGED.value
                ts["merged_at"] = iso_format(now)
                if tr.merge_commit:
                    ts["merge_commit"] = tr.merge_commit

                default_wt = str(lay.worktrees_dir / tid) if lay is not None else f"{WORKTREES_DIR_NAME}/{tid}"
                wt_rel = (ts.get("completed_worktree") or {}).get("worktree_path") or default_wt
                wt_dir = resolve_worktree_path(root, wt_rel)
                if wt_dir.exists():
                    cleanup_git_worktree(root, wt_rel)
                    run_git(main_root, "worktree", "prune")
                    cleaned_worktrees.append(wt_rel)

                _sync_board_delivery_fields(
                    root,
                    tid,
                    status=TaskStatus.MERGED.value,
                    merge_commit=tr.merge_commit or None,
                    pr_url=tr.pr_url or None,
                    pr_number=tr.pr_number,
                    delivery_status=TaskStatus.MERGED.value,
                )
                append_event(
                    root,
                    "TASK_MERGED",
                    {
                        "task_id": tid,
                        "source": "sync",
                        "merge_commit": tr.merge_commit,
                        "pr_number": tr.pr_number,
                        "pr_url": tr.pr_url,
                        "unlocked_dependents": list(tr.unlocked_dependents),
                    },
                    now=now,
                )
            else:
                ts["delivery_status"] = tr.new_status
                if tr.new_status in (TaskStatus.PR_OPEN.value, TaskStatus.AWAITING_REVIEW.value):
                    ts["status"] = tr.new_status
                _sync_board_delivery_fields(
                    root,
                    tid,
                    status=tr.new_status if tr.new_status in (TaskStatus.PR_OPEN.value, TaskStatus.AWAITING_REVIEW.value) else None,
                    pr_url=tr.pr_url or None,
                    pr_number=tr.pr_number,
                    delivery_status=tr.new_status,
                )
                append_event(
                    root,
                    "TASK_DELIVERY_SYNCED",
                    {
                        "task_id": tid,
                        "previous_status": tr.previous_status,
                        "new_status": tr.new_status,
                        "pr_number": tr.pr_number,
                        "pr_url": tr.pr_url,
                    },
                    now=now,
                )

        if transitions:
            persist_state(root, state, tasks_doc, now=now)

        ready_wave = [t["id"] for t in compute_ready_wave(state, tasks_doc)]

    report = {
        "synced": len(transitions),
        "merged_tasks": [tr.task_id for tr in transitions if tr.merged],
        "unlocked_dependents": sorted({dep for tr in transitions for dep in tr.unlocked_dependents}),
        "cleaned_worktrees": cleaned_worktrees,
        "ready_wave": ready_wave,
        "transitions": [tr.to_dict() for tr in transitions],
    }
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        if not transitions:
            print("No PR delivery state changes detected.")
        else:
            print(f"Synced {len(transitions)} PR delivery transition(s):")
            for tr in transitions:
                extra = f" (unlocked: {', '.join(tr.unlocked_dependents)})" if tr.unlocked_dependents else ""
                print(f"  - {tr.task_id}: {tr.previous_status} -> {tr.new_status}{extra}")
        if cleaned_worktrees:
            print(f"Cleaned worktrees: {', '.join(cleaned_worktrees)}")
        if ready_wave:
            print(f"Ready wave: {', '.join(ready_wave)}")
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


def committed_boundary_violations(
    root: pathlib.Path,
    exec_cwd: pathlib.Path,
    owned_paths: list[str],
    *,
    base_ref: str | None = None,
) -> list[str]:
    """Committed (`<merge-base>..HEAD`) files outside owned_paths; empty outside git or on the base branch itself."""
    if not _git_repo(exec_cwd):
        return []
    protected = base_ref or load_governance(root).get("protected_branch", "main")
    if run_git(exec_cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{protected}").returncode != 0:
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
        ci_problem = _validate_receipt_ci_evidence_dict(receipt, head)
        if ci_problem:
            return f"CI evidence rejected: {ci_problem}"
        if [
            p for p in sec.uncommitted_changes(exec_cwd)
            if not p.startswith(".worktrees/") and not _is_managed_dep_symlink(exec_cwd, p)
        ]:
            return "Worktree has uncommitted changes after verify; commit them and re-run verify."
    return None


def _sync_board_delivery_fields(
    root: pathlib.Path,
    tid: str,
    *,
    status: str | None = None,
    merge_commit: str | None = None,
    pr_url: str | None = None,
    pr_number: int | None = None,
    delivery_status: str | None = None,
) -> None:
    """Persist delivery status and PR metadata cleanly onto the active TaskBoardProvider."""
    target = main_checkout_root(root)
    if not _board_active(target):
        return
    board = board_for(target)
    existing = board.get_task(tid)
    if existing is None:
        return
    updates: dict[str, Any] = {}
    if status is not None:
        updates["status"] = TaskStatus.coerce(status)
    if merge_commit is not None:
        updates["merge_commit"] = merge_commit
    if pr_url is not None:
        updates["pr_url"] = pr_url
    if pr_number is not None:
        updates["pr_number"] = int(pr_number)
    if delivery_status is not None:
        updates["delivery_status"] = delivery_status
    if not updates:
        return
    with contextlib.suppress(Exception):
        board.save_task(dataclasses.replace(existing, **updates))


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
        dep_pol = _task_dependent_policy(task, tasks_doc)
        unmet = [
            d for d in task.get("depends_on", [])
            if not _is_dep_satisfied(state["tasks"][d], state, tasks_doc, dependent_policy=dep_pol)
        ]
        if unmet:
            raise LeaseConflictError(f"Task {task_id} has unmet dependencies: {unmet}")
        task_repo = str(task.get("repo") or "")
        task_resources = list(task.get("exclusive_resources", []))
        for other_id, other_ts in state["tasks"].items():
            if other_id == task_id or other_ts["status"] != "in_progress" or not other_ts.get("lease"):
                continue
            other_lease = other_ts["lease"]
            other_repo = other_lease.get("repo")
            if other_repo is None and other_id in tasks_by_id:
                other_repo = tasks_by_id[other_id].get("repo", "")
            conflicts = ws_core.repo_owned_sets_overlap(
                task_repo,
                task["owned_paths"],
                other_repo,
                other_lease.get("owned_paths", []),
            )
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
                **({"repo": task["repo"]} if task.get("repo") else {}),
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


def _resolve_workspace_for_cli(args: argparse.Namespace) -> ws_core.WorkspaceConfig:
    explicit = getattr(args, "workspace", None)
    if explicit is not None and str(explicit).strip():
        return ws_core.load_workspace(str(explicit).strip())
    probe = pathlib.Path(args.root).resolve() if getattr(args, "root", None) else pathlib.Path.cwd().resolve()
    ws = ws_core.discover_workspace(probe)
    if ws is None:
        raise ws_core.WorkspaceError(
            "WORKSPACE_NOT_FOUND",
            f"No multi-repo workspace discovered from {probe}. "
            "Pass --workspace <name|path> or run from inside a workspace directory.",
        )
    return ws


def _workspace_error_exit_code(exc: ws_core.WorkspaceError) -> int:
    if isinstance(exc, ws_core.InvalidCrossRepoRefError):
        return 2
    if exc.code in {
        "INVALID_WORKSPACE_NAME",
        "INVALID_WORKSPACE_MODE",
        "INVALID_WORKSPACE_CONFIG",
        "INVALID_REPO_ALIAS",
        "WORKSPACE_DIR_REQUIRED",
        "WORKSPACE_IS_GIT_REPO",
        "NOT_A_GIT_REPO",
        "DEPENDENCY_CYCLE",
    }:
        return 2
    return 1


def cmd_workspace_create(args: argparse.Namespace) -> int:
    if args.virtual and args.dir:
        print("[ERROR] Cannot pass both --virtual and --dir to 'workspace create'.", file=sys.stderr)
        return 2

    cwd = pathlib.Path.cwd().resolve()
    ws_dir: pathlib.Path | None = None
    if not args.virtual:
        if args.dir:
            raw_dir = pathlib.Path(args.dir).expanduser()
            ws_dir = raw_dir.resolve() if raw_dir.is_absolute() else (cwd / raw_dir).resolve()
        else:
            ws_dir = pathlib.Path(args.root).resolve() if args.root else cwd

    parsed_repos: list[tuple[str, pathlib.Path | str]] = []
    for raw_spec in args.repo or []:
        if "=" not in raw_spec:
            print(
                f"[ERROR] Invalid --repo value {raw_spec!r}: expected <alias>=<path>.",
                file=sys.stderr,
            )
            return 2
        alias_part, path_part = raw_spec.split("=", 1)
        alias_clean = alias_part.strip()
        path_clean = path_part.strip()
        if not alias_clean or not path_clean:
            print(
                f"[ERROR] Invalid --repo value {raw_spec!r}: both alias and path must be non-empty.",
                file=sys.stderr,
            )
            return 2
        candidate_path = pathlib.Path(path_clean).expanduser()
        if candidate_path.is_absolute():
            resolved_repo: pathlib.Path | str = candidate_path.resolve()
        elif args.virtual:
            resolved_repo = (cwd / candidate_path).resolve()
        elif (cwd / candidate_path).exists():
            resolved_repo = (cwd / candidate_path).resolve()
        else:
            resolved_repo = path_clean
        parsed_repos.append((alias_clean, resolved_repo))

    docs_dir_arg: pathlib.Path | None = None
    if args.docs_dir:
        raw_docs = pathlib.Path(args.docs_dir).expanduser()
        docs_dir_arg = raw_docs.resolve() if raw_docs.is_absolute() else (cwd / raw_docs).resolve()

    try:
        ws = ws_core.create_workspace(
            args.name,
            workspace_dir=ws_dir,
            virtual=bool(args.virtual),
            repos=parsed_repos,
            docs_dir=docs_dir_arg,
        )
    except ws_core.WorkspaceError as exc:
        print(f"workspace create error: {exc}", file=sys.stderr)
        return _workspace_error_exit_code(exc)

    payload = {"created": True, **ws.to_dict()}
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"Created {ws.mode} workspace '{ws.name}' (zero extra Git repo):")
        print(f"  Config: {ws.config_path}")
        print(f"  Docs:   {ws.docs_dir}")
        print(f"  Repos:  {len(ws.repos)}")
        for alias, repo in ws.repos.items():
            print(f"    - {alias}: {repo.path} (branch={repo.default_branch}, profile={repo.storage_profile})")
    return 0


def cmd_workspace_attach(args: argparse.Namespace) -> int:
    cwd = pathlib.Path.cwd().resolve()
    try:
        ws = _resolve_workspace_for_cli(args)
        candidate = pathlib.Path(args.path).expanduser()
        if candidate.is_absolute():
            repo_target: pathlib.Path | str = candidate.resolve()
        elif (cwd / candidate).exists():
            repo_target = (cwd / candidate).resolve()
        else:
            repo_target = args.path
        updated = ws_core.attach_repo(
            ws,
            args.alias,
            repo_target,
            default_branch=args.branch,
            storage_profile=args.profile,
        )
    except ws_core.WorkspaceError as exc:
        print(f"workspace attach error: {exc}", file=sys.stderr)
        return _workspace_error_exit_code(exc)

    repo_entry = updated.get_repo(args.alias)
    payload = {
        "attached": True,
        "repo": repo_entry.to_dict(),
        "workspace": updated.to_dict(),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"Attached repository '{repo_entry.alias}' ({repo_entry.path}) to workspace '{updated.name}' "
            f"[branch={repo_entry.default_branch}, profile={repo_entry.storage_profile}]."
        )
    return 0


def cmd_workspace_status(args: argparse.Namespace) -> int:
    try:
        ws = _resolve_workspace_for_cli(args)
        report = ws_core.workspace_status(ws)
    except ws_core.WorkspaceError as exc:
        print(f"workspace status error: {exc}", file=sys.stderr)
        return _workspace_error_exit_code(exc)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"Workspace '{report['name']}' ({report['mode']}) — {report['workspace_root']}")
        print(
            f"  Repos: {report['repo_count']} total | "
            f"{report['clean_repos']} clean | {report['dirty_repos']} dirty | {report['missing_repos']} missing"
        )
        for alias, info in report["repos"].items():
            if not info["exists"] or not info["is_git_repo"]:
                state_lbl = "MISSING" if not info["exists"] else "NOT_GIT"
                print(f"  - {alias}: [{state_lbl}] {info['path']}")
                continue
            clean_lbl = "clean" if info["clean"] else f"dirty ({len(info['dirty_files'])})"
            sha_short = info["head_sha"][:10] if info["head_sha"] else "unborn"
            lag_lbl = f" behind_origin={info['behind_count']}" if info["behind_origin"] else ""
            print(
                f"  - {alias}: {info['branch']}@{sha_short} [{clean_lbl}] "
                f"profile={info['storage_profile']}{lag_lbl}"
            )
    return 0


def cmd_workspace_audit(args: argparse.Namespace) -> int:
    try:
        ws = _resolve_workspace_for_cli(args)
        report = ws_core.workspace_audit(ws)
    except ws_core.WorkspaceError as exc:
        print(f"workspace audit error: {exc}", file=sys.stderr)
        return _workspace_error_exit_code(exc)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        verdict = "PASS" if report["ok"] else "FAIL"
        print(
            f"Workspace audit [{verdict}]: '{report['workspace_name']}' ({report['mode']}) — "
            f"errors={report['errors_count']}, warnings={report['warnings_count']}, drift={report['drift_count']}"
        )
        for finding in report["findings"]:
            sev = str(finding.get("severity", "info")).upper()
            print(f"  [{sev}] {finding['code']}: {finding['message']}")
    return 0 if report["ok"] else 1


def cmd_workspace(args: argparse.Namespace) -> int:
    if args.workspace_command == "create":
        return cmd_workspace_create(args)
    if args.workspace_command == "attach":
        return cmd_workspace_attach(args)
    if args.workspace_command == "status":
        return cmd_workspace_status(args)
    if args.workspace_command == "audit":
        return cmd_workspace_audit(args)
    print(f"Unknown workspace subcommand: {args.workspace_command}", file=sys.stderr)
    return 1


def cmd_ref_resolve(args: argparse.Namespace) -> int:
    try:
        ref_obj = ws_core.parse_cross_repo_ref(args.ref)
        ws = _resolve_workspace_for_cli(args)
        explicit_state = getattr(args, "state_dir", None) or os.environ.get(STATE_DIR_ENV) or None
        resolved = ws_core.resolve_cross_repo_ref(
            ws,
            ref_obj,
            state_dir=explicit_state,
            materialize=bool(args.materialize),
        )
    except ws_core.WorkspaceError as exc:
        print(f"ref resolve error: {exc}", file=sys.stderr)
        return _workspace_error_exit_code(exc)

    if args.json:
        print(json.dumps(resolved.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(f"Ref: {resolved.ref.raw}")
        print(f"SHA: {resolved.resolved_sha} (from={resolved.resolved_from}, checked_out={resolved.checked_out_branch})")
        print(f"SHA256: {resolved.content_sha256}")
        if resolved.snapshot_path is not None:
            print(f"Snapshot: {resolved.snapshot_path}")
        for warning in resolved.warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        print("---")
        print(resolved.content, end="" if resolved.content.endswith("\n") else "\n")
    return 0


def cmd_ref(args: argparse.Namespace) -> int:
    if args.ref_command == "resolve":
        return cmd_ref_resolve(args)
    print(f"Unknown ref subcommand: {args.ref_command}", file=sys.stderr)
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


# ---------------------------------------------------------------------------
# Workflows, Level 1 Work Items, Dynamic Agent Guide & Two-Phase Setup (V2-07)
# ---------------------------------------------------------------------------

VALID_DELIVERY_STRATEGIES: tuple[str, ...] = ("local-merge", "pull-request", "branch-only")
VALID_VERIFICATION_MODES: tuple[str, ...] = ("local", "ci", "hybrid")


def _workflow_store(root: pathlib.Path, layout: layout_core.ProjectLayout | None = None) -> wf_core.WorkflowStore:
    lay = layout if layout is not None else resolve_layout(root)
    if lay is not None:
        return wf_core.WorkflowStore.from_layout(lay)
    return wf_core.WorkflowStore(_harness_home(root) / "workflows")


def _approval_mode_for_root(root: pathlib.Path, layout: layout_core.ProjectLayout | None = None) -> str:
    lay = layout if layout is not None else resolve_layout(root)
    cfg: dict[str, Any] = {}
    if lay is not None:
        cfg = dict(lay.config)
    else:
        cfg_path = _harness_home(root) / "config.json"
        if cfg_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw = load_json(cfg_path)
                if isinstance(raw, dict):
                    cfg = raw
    ha = cfg.get("human_approval")
    if isinstance(ha, dict):
        raw_mode = str(ha.get("mode", "chat_or_cli")).strip()
        if raw_mode in wf_core.VALID_APPROVAL_MODES:
            return raw_mode
    return "chat_or_cli"


def _default_workflow_id(root: pathlib.Path, layout: layout_core.ProjectLayout | None = None) -> str:
    lay = layout if layout is not None else resolve_layout(root)
    if lay is not None:
        raw = lay.config.get("default_workflow")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _work_item_store(
    root: pathlib.Path,
    *,
    layout: layout_core.ProjectLayout | None = None,
    wf_store: wf_core.WorkflowStore | None = None,
) -> wf_core.WorkItemStore:
    lay = layout if layout is not None else resolve_layout(root)
    store = wf_store if wf_store is not None else _workflow_store(root, lay)
    repo_root = main_checkout_root(root) if _git_repo(root) else root
    items_dir = state_dir(root) / "items"
    return wf_core.WorkItemStore(
        items_dir,
        store,
        repo_root=repo_root,
        layout=lay,
        approval_mode=_approval_mode_for_root(root, lay),
    )


def _parse_gate_spec(raw: str) -> wf_core.WorkflowGate:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Gate specification cannot be empty.")
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("JSON gate specification must be an object.")
        return wf_core.WorkflowGate.from_dict(parsed)
    if ":" in text:
        gtype, arg = text.split(":", 1)
        gtype = gtype.strip()
        arg = arg.strip()
        if gtype == "human_approval":
            return wf_core.WorkflowGate(type="human_approval", mode=arg)
        if gtype in ("artifact_exists", "artifact_modified", "artifact_attested", "plan_exists"):
            return wf_core.WorkflowGate(type=gtype, uri=arg)
        if gtype == "command":
            return wf_core.WorkflowGate(type="command", command=arg)
        raise ValueError(f"Unsupported gate specification '{text}'.")
    return wf_core.WorkflowGate(type=text)


def _parse_delivery_arg(
    raw: str,
    *,
    merge_owner: str | None = None,
    dependent_policy: str | None = None,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    text = str(raw or "").strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("--set-delivery JSON value must be an object.")
        result = dict(parsed)
    else:
        if text not in VALID_DELIVERY_STRATEGIES:
            raise ValueError(
                f"Unsupported delivery strategy '{text}' (expected one of {', '.join(VALID_DELIVERY_STRATEGIES)})."
            )
        result = dict(existing or {})
        result["strategy"] = text
        if merge_owner:
            result["merge_owner"] = merge_owner
        elif "merge_owner" not in result:
            result["merge_owner"] = "harness" if text == "local-merge" else "human"
        if dependent_policy:
            result["dependent_policy"] = dependent_policy
        elif "dependent_policy" not in result:
            result["dependent_policy"] = "wait_for_merge"
    if merge_owner:
        result["merge_owner"] = merge_owner
    if dependent_policy:
        result["dependent_policy"] = dependent_policy
    return result


def _parse_verification_arg(raw: str, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    text = str(raw or "").strip()
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("--set-verification JSON value must be an object.")
        return dict(parsed)
    if text not in VALID_VERIFICATION_MODES:
        raise ValueError(
            f"Unsupported verification mode '{text}' (expected one of {', '.join(VALID_VERIFICATION_MODES)})."
        )
    result = dict(existing or {})
    result["mode"] = text
    return result


def _parse_attestation_spec(raw: str) -> tuple[str, str]:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Attestation specification cannot be empty.")
    if "=" in text:
        uri, summary = text.split("=", 1)
        return uri.strip(), summary.strip()
    return text, ""


def _parse_stage_map(entries: list[str] | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw in entries or []:
        if "=" not in raw:
            raise ValueError(f"Invalid --map entry '{raw}': expected 'old_stage=new_stage'.")
        old_s, new_s = raw.split("=", 1)
        old_s, new_s = old_s.strip(), new_s.strip()
        if not old_s or not new_s:
            raise ValueError(f"Invalid --map entry '{raw}': both old and new stage IDs are required.")
        mapping[old_s] = new_s
    return mapping


def _extract_workflow_delivery_verification(
    wf: wf_core.WorkflowDefinition,
) -> tuple[str | None, str | None]:
    delivery_strategy: str | None = None
    verification_mode: str | None = None
    for st in wf.stages:
        if st.delivery and st.delivery.get("strategy"):
            delivery_strategy = str(st.delivery["strategy"])
        if st.verification and st.verification.get("mode"):
            verification_mode = str(st.verification["mode"])
    return delivery_strategy, verification_mode


def _apply_delivery_verification_to_workflow(
    wf: wf_core.WorkflowDefinition,
    *,
    delivery_strategy: str | None = None,
    verification_mode: str | None = None,
) -> wf_core.WorkflowDefinition:
    stages = list(wf.stages)
    if delivery_strategy and stages:
        d_idx = next(
            (i for i in range(len(stages) - 1, -1, -1) if stages[i].delivery),
            len(stages) - 1,
        )
        new_delivery = _parse_delivery_arg(delivery_strategy, existing=dict(stages[d_idx].delivery))
        stages[d_idx] = dataclasses.replace(stages[d_idx], delivery=new_delivery)
    if verification_mode and stages:
        v_idx = next(
            (i for i in range(len(stages) - 1, -1, -1) if stages[i].verification),
            max(0, len(stages) - 2),
        )
        new_verify = _parse_verification_arg(verification_mode, existing=dict(stages[v_idx].verification))
        stages[v_idx] = dataclasses.replace(stages[v_idx], verification=new_verify)
    return dataclasses.replace(wf, stages=tuple(stages))


def cmd_workflow_list(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    store = _workflow_store(root)
    try:
        workflows = store.list_workflows()
    except wf_core.WorkflowError as exc:
        print(f"workflow list error: {exc}", file=sys.stderr)
        return 1
    presets = wf_diagram_core.list_workflow_presets()
    payload = {
        "workflows_dir": str(store.workflows_dir),
        "workflows": [
            {
                "workflow_id": wf.workflow_id,
                "version": wf.version,
                "stages_count": len(wf.stages),
                "stages": list(wf.stage_ids()),
                "applies_to": list(wf.applies_to),
                "description": wf.description,
                "versions": store.list_versions(wf.workflow_id),
            }
            for wf in workflows
        ],
        "presets": presets,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        if not workflows:
            print(f"No workflows registered in {store.workflows_dir}.")
            if presets:
                print(f"Available bundled presets: {', '.join(presets)}")
                print(f"Add one with: {CLI_CMD} workflow add <id> --preset <preset>")
        else:
            print(f"Registered workflows ({len(workflows)}):")
            for wf in workflows:
                tags = ", ".join(wf.applies_to) if wf.applies_to else "—"
                print(f"  - {wf.workflow_id} (v{wf.version}, {len(wf.stages)} stages) [{tags}] — {wf.description}")
            if presets:
                print(f"\nBundled presets: {', '.join(presets)}")
    return 0


def cmd_workflow_show(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    store = _workflow_store(root)
    try:
        wf = store.require_workflow(args.workflow_id, version=args.version)
    except wf_core.WorkflowError as exc:
        print(f"workflow show error: {exc}", file=sys.stderr)
        return 1
    versions = store.list_versions(wf.workflow_id)
    if args.json:
        payload = wf.to_dict()
        payload["available_versions"] = versions
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        lines = [
            f"Workflow: {wf.workflow_id} (v{wf.version})",
            f"  Versions:    {', '.join(f'v{v}' for v in versions) if versions else f'v{wf.version}'}",
            f"  Applies to:  {', '.join(wf.applies_to) if wf.applies_to else '—'}",
        ]
        if wf.description:
            lines.append(f"  Description: {wf.description}")
        if wf.scope_guard is not None:
            sg = wf.scope_guard
            lines.append(
                f"  Scope guard: policy={sg.policy}"
                + (f", promote_to={sg.promote_to}" if sg.promote_to else "")
                + (f", forbid={list(sg.forbid_categories)}" if sg.forbid_categories else "")
                + (f", watched={list(sg.watched_paths)}" if sg.watched_paths else "")
            )
        lines.append("  Stages:")
        for idx, st in enumerate(wf.stages, start=1):
            opt = " [optional]" if st.is_skippable else ""
            cap_str = f"/{st.capability}" if st.capability else ""
            trans = f"-> {st.next or 'done'}" + (f" (reject -> {st.on_reject})" if st.on_reject else "")
            lines.append(f"    {idx}. {st.id} ({st.name}) [{st.actor}{cap_str}]{opt} {trans}")
        print("\n".join(lines))
    return 0


def cmd_workflow_add(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    if args.preset and args.from_file:
        print("workflow add error: specify only one of --preset or --from-file.", file=sys.stderr)
        return 2
    store = _workflow_store(root)
    try:
        if args.from_file:
            src_path = pathlib.Path(args.from_file).expanduser().resolve()
            raw_data = load_json(src_path)
            if not isinstance(raw_data, dict):
                raise wf_core.WorkflowValidationError(f"{src_path} must contain a JSON object.")
            raw_data = dict(raw_data)
            raw_data["workflow_id"] = args.workflow_id
            raw_data.setdefault("version", 1)
            wf = wf_core.WorkflowDefinition.from_dict(raw_data)
            source_desc = f"file:{src_path}"
        elif args.preset:
            preset_wf = wf_diagram_core.load_workflow_preset(args.preset)
            wf = dataclasses.replace(preset_wf, workflow_id=args.workflow_id, version=1)
            source_desc = f"preset:{args.preset}"
        else:
            available = wf_diagram_core.list_workflow_presets()
            preset_name = args.workflow_id if args.workflow_id in available else "minimal"
            preset_wf = wf_diagram_core.load_workflow_preset(preset_name)
            wf = dataclasses.replace(preset_wf, workflow_id=args.workflow_id, version=1)
            source_desc = f"preset:{preset_name}"
        saved = store.add_workflow(wf, overwrite=bool(args.overwrite))
    except (OSError, ValueError, wf_core.WorkflowError) as exc:
        print(f"workflow add error: {exc}", file=sys.stderr)
        return 1

    with contextlib.suppress(OSError):
        append_event(
            root,
            "WORKFLOW_ADDED",
            {"workflow_id": saved.workflow_id, "version": saved.version, "source": source_desc},
            now=now,
        )

    payload = {
        "added": True,
        "workflow_id": saved.workflow_id,
        "version": saved.version,
        "source": source_desc,
        "path": str(store.workflow_path(saved.workflow_id)),
        "workflow": saved.to_dict(),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"Added workflow '{saved.workflow_id}' v{saved.version} ({len(saved.stages)} stages, source={source_desc}) "
            f"at {store.workflow_path(saved.workflow_id)}"
        )
    return 0


def cmd_workflow_edit(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    has_mutation = any(
        [
            args.add_stage,
            args.remove_stage,
            args.set_delivery,
            args.set_verification,
            args.from_file,
            args.description is not None,
        ]
    )
    if not has_mutation:
        print(
            "workflow edit error: specify at least one edit option "
            "(--add-stage, --remove-stage, --set-delivery, --set-verification, --description, or --from-file).",
            file=sys.stderr,
        )
        return 2

    store = _workflow_store(root)
    try:
        current = store.require_workflow(args.workflow_id)
        new_def: wf_core.WorkflowDefinition | None = None
        if args.from_file:
            src_path = pathlib.Path(args.from_file).expanduser().resolve()
            raw_data = load_json(src_path)
            if not isinstance(raw_data, dict):
                raise wf_core.WorkflowValidationError(f"{src_path} must contain a JSON object.")
            raw_data = dict(raw_data)
            raw_data["workflow_id"] = args.workflow_id
            new_def = wf_core.WorkflowDefinition.from_dict(raw_data)

        add_stage_obj: wf_core.WorkflowStage | None = None
        if args.add_stage:
            parsed_gates = tuple(_parse_gate_spec(g) for g in (args.gate or []))
            add_stage_obj = wf_core.WorkflowStage(
                id=args.add_stage,
                name=args.name or args.add_stage,
                actor=args.actor or "orchestrator",
                mode=args.mode or "interactive",
                capability=args.capability or "",
                required_artifacts=tuple(args.artifact or ()),
                gates=parsed_gates,
                on_reject=args.on_reject or "",
                optional=bool(args.optional),
                skippable=bool(args.optional),
            )

        delivery_arg: tuple[str, dict[str, Any]] | dict[str, Any] | None = None
        if args.set_delivery:
            base_wf = new_def or current
            target_st = base_wf.get_stage(args.stage) if args.stage else None
            if args.stage and target_st is None and (not add_stage_obj or add_stage_obj.id != args.stage):
                raise wf_core.WorkflowValidationError(f"Unknown stage '{args.stage}' for --set-delivery.")
            existing_del = dict(target_st.delivery) if target_st is not None else None
            if existing_del is None and not args.stage:
                last_del = next((s for s in reversed(base_wf.stages) if s.delivery), None)
                existing_del = dict(last_del.delivery) if last_del is not None else None
            d_cfg = _parse_delivery_arg(
                args.set_delivery,
                merge_owner=args.merge_owner,
                dependent_policy=args.dependent_policy,
                existing=existing_del,
            )
            delivery_arg = (args.stage, d_cfg) if args.stage else d_cfg

        verify_arg: tuple[str, dict[str, Any]] | dict[str, Any] | None = None
        if args.set_verification:
            base_wf = new_def or current
            target_st = base_wf.get_stage(args.stage) if args.stage else None
            if args.stage and target_st is None and (not add_stage_obj or add_stage_obj.id != args.stage):
                raise wf_core.WorkflowValidationError(f"Unknown stage '{args.stage}' for --set-verification.")
            existing_ver = dict(target_st.verification) if target_st is not None else None
            if existing_ver is None and not args.stage:
                last_ver = next((s for s in reversed(base_wf.stages) if s.verification), None)
                existing_ver = dict(last_ver.verification) if last_ver is not None else None
            v_cfg = _parse_verification_arg(args.set_verification, existing=existing_ver)
            verify_arg = (args.stage, v_cfg) if args.stage else v_cfg

        updated = store.edit_workflow(
            args.workflow_id,
            new_definition=new_def,
            description=args.description,
            add_stage=add_stage_obj,
            after_stage=args.after,
            before_stage=args.before,
            remove_stage=args.remove_stage,
            set_delivery=delivery_arg,
            set_verification=verify_arg,
        )
    except (OSError, ValueError, wf_core.WorkflowError) as exc:
        print(f"workflow edit error: {exc}", file=sys.stderr)
        return 1

    item_store = _work_item_store(root, wf_store=store)
    active_prev_items = [
        it.item_id
        for it in item_store.list_items()
        if it.workflow_id == updated.workflow_id
        and it.status not in ("completed", "cancelled")
        and it.workflow_version != updated.version
    ]
    with contextlib.suppress(OSError):
        append_event(
            root,
            "WORKFLOW_EDITED",
            {
                "workflow_id": updated.workflow_id,
                "previous_version": current.version,
                "version": updated.version,
                "active_items_on_previous_versions": active_prev_items,
            },
            now=now,
        )

    payload = {
        "edited": True,
        "workflow_id": updated.workflow_id,
        "previous_version": current.version,
        "version": updated.version,
        "active_items_on_previous_versions": active_prev_items,
        "workflow": updated.to_dict(),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"Updated workflow '{updated.workflow_id}': v{current.version} -> v{updated.version} "
            f"({len(updated.stages)} stages)."
        )
        if active_prev_items:
            print(
                f"Active item(s) still on prior versions: {', '.join(active_prev_items)}. "
                f"Run `{CLI_CMD} workflow migrate {updated.workflow_id} --to-version {updated.version} "
                f"--policy grandfather|migrate` to apply a migration policy."
            )
    return 0


def cmd_workflow_migrate(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    try:
        stage_map = _parse_stage_map(args.map)
    except ValueError as exc:
        print(f"workflow migrate error: {exc}", file=sys.stderr)
        return 2

    item_store = _work_item_store(root)
    try:
        result = item_store.migrate_items_to_version(
            args.workflow_id,
            args.to_version,
            policy=args.policy,
            stage_map=stage_map or None,
            include_earlier=args.include_earlier,
        )
    except wf_core.WorkflowError as exc:
        print(f"workflow migrate error: {exc}", file=sys.stderr)
        return 1

    with contextlib.suppress(OSError):
        append_event(
            root,
            "WORKFLOW_MIGRATED",
            {
                "workflow_id": args.workflow_id,
                "target_version": args.to_version,
                "policy": args.policy,
                "migrated": result.get("migrated", []),
                "grandfathered": result.get("grandfathered", []),
            },
            now=now,
        )

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(
            f"Workflow '{args.workflow_id}' migration to v{args.to_version} (policy={args.policy}): "
            f"migrated={len(result.get('migrated', []))}, grandfathered={len(result.get('grandfathered', []))}"
        )
        for item_id in result.get("migrated", []):
            print(f"  - migrated: {item_id}")
        for item_id in result.get("grandfathered", []):
            print(f"  - grandfathered: {item_id}")
    return 0


def cmd_workflow_diagram(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    store = _workflow_store(root)
    item_store = _work_item_store(root, wf_store=store)

    item: wf_core.WorkItem | None = None
    wf: wf_core.WorkflowDefinition | None = None
    try:
        if args.item:
            item = item_store.require_item(args.item)
            wf_id = args.workflow_id or item.workflow_id
            version = args.version if args.version is not None else item.workflow_version
            wf = store.require_workflow(wf_id, version=version)
        elif args.workflow_id:
            wf = store.get_workflow(args.workflow_id, version=args.version)
            if wf is None and args.version is None:
                if args.workflow_id in wf_diagram_core.list_workflow_presets():
                    wf = wf_diagram_core.load_workflow_preset(args.workflow_id)
            if wf is None:
                raise wf_core.WorkflowNotFoundError(f"Workflow {args.workflow_id!r} not found.")
        else:
            default_id = _default_workflow_id(root)
            if default_id:
                wf = store.get_workflow(default_id, version=args.version)
            if wf is None:
                existing = store.list_workflows()
                if existing:
                    wf = existing[0]
            if wf is None:
                raise wf_core.WorkflowNotFoundError(
                    "No workflow specified and no workflows registered. "
                    f"Pass <workflow_id> or run `{CLI_CMD} workflow add <id> --preset dev-standard`."
                )

        if args.live and item is None:
            active_for_wf = [
                it
                for it in item_store.list_items()
                if it.workflow_id == wf.workflow_id and it.status not in ("completed", "cancelled")
            ]
            if len(active_for_wf) == 1:
                item = active_for_wf[0]
            else:
                print(
                    "workflow diagram error: --live requires --item <ITEM_ID> "
                    f"(found {len(active_for_wf)} active item(s) for '{wf.workflow_id}').",
                    file=sys.stderr,
                )
                return 2
    except wf_core.WorkflowError as exc:
        print(f"workflow diagram error: {exc}", file=sys.stderr)
        return 1

    use_markdown = bool(args.markdown or (args.out and str(args.out).lower().endswith(".md")))
    if use_markdown:
        rendered = wf_diagram_core.render_workflow_markdown(wf, item=item, live=bool(args.live))
    else:
        rendered = wf_diagram_core.compile_mermaid(wf, item=item, live=bool(args.live))

    if args.out:
        out_path = pathlib.Path(args.out).expanduser()
        if not out_path.is_absolute():
            out_path = (root / out_path).resolve()
        atomic_write_text(out_path, rendered)
        print(f"Wrote workflow diagram for '{wf.workflow_id}' v{wf.version} to {out_path}")
    else:
        print(rendered, end="")
    return 0


def cmd_workflow_insights(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    store = _workflow_store(root)
    item_store = _work_item_store(root, wf_store=store)
    try:
        report = wf_insights_core.analyze_workflow_insights(
            state_file(root, EVENTS_FILE_NAME),
            items=item_store.list_items(),
            workflows=store.list_workflows(),
            min_occurrences=args.min_occurrences,
        )
    except (ValueError, wf_core.WorkflowError) as exc:
        print(f"workflow insights error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(wf_insights_core.render_insights_text(report))
    return 0


def cmd_workflow(args: argparse.Namespace) -> int:
    handlers = {
        "list": cmd_workflow_list,
        "show": cmd_workflow_show,
        "add": cmd_workflow_add,
        "edit": cmd_workflow_edit,
        "migrate": cmd_workflow_migrate,
        "diagram": cmd_workflow_diagram,
        "insights": cmd_workflow_insights,
    }
    fn = handlers.get(args.workflow_command)
    if fn is None:
        print(f"Unknown workflow subcommand: {args.workflow_command}", file=sys.stderr)
        return 1
    return fn(args)


def _board_tasks_validator(root: pathlib.Path):
    def _validate(item: wf_core.WorkItem) -> tuple[bool, str]:
        if _board_active(root) or (root / HARNESS_DIR_NAME / TASKS_FILE_NAME).is_file():
            try:
                tasks_doc, routing_doc = load_tasks_and_routing(root)
                errors = validate_plan_docs(tasks_doc, routing_doc)
                if errors:
                    return False, "; ".join(errors)
                if item.task_ids:
                    known = {t["id"] for t in tasks_doc.get("tasks", [])}
                    missing = [tid for tid in item.task_ids if tid not in known]
                    if missing:
                        return False, f"Linked task(s) missing from board: {', '.join(missing)}."
                if tasks_doc.get("tasks"):
                    return True, f"{len(tasks_doc['tasks'])} task(s) registered and valid."
            except Exception as exc:
                return False, f"Task plan validation failed: {exc}"
        if item.metadata.get("tasks_valid"):
            return True, "Tasks registered and valid."
        return False, "No valid tasks registered for this work item yet."

    return _validate


def _board_tasks_delivered_checker(root: pathlib.Path):
    def _check(item: wf_core.WorkItem) -> tuple[bool, str]:
        if item.task_ids and (_board_active(root) or (root / HARNESS_DIR_NAME / TASKS_FILE_NAME).is_file()):
            try:
                state, tasks_doc, _ = load_or_init_state(root)
                pending: list[str] = []
                for tid in item.task_ids:
                    ts = state["tasks"].get(tid)
                    if not ts or not _is_dep_satisfied(ts, state, tasks_doc):
                        pending.append(tid)
                if not pending:
                    return True, f"All {len(item.task_ids)} linked task(s) delivered."
                return False, f"Linked task(s) not yet delivered: {', '.join(pending)}."
            except Exception as exc:
                return False, f"Could not verify linked task delivery: {exc}"
        if item.metadata.get("all_tasks_delivered"):
            return True, "All linked tasks delivered."
        return False, "Linked tasks are not yet all delivered."

    return _check


def cmd_item_start(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    if args.workflow and args.auto:
        print("item start error: specify only one of --workflow or --auto.", file=sys.stderr)
        return 2

    lay = resolve_layout(root)
    store = _workflow_store(root, lay)
    item_store = _work_item_store(root, layout=lay, wf_store=store)

    classification: dict[str, Any] | None = None
    try:
        if args.workflow:
            workflow_id = args.workflow
        else:
            workflows = store.list_workflows()
            if not workflows:
                print(
                    f"item start error: no workflows registered. Run `{CLI_CMD} setup` or "
                    f"`{CLI_CMD} workflow add <id> --preset dev-standard` first.",
                    file=sys.stderr,
                )
                return 1
            query_text = " ".join(part for part in (args.title, args.request or "") if part).strip()
            classification = wf_core.classify_request(
                query_text,
                workflows,
                default_workflow_id=_default_workflow_id(root, lay),
            )
            workflow_id = str(classification["workflow_id"])

        meta: dict[str, Any] = {}
        if classification is not None:
            meta["classification"] = {
                "workflow_id": classification["workflow_id"],
                "confidence": classification["confidence"],
                "score": classification["score"],
                "matched_signals": classification["matched_signals"],
            }
        item = item_store.start_item(
            workflow_id,
            args.title,
            item_id=args.id,
            request=args.request or "",
            metadata=meta or None,
            actor=args.actor,
        )
        wf = store.require_workflow(item.workflow_id, version=item.workflow_version)
        guide = _build_effective_item_guide(root, item, wf, layout=lay)
    except wf_core.WorkflowError as exc:
        print(f"item start error: {exc}", file=sys.stderr)
        return 1

    with contextlib.suppress(OSError):
        append_event(
            root,
            "WORK_ITEM_STARTED",
            {
                "item_id": item.item_id,
                "workflow_id": item.workflow_id,
                "workflow_version": item.workflow_version,
                "current_stage": item.current_stage,
                "auto_classified": bool(classification is not None),
            },
            now=now,
        )

    payload: dict[str, Any] = {
        "started": True,
        "item": item.to_dict(),
        "guide": guide,
    }
    if classification is not None:
        payload["classification"] = classification

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        auto_note = (
            f" (auto-classified: confidence={classification['confidence']}, score={classification['score']})"
            if classification is not None
            else ""
        )
        print(
            f"Started work item {item.item_id}: '{item.title}' on workflow "
            f"'{item.workflow_id}' v{item.workflow_version}{auto_note}"
        )
        print(f"  Current stage: {item.current_stage}")
        if guide.get("next_command"):
            print(f"  Next command:  {guide['next_command']}")
    return 0


def cmd_item_show(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    lay = resolve_layout(root)
    store = _workflow_store(root, lay)
    item_store = _work_item_store(root, layout=lay, wf_store=store)
    try:
        item = item_store.require_item(args.item_id)
    except wf_core.WorkflowError as exc:
        print(f"item show error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(item.to_dict(), indent=2, ensure_ascii=False))
    else:
        lines = [
            f"Work Item: {item.item_id} — {item.title}",
            f"  Workflow:  {item.workflow_id} (v{item.workflow_version})",
            f"  Status:    {item.status}",
            f"  Stage:     {item.current_stage}",
            f"  Completed: {', '.join(item.completed_stages) if item.completed_stages else 'none'}",
        ]
        if item.skipped_stages:
            skipped = ", ".join(f"{k} ({v})" for k, v in item.skipped_stages.items())
            lines.append(f"  Skipped:   {skipped}")
        if item.approvals:
            appr = ", ".join(
                f"{st} by {info.get('actor')} via {info.get('via')}"
                for st, info in item.approvals.items()
            )
            lines.append(f"  Approvals: {appr}")
        if item.attestations:
            lines.append(f"  Attested:  {len(item.attestations)} artifact(s)")
        if item.task_ids:
            lines.append(f"  Tasks:     {', '.join(item.task_ids)}")
        wf = store.get_workflow(item.workflow_id, version=item.workflow_version)
        if wf is not None:
            guide = _build_effective_item_guide(root, item, wf, layout=lay)
            if guide.get("next_command"):
                lines.append(f"  Next:      {guide['next_command']}")
        print("\n".join(lines))
    return 0


def cmd_item_list(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    item_store = _work_item_store(root)
    try:
        items = item_store.list_items()
    except wf_core.WorkflowError as exc:
        print(f"item list error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"items": [it.to_dict() for it in items]}, indent=2, ensure_ascii=False))
    else:
        if not items:
            print("No work items found.")
        else:
            print(f"Work items ({len(items)}):")
            for it in items:
                print(
                    f"  - {it.item_id} [{it.status}] {it.workflow_id}@v{it.workflow_version} "
                    f"(stage: {it.current_stage}) — {it.title}"
                )
    return 0


def cmd_item_advance(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    lay = resolve_layout(root)
    store = _workflow_store(root, lay)
    item_store = _work_item_store(root, layout=lay, wf_store=store)

    attestations: list[Any] = []
    if args.attest:
        try:
            variables = item_store._template_vars(args.item_id)
            for raw_att in args.attest:
                uri, summary = _parse_attestation_spec(raw_att)
                attestations.append(
                    artifacts_core.record_attestation(
                        uri,
                        actor=args.actor,
                        summary=summary,
                        variables=variables,
                    )
                )
        except (ValueError, artifacts_core.ArtifactError) as exc:
            print(f"item advance error: {exc}", file=sys.stderr)
            return 2

    try:
        res = item_store.advance_item(
            args.item_id,
            actor=args.actor,
            attestations=attestations or None,
            skip_optional=bool(args.skip),
            skip_reason=args.skip_reason or "",
            tasks_validator=_board_tasks_validator(root),
            tasks_delivered_checker=_board_tasks_delivered_checker(root),
        )
    except wf_core.WorkflowError as exc:
        print(f"item advance error: {exc}", file=sys.stderr)
        return 1

    with contextlib.suppress(OSError):
        if res.skipped:
            append_event(
                root,
                "stage_skipped",
                {
                    "item_id": args.item_id,
                    "workflow_id": res.item.workflow_id,
                    "workflow_version": res.item.workflow_version,
                    "stage_id": res.from_stage,
                    "to_stage": res.to_stage,
                    "reason": args.skip_reason or "Skipped optional stage",
                    "actor": args.actor,
                },
                now=now,
            )
        elif res.advanced:
            append_event(
                root,
                "item_stage_advanced",
                {
                    "item_id": args.item_id,
                    "workflow_id": res.item.workflow_id,
                    "workflow_version": res.item.workflow_version,
                    "from_stage": res.from_stage,
                    "to_stage": res.to_stage,
                    "actor": args.actor,
                },
                now=now,
            )

    if args.json:
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(res.message)
        for g in res.gate_results:
            mark = "PASS" if g.get("passed") else "FAIL"
            print(f"  [{mark}] {g.get('type')}: {g.get('reason', '')}")
    return 0 if res.advanced else 1


def cmd_item_approve(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    lay = resolve_layout(root)
    config_mode = _approval_mode_for_root(root, lay)
    # Strict project-level cli_only always dominates stage-level chat_or_cli;
    # otherwise defer to WorkItemStore so stage-level cli_only gates still enforce cli_only.
    explicit_mode = "cli_only" if config_mode == "cli_only" else None

    item_store = _work_item_store(root, layout=lay)
    try:
        updated = item_store.approve_item(
            args.item_id,
            actor=args.actor,
            mode=explicit_mode,
            via=args.via,
            note=args.note or "",
        )
    except wf_core.ApprovalModeError as exc:
        print(f"APPROVAL REJECTED: {exc}", file=sys.stderr)
        return 2
    except wf_core.WorkflowError as exc:
        print(f"item approve error: {exc}", file=sys.stderr)
        return 1

    stage_id = updated.current_stage
    approval_record = dict(updated.approvals.get(stage_id, {}))
    with contextlib.suppress(OSError):
        append_event(
            root,
            "item_approved",
            {
                "item_id": updated.item_id,
                "workflow_id": updated.workflow_id,
                "stage_id": stage_id,
                "actor": args.actor,
                "via": args.via,
                "mode": approval_record.get("mode", config_mode),
                "note": args.note or "",
            },
            now=now,
        )

    payload = {
        "approved": True,
        "item_id": updated.item_id,
        "stage": stage_id,
        "approval": approval_record,
        "item": updated.to_dict(),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"Approved item {updated.item_id} stage '{stage_id}' "
            f"(actor={args.actor}, via={args.via}, mode={approval_record.get('mode', config_mode)})."
        )
        print(f"Next: {CLI_CMD} item advance {updated.item_id}")
    return 0


def cmd_item_reject(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    item_store = _work_item_store(root)
    try:
        res = item_store.reject_item(args.item_id, reason=args.reason, actor=args.actor)
    except wf_core.WorkflowError as exc:
        print(f"item reject error: {exc}", file=sys.stderr)
        return 1

    with contextlib.suppress(OSError):
        append_event(
            root,
            "item_rejected",
            {
                "item_id": args.item_id,
                "workflow_id": res.item.workflow_id,
                "from_stage": res.from_stage,
                "to_stage": res.to_stage,
                "reason": args.reason,
                "actor": args.actor,
            },
            now=now,
        )

    if args.json:
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(res.message)
    return 0


def cmd_item_reclassify(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)
    item_store = _work_item_store(root)
    try:
        before = item_store.require_item(args.item_id)
        res = item_store.reclassify_item(
            args.item_id,
            args.to,
            reason=args.reason,
            actor=args.actor,
        )
    except wf_core.WorkflowError as exc:
        print(f"item reclassify error: {exc}", file=sys.stderr)
        return 1

    with contextlib.suppress(OSError):
        append_event(
            root,
            "item_reclassified",
            {
                "item_id": args.item_id,
                "from_workflow": before.workflow_id,
                "to_workflow": res.item.workflow_id,
                "from_stage": res.from_stage,
                "to_stage": res.to_stage,
                "reason": args.reason,
                "actor": args.actor,
            },
            now=now,
        )

    if args.json:
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(res.message)
    return 0


def cmd_item(args: argparse.Namespace) -> int:
    handlers = {
        "start": cmd_item_start,
        "show": cmd_item_show,
        "list": cmd_item_list,
        "advance": cmd_item_advance,
        "approve": cmd_item_approve,
        "reject": cmd_item_reject,
        "reclassify": cmd_item_reclassify,
    }
    fn = handlers.get(args.item_command)
    if fn is None:
        print(f"Unknown item subcommand: {args.item_command}", file=sys.stderr)
        return 1
    return fn(args)


def _build_effective_item_guide(
    root: pathlib.Path,
    item: wf_core.WorkItem,
    wf: wf_core.WorkflowDefinition,
    *,
    layout: layout_core.ProjectLayout | None = None,
) -> dict[str, Any]:
    lay = layout if layout is not None else resolve_layout(root)
    config_mode = _approval_mode_for_root(root, lay)
    repo_root = main_checkout_root(root) if _git_repo(root) else root
    layout_vars = artifacts_core.build_template_vars(layout=lay, repo_root=repo_root, item_id=item.item_id, id=item.item_id)
    guide = wf_core.build_stage_guide(item, wf, layout_vars=layout_vars, approval_mode=config_mode)
    # Enforce project-level cli_only dominance even if a stage gate specifies chat_or_cli
    if config_mode == "cli_only" and guide.get("approval_mode") != "cli_only":
        guide["approval_mode"] = "cli_only"
        for g in guide.get("gates") or []:
            if g.get("type") == "human_approval":
                g["effective_mode"] = "cli_only"
        nxt = str(guide.get("next_command") or "")
        if "item approve " in nxt and "--via cli" not in nxt:
            guide["next_command"] = f"{nxt} --via cli"
    guide["kind"] = "work_item"
    return guide


def _render_item_guide_text(guide: dict[str, Any]) -> str:
    lines = [
        f"# Guide — Work Item {guide['item_id']}: {guide['title']}",
        f"- **Workflow:** `{guide['workflow_id']}` (v{guide['workflow_version']}) | **Status:** `{guide['status']}`",
    ]
    stage = guide.get("stage")
    if stage is None:
        lines.append("- **Stage:** completed (`done`)")
        return "\n".join(lines)

    cap_note = f" | **Capability:** `{stage['capability']}`" if stage.get("capability") else ""
    opt_note = " (optional)" if stage.get("optional") else ""
    lines.append(
        f"- **Current Stage:** `{stage['id']}` — {stage['name']}{opt_note} | **Actor:** `{stage['actor']}`{cap_note}"
    )
    if stage.get("description"):
        lines.append(f"- **Objective:** {stage['description']}")

    artifacts = guide.get("required_artifacts") or []
    if artifacts:
        lines.append("\n## Required Artifacts")
        for art in artifacts:
            lines.append(f"- `{art['uri']}`")

    gates = guide.get("gates") or []
    if gates:
        lines.append("\n## Stage Gates")
        for g in gates:
            extra = ""
            if g.get("type") == "human_approval":
                extra = f" (mode={g.get('effective_mode') or guide.get('approval_mode')}, approved={g.get('approved', False)})"
            elif g.get("resolved_artifact"):
                extra = f" -> `{g['resolved_artifact']['uri']}`"
            elif g.get("resolved_command"):
                extra = f" -> `{g['resolved_command']}`"
            lines.append(f"- `{g['type']}`{extra}")

    sg = guide.get("scope_guard")
    if sg and sg.get("checklist"):
        lines.append("\n## Scope Guard Checklist")
        for check in sg["checklist"]:
            lines.append(f"- {check}")

    if guide.get("next_command"):
        lines.append(f"\n## Next Command\n`{guide['next_command']}`")
    return "\n".join(lines)


def _render_task_guide_text(guide: dict[str, Any]) -> str:
    lines = [
        f"# Guide — Task {guide['task_id']}: {guide['title']}",
        f"- **Phase:** `{guide['phase']}` | **Kind:** `{guide['task_kind']}` | **Status:** `{guide['status']}`",
        f"- **Capability:** `{guide['capability']}` (effort: `{guide['effort']}`) | **Attempt:** `{guide['attempt']}/{guide['max_attempts']}`",
    ]
    if guide.get("plan_doc"):
        lines.append(f"- **Plan Doc:** `{guide['plan_doc']}`")
    if guide.get("unmet_dependencies"):
        lines.append(f"- **Unmet Dependencies:** {', '.join(guide['unmet_dependencies'])}")
    if guide.get("lease"):
        lease = guide["lease"]
        lines.append(
            f"- **Active Lease:** agent=`{lease.get('agent_id')}`, "
            f"worktree=`{lease.get('worktree_path') or 'ownership_lock'}`"
        )

    lines.append("\n## Required Artifacts & Owned Paths")
    for p in guide.get("owned_paths") or []:
        lines.append(f"- owned: `{p}`")
    for p in guide.get("readonly_paths") or []:
        lines.append(f"- readonly: `{p}`")

    lines.append("\n## Verification Gates & DoD")
    for c in guide.get("verify_commands") or []:
        lines.append(f"- verify: `{c}`")
    for d in guide.get("dod") or []:
        lines.append(f"- [ ] {d}")

    sg = guide.get("scope_guard")
    if sg and sg.get("checklist"):
        lines.append("\n## Scope Guard Checklist")
        for check in sg["checklist"]:
            lines.append(f"- {check}")

    if guide.get("next_command"):
        lines.append(f"\n## Next Command\n`{guide['next_command']}`")
    return "\n".join(lines)


def cmd_guide(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    target_id = args.id
    lay = resolve_layout(root)
    wf_store = _workflow_store(root, lay)
    item_store = _work_item_store(root, layout=lay, wf_store=wf_store)

    # 1. Level 1 WorkItem lookup
    item = item_store.get_item(target_id)
    if item is not None:
        try:
            wf = wf_store.require_workflow(item.workflow_id, version=item.workflow_version)
            guide = _build_effective_item_guide(root, item, wf, layout=lay)
        except wf_core.WorkflowError as exc:
            print(f"guide error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(guide, indent=2, ensure_ascii=False))
        else:
            print(_render_item_guide_text(guide))
        return 0

    # 2. Level 2 Task lookup
    try:
        with harness_lock(root):
            state, tasks_doc, _ = load_or_init_state(root)
    except FileNotFoundError:
        tasks_doc = {"tasks": []}
        state = {"tasks": {}}

    tasks_by_id = {t["id"]: t for t in tasks_doc.get("tasks", [])}
    if target_id not in tasks_by_id:
        print(f"Unknown work item or task: {target_id}", file=sys.stderr)
        return 1

    task = tasks_by_id[target_id]
    ts = state["tasks"].get(target_id, {})
    status = str(ts.get("status") or "pending")
    lease = ts.get("lease") if isinstance(ts.get("lease"), dict) else None
    task_dep_pol = _task_dependent_policy(task, tasks_doc)
    unmet_deps = [
        dep for dep in task.get("depends_on", [])
        if dep in state["tasks"] and not _is_dep_satisfied(state["tasks"][dep], state, tasks_doc, dependent_policy=task_dep_pol)
    ]
    lv = ts.get("last_verification") if isinstance(ts.get("last_verification"), dict) else None
    has_passing_verify = bool(lv and lv.get("passed") and lv.get("attempt") == ts.get("attempt", 1))

    if status == "pending":
        if unmet_deps:
            next_cmd = f"# Waiting on dependencies: {', '.join(unmet_deps)}"
        else:
            next_cmd = f"{CLI_CMD} claim {target_id} --agent <AGENT>"
    elif status == "in_progress":
        agent_id = (lease or {}).get("agent_id") or "<AGENT>"
        if has_passing_verify:
            next_cmd = f"{CLI_CMD} complete {target_id} --agent {agent_id} --summary \"<summary>\""
        else:
            next_cmd = f"{CLI_CMD} verify {target_id} --agent {agent_id}"
    elif status == "done":
        if ts.get("merged_at") or ts.get("merge_commit"):
            next_cmd = ""
        else:
            next_cmd = f"{CLI_CMD} merge {target_id}"
    elif status == "blocked":
        next_cmd = f"{CLI_CMD} unblock {target_id}"
    else:
        next_cmd = f"{CLI_CMD} status"

    scope_checklist = [
        "Edit ONLY files matching owned_paths: " + ", ".join(task.get("owned_paths", [])),
        "Never commit directly to the protected branch or modify files outside owned_paths.",
        "Run objective verification before claiming completion; prose alone is rejected.",
    ]

    linked_item = next((it for it in item_store.list_items() if target_id in it.task_ids), None)
    if linked_item is not None:
        linked_wf = wf_store.get_workflow(linked_item.workflow_id, version=linked_item.workflow_version)
        if linked_wf is not None and linked_wf.scope_guard is not None:
            sg = linked_wf.scope_guard
            if sg.forbid_categories:
                scope_checklist.append(
                    f"Linked workflow '{linked_wf.workflow_id}' forbids: {', '.join(sg.forbid_categories)}"
                )
            if sg.promote_to:
                scope_checklist.append(
                    f"If scope expands, run: {CLI_CMD} item reclassify {linked_item.item_id} "
                    f"--to {sg.promote_to} --reason \"<why>\""
                )

    gates = [
        {"type": "owned_paths_boundary", "paths": list(task.get("owned_paths", []))},
        *[{"type": "command", "command": c} for c in task.get("verify_commands", [])],
        {"type": "receipt_valid", "passed": has_passing_verify},
    ]

    task_guide: dict[str, Any] = {
        "kind": "task",
        "task_id": target_id,
        "title": task["title"],
        "phase": task.get("phase", ""),
        "task_kind": task.get("kind", "feature"),
        "status": status,
        "attempt": int(ts.get("attempt", 1)),
        "max_attempts": int(task.get("max_attempts", 3)),
        "capability": ts.get("current_capability") or task.get("capability") or "L3",
        "effort": ts.get("current_effort") or task.get("effort") or "medium",
        "plan_doc": task.get("plan_doc", ""),
        "owned_paths": list(task.get("owned_paths", [])),
        "readonly_paths": list(task.get("readonly_paths", [])),
        "exclusive_resources": list(task.get("exclusive_resources", [])),
        "depends_on": list(task.get("depends_on", [])),
        "unmet_dependencies": unmet_deps,
        "verify_commands": list(task.get("verify_commands", [])),
        "dod": list(task.get("dod", [])),
        "lease": lease,
        "required_artifacts": [task["plan_doc"]] if task.get("plan_doc") else [],
        "gates": gates,
        "scope_guard": {
            "checklist": scope_checklist,
            "linked_item_id": linked_item.item_id if linked_item is not None else None,
        },
        "next_command": next_cmd,
        "summary": (
            f"Task {target_id} ('{task['title']}') status={status}, "
            f"capability={ts.get('current_capability') or task.get('capability') or 'L3'}. "
            f"Next command: {next_cmd or 'none (already merged)'}"
        ),
    }

    if args.json:
        print(json.dumps(task_guide, indent=2, ensure_ascii=False))
    else:
        print(_render_task_guide_text(task_guide))
    return 0


def _prompt_choice(label: str, choices: list[str], default: str) -> str:
    try:
        raw = input(f"{label} [{'/'.join(choices)}] (default: {default}): ").strip()
    except EOFError:
        return default
    if not raw:
        return default
    if raw in choices:
        return raw
    print(f"Invalid choice '{raw}'; keeping default '{default}'.", file=sys.stderr)
    return default


def cmd_setup(args: argparse.Namespace) -> int:
    from agent_harness.bootstrap import bootstrap_project

    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)

    # Phase 1: Read-only repository inspection
    inspection = inspect_core.inspect_repository(root)
    recs = inspection.get("recommendations") or {}
    ci_providers = (inspection.get("ci") or {}).get("providers") or []
    existing_lay = resolve_layout(root)

    interactive = (not args.non_interactive) and (not args.json) and sys.stdin.isatty()
    available_presets = wf_diagram_core.list_workflow_presets()

    # Resolve storage profile
    if args.profile:
        selected_profile = args.profile
        profile_source = "explicit_flag"
    elif existing_lay is not None and not args.reconfigure:
        selected_profile = existing_lay.profile
        profile_source = "existing_config"
    else:
        selected_profile = str(recs.get("storage_profile") or "in-repo-tracked")
        profile_source = "inspection_recommendation"

    # Resolve workflow preset
    if args.preset:
        selected_preset = args.preset
        preset_source = "explicit_flag"
    else:
        selected_preset = "dev-standard" if "dev-standard" in available_presets else (available_presets[0] if available_presets else "minimal")
        preset_source = "recommended_default"

    # Resolve enforcement mode
    if args.enforcement:
        selected_enforcement = args.enforcement
        enforcement_source = "explicit_flag"
    else:
        selected_enforcement = str(recs.get("enforcement") or "strict")
        enforcement_source = "inspection_recommendation"

    # Resolve human approval mode
    if args.approval_mode:
        selected_approval_mode = args.approval_mode
        approval_source = "explicit_flag"
    else:
        selected_approval_mode = "chat_or_cli"
        approval_source = "default"

    if interactive:
        if not args.profile:
            selected_profile = _prompt_choice("Storage profile", list(layout_core.STORAGE_PROFILES), selected_profile)
            profile_source = "interactive_prompt"
        if not args.preset and available_presets:
            selected_preset = _prompt_choice("Workflow preset", available_presets, selected_preset)
            preset_source = "interactive_prompt"
        if not args.enforcement:
            selected_enforcement = _prompt_choice("Governance enforcement", list(layout_core.ENFORCEMENT_MODES), selected_enforcement)
            enforcement_source = "interactive_prompt"
        if not args.approval_mode:
            selected_approval_mode = _prompt_choice("Human approval mode", list(wf_core.VALID_APPROVAL_MODES), selected_approval_mode)
            approval_source = "interactive_prompt"

    # Validate & load preset before mutating anything
    try:
        preset_wf = wf_diagram_core.load_workflow_preset(selected_preset)
    except wf_core.WorkflowError as exc:
        print(f"setup error: {exc}", file=sys.stderr)
        return 2

    preset_delivery, preset_verification = _extract_workflow_delivery_verification(preset_wf)

    # Resolve delivery & verification explicitly (never silently hidden!)
    if args.delivery:
        selected_delivery = args.delivery
        delivery_source = "explicit_flag"
    else:
        selected_delivery = preset_delivery or ("pull-request" if ci_providers else "local-merge")
        delivery_source = "preset_default" if preset_delivery else "inspection_recommendation"

    if args.verification:
        selected_verification = args.verification
        verification_source = "explicit_flag"
    else:
        selected_verification = preset_verification or ("hybrid" if ci_providers else "local")
        verification_source = "preset_default" if preset_verification else "inspection_recommendation"

    if interactive:
        if not args.delivery:
            selected_delivery = _prompt_choice("Delivery strategy", list(VALID_DELIVERY_STRATEGIES), selected_delivery)
            delivery_source = "interactive_prompt"
        if not args.verification:
            selected_verification = _prompt_choice("Verification mode", list(VALID_VERIFICATION_MODES), selected_verification)
            verification_source = "interactive_prompt"

    # Phase 2: Bootstrap / apply configuration + workflow preset + WORKFLOW.md
    try:
        boot_result = bootstrap_project(
            root,
            preset="auto",
            profile=selected_profile,
            enforcement=selected_enforcement,
            force=bool(args.reconfigure),
            respect_existing_hooks=True,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"setup error: {exc}", file=sys.stderr)
        return 2

    _STATE_DIR_CACHE.clear()
    lay = resolve_layout(root)
    if lay is None:
        cfg_data = load_json(pathlib.Path(boot_result["layout"]["config_path"]))
        lay = layout_core.layout_from_config(root, cfg_data, config_path=boot_result["layout"]["config_path"])

    # Apply workflow delivery/verification choices onto the workflow definition
    configured_wf = _apply_delivery_verification_to_workflow(
        preset_wf,
        delivery_strategy=selected_delivery if (args.delivery or preset_delivery != selected_delivery) else None,
        verification_mode=selected_verification if (args.verification or preset_verification != selected_verification) else None,
    )

    wf_store = wf_core.WorkflowStore.from_layout(lay)
    existing_wf = wf_store.get_workflow(configured_wf.workflow_id)
    if existing_wf is None:
        active_wf = wf_store.add_workflow(configured_wf)
    elif args.reconfigure:
        active_wf = wf_store.edit_workflow(configured_wf.workflow_id, new_definition=configured_wf)
    else:
        active_wf = existing_wf

    # Persist v2 setup preferences into config.json (and governance.json enforcement)
    cfg_path = lay.config_path
    cfg_doc = load_json(cfg_path) if cfg_path.is_file() else dict(lay.config)
    cfg_doc["human_approval"] = {"mode": selected_approval_mode}
    cfg_doc["default_workflow"] = active_wf.workflow_id
    cfg_doc["delivery"] = {
        "strategy": selected_delivery,
        "merge_owner": "harness" if selected_delivery == "local-merge" else "human",
        "dependent_policy": "wait_for_merge",
    }
    cfg_doc["verification"] = {
        "mode": selected_verification,
    }
    gov_cfg = dict(cfg_doc.get("governance") or {})
    gov_cfg["enforcement"] = selected_enforcement
    cfg_doc["governance"] = gov_cfg
    atomic_write_json(cfg_path, cfg_doc)

    if lay.governance_path.is_file():
        gov_doc = load_json(lay.governance_path)
        if isinstance(gov_doc, dict) and gov_doc.get("enforcement") != selected_enforcement:
            gov_doc["enforcement"] = selected_enforcement
            atomic_write_json(lay.governance_path, gov_doc)

    _STATE_DIR_CACHE.clear()
    lay = resolve_layout(root) or layout_core.layout_from_config(root, cfg_doc, config_path=cfg_path)

    # Generate Mermaid preview and write WORKFLOW.md cleanly according to storage profile (never polluting git in stealth mode!)
    mermaid_preview = wf_diagram_core.compile_mermaid(active_wf)
    workflow_md_text = wf_diagram_core.render_workflow_markdown(active_wf)
    workflow_md_path = (lay.harness_home / "WORKFLOW.md") if lay.is_stealth else (lay.docs_dir / "WORKFLOW.md")
    atomic_write_text(workflow_md_path, workflow_md_text)

    with contextlib.suppress(OSError):
        append_event(
            root,
            "HARNESS_SETUP_COMPLETED",
            {
                "profile": selected_profile,
                "preset": selected_preset,
                "workflow_id": active_wf.workflow_id,
                "workflow_version": active_wf.version,
                "enforcement": selected_enforcement,
                "approval_mode": selected_approval_mode,
                "delivery_strategy": selected_delivery,
                "verification_mode": selected_verification,
                "reconfigured": bool(args.reconfigure),
                "workflow_md_path": str(workflow_md_path),
            },
            now=now,
        )

    explicit_notices: list[str] = []
    if delivery_source != "explicit_flag":
        explicit_notices.append(
            f"Delivery strategy set to '{selected_delivery}' ({delivery_source}); "
            f"pass --delivery <local-merge|pull-request|branch-only> --reconfigure to change."
        )
    if verification_source != "explicit_flag":
        explicit_notices.append(
            f"Verification mode set to '{selected_verification}' ({verification_source}); "
            f"pass --verification <local|ci|hybrid> --reconfigure to change."
        )

    result = {
        "configured": True,
        "reconfigured": bool(args.reconfigure),
        "phase1_inspection": inspection,
        "phase2_choices": {
            "storage_profile": {"value": selected_profile, "source": profile_source},
            "workflow_preset": {"value": selected_preset, "source": preset_source},
            "enforcement": {"value": selected_enforcement, "source": enforcement_source},
            "approval_mode": {"value": selected_approval_mode, "source": approval_source},
            "delivery": {"strategy": selected_delivery, "source": delivery_source},
            "verification": {"mode": selected_verification, "source": verification_source},
        },
        "explicit_notices": explicit_notices,
        "workflow": {
            "workflow_id": active_wf.workflow_id,
            "version": active_wf.version,
            "stages": list(active_wf.stage_ids()),
            "path": str(wf_store.workflow_path(active_wf.workflow_id)),
        },
        "workflow_md_path": str(workflow_md_path),
        "mermaid_preview": mermaid_preview,
        "bootstrap": boot_result,
        "layout": lay.to_dict(),
    }

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        stacks_str = ", ".join((inspection.get("stacks") or {}).get("detected") or ["generic"])
        lines = [
            "Agent Harness Two-Phase Setup Complete",
            "Phase 1 — Repository Inspection:",
            f"  Repo age:        {inspection.get('repo_age_profile', 'greenfield')} ({inspection.get('commit_count', 0)} commit(s))",
            f"  Stacks:          {stacks_str}",
            f"  CI detected:     {', '.join(ci_providers) if ci_providers else 'none'}",
            "Phase 2 — Applied Configuration (Explicit Choices):",
            f"  Storage profile: {selected_profile} ({profile_source}){' [stealth]' if lay.is_stealth else ''}",
            f"  Workflow preset: {active_wf.workflow_id} v{active_wf.version} ({preset_source})",
            f"  Enforcement:     {selected_enforcement} ({enforcement_source})",
            f"  Approval mode:   {selected_approval_mode} ({approval_source})",
            f"  Delivery:        {selected_delivery} ({delivery_source})",
            f"  Verification:    {selected_verification} ({verification_source})",
            f"  WORKFLOW.md:     {workflow_md_path}",
        ]
        if explicit_notices:
            lines.append("Notices:")
            for note in explicit_notices:
                lines.append(f"  - {note}")
        lines.extend(["", "Mermaid Workflow Preview:", "```mermaid", mermaid_preview.rstrip("\n"), "```"])
        print("\n".join(lines))
    return 0


def _parse_selector_flag(spec: str, *, default_can_override: bool) -> dict[str, Any]:
    """Parse `--selector <name:class[:effort]>` or `inherit` into a RuntimeMenuSelector dict."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Empty --selector specification")
    if raw.lower() in ("inherit", "inherit:inherit"):
        return {"name": "inherit", "is_inherit": True, "can_override_effort": default_can_override}
    parts = [p.strip() for p in raw.split(":")]
    if len(parts) not in (2, 3) or not parts[0]:
        raise ValueError(
            f"Invalid --selector {spec!r}: expected 'inherit' or '<name>:<economy|standard|frontier>[:<low|medium|high>]'"
        )
    name = parts[0]
    cls_norm = cap.normalize_model_class(parts[1])
    if cls_norm is None:
        raise ValueError(
            f"Invalid model class in --selector {spec!r}: expected economy, standard, or frontier"
        )
    if len(parts) == 2:
        return {
            "name": name,
            "model_class": cls_norm,
            "can_override_effort": default_can_override,
        }
    raw_eff = parts[2].lower()
    if raw_eff in ("*", "any", "auto", "override"):
        return {
            "name": name,
            "model_class": cls_norm,
            "can_override_effort": True,
        }
    eff_norm = cap.normalize_effort(raw_eff)
    if eff_norm is None:
        raise ValueError(
            f"Invalid effort in --selector {spec!r}: expected low, medium, or high"
        )
    return {
        "name": name,
        "model_class": cls_norm,
        "fixed_effort": eff_norm,
        "can_override_effort": False,
    }


def _cmd_session_register_menu(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    now = utc_now(args.now)

    if args.file and args.json_data:
        print("Specify at most one of --file or --json-data.", file=sys.stderr)
        return 2

    menu_data: dict[str, Any] = {}
    if args.file:
        src_path = pathlib.Path(args.file).expanduser()
        if not src_path.is_file():
            print(f"Runtime menu file not found: {src_path}", file=sys.stderr)
            return 1
        try:
            loaded = json.loads(src_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Failed to read runtime menu JSON {src_path}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print(f"Runtime menu file must contain a JSON object: {src_path}", file=sys.stderr)
            return 2
        menu_data = dict(loaded)
    elif args.json_data:
        try:
            loaded = json.loads(args.json_data)
        except json.JSONDecodeError as exc:
            print(f"Invalid --json-data payload: {exc}", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print("--json-data must decode to a JSON object.", file=sys.stderr)
            return 2
        menu_data = dict(loaded)

    if args.session_model is not None:
        menu_data["session_model"] = args.session_model
    if args.session_class is not None:
        menu_data["session_class"] = args.session_class
    if args.session_effort is not None:
        menu_data["session_effort"] = args.session_effort
    if args.can_override_effort is not None:
        menu_data["can_override_effort"] = bool(args.can_override_effort)

    default_override = bool(menu_data.get("can_override_effort", False))
    if args.selector:
        existing_selectors = list(menu_data.get("selectors") or [])
        try:
            for sel_spec in args.selector:
                existing_selectors.append(
                    _parse_selector_flag(sel_spec, default_can_override=default_override)
                )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        menu_data["selectors"] = existing_selectors

    sdir = state_dir(root)
    try:
        menu = cap.register_runtime_menu(sdir, args.runtime, menu_data, now=now)
    except (cap.CapabilityConfigError, ValueError) as exc:
        print(f"Invalid runtime menu: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Failed to persist runtime menu: {exc}", file=sys.stderr)
        return 1

    saved_path = cap.runtime_menu_path(sdir, menu.runtime)
    payload = {
        "registered": True,
        "runtime": menu.runtime,
        "path": str(saved_path),
        "menu": menu.to_dict(),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        sess_parts = [
            p for p in (menu.session_model, menu.session_class, menu.session_effort) if p
        ]
        sess_desc = " / ".join(sess_parts) if sess_parts else "unspecified"
        print(
            f"Registered runtime capability menu for '{menu.runtime}' at {saved_path} "
            f"(session: {sess_desc}, selectors: {len(menu.selectors)}, "
            f"can_override_effort: {menu.can_override_effort})."
        )
    return 0


def _cmd_session_show_menu(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    sdir = state_dir(root)

    if args.runtime:
        try:
            menu = cap.load_runtime_menu(sdir, args.runtime)
        except cap.CapabilityConfigError as exc:
            print(f"Malformed runtime menu: {exc}", file=sys.stderr)
            return 1
        target_path = cap.runtime_menu_path(sdir, args.runtime)
        payload = {
            "runtime": args.runtime,
            "registered": menu is not None,
            "path": str(target_path),
            "menu": menu.to_dict() if menu is not None else None,
        }
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            if menu is None:
                print(
                    f"No runtime capability menu registered for '{args.runtime}' (expected {target_path}). "
                    f"Register one with: {CLI_CMD} session register-menu --runtime {args.runtime} ..."
                )
            else:
                lines = [
                    f"Runtime Capability Menu ({menu.runtime}) — {target_path}",
                    f"  Registered At:       {menu.registered_at or 'unknown'}",
                    f"  Session Model:       {menu.session_model or 'unspecified'}",
                    f"  Session Class:       {menu.session_class or 'unspecified'}",
                    f"  Session Effort:      {menu.session_effort or 'unspecified'}",
                    f"  Can Override Effort: {menu.can_override_effort}",
                    f"  Selectors ({len(menu.selectors)}):",
                ]
                for sel in menu.selectors:
                    cls_str = "inherit" if sel.is_inherit else (sel.model_class or "unclassified")
                    eff_str = sel.fixed_effort or ("overrideable" if sel.can_override_effort else "session")
                    lines.append(f"    - {sel.name}: class={cls_str}, effort={eff_str}")
                print("\n".join(lines))
        return 0

    menus: list[dict[str, Any]] = []
    if sdir.is_dir():
        candidates = sorted(sdir.glob("runtime-menu-*.json"))
        generic_path = sdir / "runtime-menu.json"
        if generic_path.is_file():
            candidates.append(generic_path)
        for path in candidates:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                rt_name = str(raw.get("runtime") or "").strip() or None
                loaded = cap.load_runtime_menu(sdir, rt_name) if path.name != "runtime-menu.json" else cap.load_runtime_menu(sdir, None)
                if loaded is not None:
                    menus.append({"path": str(path), "menu": loaded.to_dict()})
            except (OSError, ValueError, cap.CapabilityConfigError):
                continue

    payload_all = {
        "registered": len(menus) > 0,
        "count": len(menus),
        "menus": [entry["menu"] for entry in menus],
        "paths": [entry["path"] for entry in menus],
    }
    if args.json:
        print(json.dumps(payload_all, indent=2, ensure_ascii=False))
    else:
        if not menus:
            print(
                f"No runtime capability menus registered under {sdir}. "
                f"Register one with: {CLI_CMD} session register-menu --runtime <name> ..."
            )
        else:
            print(f"Registered runtime capability menus ({len(menus)}):")
            for entry in menus:
                m = entry["menu"]
                print(
                    f"  - {m['runtime']}: model={m.get('session_model') or 'n/a'} "
                    f"class={m.get('session_class') or 'n/a'} "
                    f"effort={m.get('session_effort') or 'n/a'} "
                    f"selectors={len(m.get('selectors') or [])} ({entry['path']})"
                )
    return 0


def _cmd_session_model_insights(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    sdir = state_dir(root)
    menu: cap.RuntimeMenu | None = None
    with contextlib.suppress(cap.CapabilityConfigError, OSError):
        menu = cap.load_runtime_menu(sdir, getattr(args, "runtime", None))
    report = cap.analyze_model_insights(
        state_file(root, EVENTS_FILE_NAME),
        min_samples=args.min_samples,
        failure_threshold=args.failure_threshold,
        runtime_menu=menu,
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(cap.render_model_insights_text(report))
    return 0


def cmd_session(args: argparse.Namespace) -> int:
    subcmd = args.session_command
    if subcmd == "register-menu":
        return _cmd_session_register_menu(args)
    if subcmd == "show-menu":
        return _cmd_session_show_menu(args)
    if subcmd == "model-insights":
        return _cmd_session_model_insights(args)
    print(f"Unknown session subcommand: {subcmd}", file=sys.stderr)
    return 1


def _cmd_conformance_init_sandbox(args: argparse.Namespace) -> int:
    try:
        spec = conformance_core.init_sandbox(
            args.scenario_id,
            target_dir=args.dir,
            stealth_profile=args.stealth_profile,
        )
    except (conformance_core.ConformanceError, ValueError, OSError) as exc:
        print(f"Conformance init-sandbox failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(spec.to_dict(), indent=2, ensure_ascii=False))
    else:
        lines = [
            f"Initialized Conformance Sandbox {spec.scenario_id}",
            f"  Sandbox Dir: {spec.sandbox_dir}",
            f"  Repo Dir:    {spec.repo_dir}",
            f"  Meta File:   {spec.meta_path}",
            f"  Profile:     {spec.profile}",
        ]
        if spec.repos:
            lines.append("  Repos:")
            for alias, path in spec.repos.items():
                lines.append(f"    - {alias}: {path}")
        lines.extend(["", "Scenario Prompt:", spec.prompt])
        print("\n".join(lines))
    return 0


def _cmd_conformance_grade(args: argparse.Namespace) -> int:
    try:
        grade = conformance_core.grade_sandbox(
            args.sandbox_dir,
            scenario_id=args.scenario,
            runtime=args.runtime,
            telemetry_paths=args.telemetry or None,
        )
    except (conformance_core.ConformanceError, ValueError, OSError) as exc:
        print(f"Conformance grade failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(grade.to_dict(), indent=2, ensure_ascii=False))
    else:
        status_label = grade.status.upper()
        lines = [
            f"Conformance Grade — {grade.scenario_id} [{grade.runtime}]: {status_label}",
            f"  Sandbox: {grade.sandbox_dir}",
        ]
        for chk in grade.checks:
            mark = "PASS" if chk.passed else chk.severity.upper()
            lines.append(f"  [{mark}] {chk.check_id}: {chk.message}")
        if grade.notes:
            lines.append(f"  Notes: {grade.notes}")
        print("\n".join(lines))
    return 0 if grade.passed else 1


def _cmd_conformance_run(args: argparse.Namespace) -> int:
    try:
        grades = conformance_core.run_conformance(
            args.runtime,
            args.scenarios,
            driver_cmd=args.driver_cmd,
            results_dir=args.results_dir,
            sandboxes_root=args.sandboxes_root,
            dry_run=args.dry_run,
            timeout_sec=args.timeout,
        )
    except (conformance_core.ConformanceError, ValueError, OSError) as exc:
        print(f"Conformance run failed: {exc}", file=sys.stderr)
        return 1

    report_path: str | None = None
    if args.out:
        out_p = pathlib.Path(args.out).expanduser().resolve()
        conformance_core.render_parity_report(grades, out_path=out_p)
        report_path = str(out_p)

    all_passed = all(g.passed for g in grades)
    if args.json:
        payload = {
            "runtime": args.runtime,
            "dry_run": bool(args.dry_run),
            "passed": all_passed,
            "total": len(grades),
            "passed_count": sum(1 for g in grades if g.passed),
            "results_dir": str(pathlib.Path(args.results_dir).expanduser().resolve()) if args.results_dir else None,
            "report_path": report_path,
            "grades": [g.to_dict() for g in grades],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        passed_cnt = sum(1 for g in grades if g.passed)
        lines = [
            f"Conformance Run — runtime={args.runtime} ({passed_cnt}/{len(grades)} passed)"
        ]
        for g in grades:
            lines.append(f"  - {g.scenario_id}: {g.status.upper()} | {g.notes} ({g.sandbox_dir})")
        if report_path:
            lines.append(f"Parity report written to: {report_path}")
        print("\n".join(lines))
    return 0 if all_passed else 1


def _cmd_conformance_report(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root).resolve()
    res_dir = (
        pathlib.Path(args.results).expanduser().resolve()
        if args.results
        else (state_dir(root) / "conformance")
    )
    grades = conformance_core.load_conformance_results(res_dir)
    out_p = pathlib.Path(args.out).expanduser().resolve() if args.out else None
    markdown = conformance_core.render_parity_report(
        grades,
        out_path=out_p,
        title=args.title,
    )
    if args.json:
        payload = {
            "results_dir": str(res_dir),
            "grade_count": len(grades),
            "runtimes": sorted({g.runtime for g in grades}),
            "out_path": str(out_p) if out_p is not None else None,
            "markdown": markdown,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif out_p is not None:
        print(f"Conformance parity report ({len(grades)} grade(s)) written to: {out_p}")
    else:
        print(markdown, end="")
    return 0


def cmd_conformance(args: argparse.Namespace) -> int:
    subcmd = args.conformance_command
    if subcmd == "init-sandbox":
        return _cmd_conformance_init_sandbox(args)
    if subcmd == "grade":
        return _cmd_conformance_grade(args)
    if subcmd == "run":
        return _cmd_conformance_run(args)
    if subcmd == "report":
        return _cmd_conformance_report(args)
    print(f"Unknown conformance subcommand: {subcmd}", file=sys.stderr)
    return 1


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

    p_setup = sub.add_parser("setup", help="Two-phase repository setup (inspect -> configure profile, workflow preset, delivery, verification, WORKFLOW.md)")
    p_setup.add_argument("--profile", choices=list(layout_core.STORAGE_PROFILES), default=None,
                         help="Storage profile (default: inspection recommendation)")
    p_setup.add_argument("--preset", default=None,
                         help="Workflow preset name (e.g. minimal, dev-standard, product-full, hybrid-research)")
    p_setup.add_argument("--enforcement", choices=list(layout_core.ENFORCEMENT_MODES), default=None,
                         help="Governance enforcement mode: advisory, scoped, strict")
    p_setup.add_argument("--approval-mode", choices=list(wf_core.VALID_APPROVAL_MODES), default=None,
                         help="Human approval mode: chat_or_cli or cli_only")
    p_setup.add_argument("--delivery", choices=list(VALID_DELIVERY_STRATEGIES), default=None,
                         help="Explicit delivery strategy: local-merge, pull-request, or branch-only")
    p_setup.add_argument("--verification", choices=list(VALID_VERIFICATION_MODES), default=None,
                         help="Explicit verification mode: local, ci, or hybrid")
    p_setup.add_argument("--reconfigure", action="store_true", help="Reconfigure existing harness settings and workflow")
    p_setup.add_argument("--non-interactive", action="store_true", help="Run non-interactively without prompting stdin")
    p_setup.add_argument("--json", action="store_true", help="Output structured JSON setup report")

    p_wf = sub.add_parser("workflow", help="Manage declarative versioned workflows, Mermaid diagrams, and insights")
    wf_sub = p_wf.add_subparsers(dest="workflow_command", required=True)

    p_wf_list = wf_sub.add_parser("list", help="List registered workflows and available bundled presets")
    p_wf_list.add_argument("--json", action="store_true", help="Output structured JSON list")

    p_wf_show = wf_sub.add_parser("show", help="Show a workflow definition (active or historical version)")
    p_wf_show.add_argument("workflow_id", help="Workflow identifier")
    p_wf_show.add_argument("--version", type=int, default=None, help="Historical version number to inspect")
    p_wf_show.add_argument("--json", action="store_true", help="Output structured JSON definition")

    p_wf_add = wf_sub.add_parser("add", help="Register a new workflow from a bundled preset or JSON file")
    p_wf_add.add_argument("workflow_id", help="Workflow identifier to create")
    p_wf_add.add_argument("--preset", default=None, help="Bundled workflow preset name")
    p_wf_add.add_argument("--from-file", default=None, help="Path to a workflow JSON file")
    p_wf_add.add_argument("--overwrite", action="store_true", help="Overwrite an existing workflow definition")
    p_wf_add.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_wf_edit = wf_sub.add_parser("edit", help="Evolve an existing workflow (auto-bumps version and preserves history)")
    p_wf_edit.add_argument("workflow_id", help="Workflow identifier to edit")
    p_wf_edit.add_argument("--add-stage", default=None, help="New stage ID to insert")
    p_wf_edit.add_argument("--name", default=None, help="Display name for --add-stage")
    p_wf_edit.add_argument("--actor", choices=list(wf_core.VALID_ACTORS), default="orchestrator",
                           help="Actor for --add-stage (default: orchestrator)")
    p_wf_edit.add_argument("--mode", choices=list(wf_core.VALID_STAGE_MODES), default="interactive",
                           help="Stage execution mode for --add-stage (default: interactive)")
    p_wf_edit.add_argument("--capability", choices=list(cap.CAPABILITY_LEVELS), default=None,
                           help="Semantic capability level for --add-stage (L1..L5)")
    p_wf_edit.add_argument("--after", default=None, help="Insert --add-stage after this stage ID")
    p_wf_edit.add_argument("--before", default=None, help="Insert --add-stage before this stage ID")
    p_wf_edit.add_argument("--optional", action="store_true", help="Mark --add-stage as optional/skippable")
    p_wf_edit.add_argument("--artifact", action="append", default=[], help="Required artifact URI for --add-stage (repeatable)")
    p_wf_edit.add_argument("--gate", action="append", default=[], help="Stage gate spec for --add-stage (repeatable)")
    p_wf_edit.add_argument("--on-reject", default=None, help="Rejection target stage ID for --add-stage")
    p_wf_edit.add_argument("--remove-stage", default=None, help="Stage ID to remove")
    p_wf_edit.add_argument("--set-delivery", default=None,
                           help="Delivery strategy (local-merge, pull-request, branch-only, or JSON object)")
    p_wf_edit.add_argument("--merge-owner", choices=["human", "harness", "auto"], default=None,
                           help="Optional merge_owner override paired with --set-delivery")
    p_wf_edit.add_argument("--dependent-policy", choices=["wait_for_merge", "stacked_pr"], default=None,
                           help="Optional dependent_policy override paired with --set-delivery")
    p_wf_edit.add_argument("--set-verification", default=None,
                           help="Verification mode (local, ci, hybrid, or JSON object)")
    p_wf_edit.add_argument("--stage", default=None, help="Target stage ID for --set-delivery / --set-verification")
    p_wf_edit.add_argument("--description", default=None, help="Update workflow description")
    p_wf_edit.add_argument("--from-file", default=None, help="Replace workflow stages/fields from a JSON file")
    p_wf_edit.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_wf_mig = wf_sub.add_parser("migrate", help="Apply grandfather or migrate version policy to active work items")
    p_wf_mig.add_argument("workflow_id", help="Workflow identifier")
    p_wf_mig.add_argument("--to-version", type=int, required=True, help="Target workflow version number")
    p_wf_mig.add_argument("--policy", choices=list(wf_core.VALID_MIGRATION_POLICIES), default="grandfather",
                          help="Migration policy: grandfather (default) or migrate")
    p_wf_mig.add_argument("--map", action="append", default=[], help="Explicit stage remap old=new (repeatable)")
    p_wf_mig.add_argument("--include-earlier", choices=["skip", "run"], default="skip",
                          help="How to handle stages added earlier than current stage: skip (default) or run")
    p_wf_mig.add_argument("--json", action="store_true", help="Output structured JSON report")

    p_wf_diag = wf_sub.add_parser("diagram", help="Compile a workflow into Mermaid flowchart or WORKFLOW.md (static or --live)")
    p_wf_diag.add_argument("workflow_id", nargs="?", default=None, help="Workflow identifier (optional if --item or default workflow is set)")
    p_wf_diag.add_argument("--item", default=None, help="Work item ID for live overlay")
    p_wf_diag.add_argument("--version", type=int, default=None, help="Specific workflow version to render")
    p_wf_diag.add_argument("--live", action="store_true", help="Overlay live work-item stage status classes")
    p_wf_diag.add_argument("--markdown", action="store_true", help="Render full WORKFLOW.md instead of raw Mermaid")
    p_wf_diag.add_argument("--out", default=None, help="Write rendered diagram or WORKFLOW.md to path")

    p_wf_ins = wf_sub.add_parser("insights", help="Analyze local events and items for advisory workflow suggestions")
    p_wf_ins.add_argument("--min-occurrences", type=int, default=3, help="Minimum pattern occurrences to report (default: 3)")
    p_wf_ins.add_argument("--json", action="store_true", help="Output structured JSON report")

    p_item = sub.add_parser("item", help="Manage optional Level 1 tracked work items across workflow stages")
    item_sub = p_item.add_subparsers(dest="item_command", required=True)

    p_item_start = item_sub.add_parser("start", help="Start a Level 1 work item on an explicit or auto-classified workflow")
    p_item_start.add_argument("--title", required=True, help="Work item title")
    p_item_start.add_argument("--workflow", default=None, help="Explicit workflow ID")
    p_item_start.add_argument("--auto", action="store_true", help="Auto-classify the best matching workflow from title/request")
    p_item_start.add_argument("--request", default="", help="Original user request for classification and traceability")
    p_item_start.add_argument("--id", default=None, help="Explicit work item ID (default: next I<n>)")
    p_item_start.add_argument("--actor", default="orchestrator", help="Actor starting the work item (default: orchestrator)")
    p_item_start.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_item_show = item_sub.add_parser("show", help="Show detailed state of a Level 1 work item")
    p_item_show.add_argument("item_id", help="Work item ID")
    p_item_show.add_argument("--json", action="store_true", help="Output structured JSON state")

    p_item_list = item_sub.add_parser("list", help="List all Level 1 work items")
    p_item_list.add_argument("--json", action="store_true", help="Output structured JSON list")

    p_item_adv = item_sub.add_parser("advance", help="Evaluate stage gates and advance a work item to the next stage")
    p_item_adv.add_argument("item_id", help="Work item ID")
    p_item_adv.add_argument("--actor", default="orchestrator", help="Actor advancing the stage (default: orchestrator)")
    p_item_adv.add_argument("--skip", action="store_true", help="Skip current optional/skippable stage")
    p_item_adv.add_argument("--skip-reason", default="", help="Audited reason when skipping an optional stage")
    p_item_adv.add_argument("--attest", action="append", default=[],
                            help="Record artifact attestation formatted as <uri>=<summary> (repeatable)")
    p_item_adv.add_argument("--json", action="store_true", help="Output structured JSON transition result")

    p_item_appr = item_sub.add_parser("approve", help="Record human approval for a work item's current stage")
    p_item_appr.add_argument("item_id", help="Work item ID")
    p_item_appr.add_argument("--via", choices=list(wf_core.VALID_APPROVAL_CHANNELS), default="cli",
                             help="Approval channel: cli or chat (enforces human_approval.mode)")
    p_item_appr.add_argument("--actor", default="human", help="Approving actor name (default: human)")
    p_item_appr.add_argument("--note", default="", help="Optional approval note")
    p_item_appr.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_item_rej = item_sub.add_parser("reject", help="Reject a work item's current stage and transition to on_reject")
    p_item_rej.add_argument("item_id", help="Work item ID")
    p_item_rej.add_argument("--reason", required=True, help="Reason for rejection")
    p_item_rej.add_argument("--actor", default="human", help="Rejecting actor name (default: human)")
    p_item_rej.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_item_rec = item_sub.add_parser("reclassify", help="Reclassify a work item to another workflow preserving context")
    p_item_rec.add_argument("item_id", help="Work item ID")
    p_item_rec.add_argument("--to", required=True, help="Target workflow ID")
    p_item_rec.add_argument("--reason", required=True, help="Reason for reclassification")
    p_item_rec.add_argument("--actor", default="orchestrator", help="Actor reclassifying the item (default: orchestrator)")
    p_item_rec.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_guide = sub.add_parser("guide", help="Render a dynamic AI agent brief for a Level 1 WorkItem or Level 2 Task")
    p_guide.add_argument("id", help="WorkItem ID (e.g. I01) or Task ID (e.g. T01)")
    p_guide.add_argument("--json", action="store_true", help="Output structured JSON guide")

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

    p_ws = sub.add_parser("workspace", help="Manage multi-repo workspaces without creating an extra Git repository")
    ws_sub = p_ws.add_subparsers(dest="workspace_command", required=True)

    p_ws_create = ws_sub.add_parser("create", help="Create a parent-folder or virtual multi-repo workspace (zero extra Git repo)")
    p_ws_create.add_argument("name", help="Workspace display name")
    p_ws_create.add_argument("--dir", default=None, help="Parent folder directory (must not be a Git repo)")
    p_ws_create.add_argument("--virtual", action="store_true", help="Create a virtual workspace under XDG data/config dirs")
    p_ws_create.add_argument("--repo", action="append", default=[], help="Attach initial repository as <alias>=<path> (repeatable)")
    p_ws_create.add_argument("--docs-dir", default=None, help="Custom shared documentation directory")
    p_ws_create.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_ws_attach = ws_sub.add_parser("attach", help="Attach or update a Git repository alias inside a workspace")
    p_ws_attach.add_argument("alias", help="Repository alias (e.g. bff-api, web-frontend)")
    p_ws_attach.add_argument("path", help="Path to an existing Git repository")
    p_ws_attach.add_argument("--workspace", default=None, help="Workspace name or path (default: auto-discover from cwd/--root)")
    p_ws_attach.add_argument("--branch", default=None, help="Override detected default branch")
    p_ws_attach.add_argument("--profile", choices=list(layout_core.STORAGE_PROFILES), default=None,
                             help="Override detected storage profile")
    p_ws_attach.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_ws_status = ws_sub.add_parser("status", help="Inspect per-repo branch, clean/dirty state, HEAD SHA, and storage profile")
    p_ws_status.add_argument("--workspace", default=None, help="Workspace name or path (default: auto-discover from cwd/--root)")
    p_ws_status.add_argument("--json", action="store_true", help="Output structured JSON status")

    p_ws_audit = ws_sub.add_parser("audit", help="Run consolidated multi-repo workspace audit (zero extra Git repo, repo health, drift)")
    p_ws_audit.add_argument("--workspace", default=None, help="Workspace name or path (default: auto-discover from cwd/--root)")
    p_ws_audit.add_argument("--json", action="store_true", help="Output structured JSON audit report")

    p_ref = sub.add_parser("ref", help="Resolve strictly versioned cross-repo file references (<repo>@<ref>:<path>)")
    ref_sub = p_ref.add_subparsers(dest="ref_command", required=True)
    p_ref_resolve = ref_sub.add_parser(
        "resolve",
        help="Resolve <repo>@<ref>:<path> via git show (immune to checked-out branch) with optional read-only snapshot",
    )
    p_ref_resolve.add_argument("ref", help="Strictly versioned reference formatted as <repo>@<ref>:<path>")
    p_ref_resolve.add_argument("--workspace", default=None, help="Workspace name or path (default: auto-discover from cwd/--root)")
    p_ref_resolve.add_argument("--materialize", action="store_true", help="Materialize read-only (0444) snapshot under <state_dir>/cross-refs/")
    p_ref_resolve.add_argument("--json", action="store_true", help="Output structured JSON resolution payload")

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

    p_ver = sub.add_parser("verify", help="Run objective verify_commands (and optional CI checks) and write signed receipt")
    p_ver.add_argument("task_id")
    p_ver.add_argument("--agent", required=True)
    p_ver.add_argument("--cwd", default=None)
    p_ver.add_argument("--cmd-timeout", type=int, default=300)
    p_ver.add_argument("--keep-going", action="store_true")
    p_ver.add_argument("--mode", choices=list(ci_verify_core.VERIFICATION_MODES), default=None,
                       help="Verification mode: local (default), ci, or hybrid")
    p_ver.add_argument("--ci-workflow", action="append", default=[],
                       help="CI workflow name/file to verify (repeatable, used in ci/hybrid mode)")
    p_ver.add_argument("--ci-provider", default=None,
                       help=f"Override CiProvider URI (default: github://; env ${ENV_CI_URI})")
    p_ver.add_argument("--push", action="store_true",
                       help="Push task branch before checking CI (never pushes unless explicitly requested or configured)")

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
    p_add.add_argument("--repo", default=None, help="Target repository alias for multi-repo workspaces (scopes owned_paths to (repo, path))")
    p_add.add_argument("--cross-repo-ref", action="append", default=[],
                       help="Strictly versioned cross-repo reference <repo>@<ref>:<path> (repeatable)")
    p_add.add_argument("--exclusive-resource", action="append", default=[], help="Exclusive resource tag (repeatable)")
    p_add.add_argument("--timeout-sec", type=int, default=None)
    p_add.add_argument("--max-iterations", type=int, default=None)
    p_add.add_argument("--dry-run", action="store_true")

    p_merge = sub.add_parser("merge", help="Merge a done task branch into the protected branch (--no-ff; alias for deliver --strategy local-merge)")
    p_merge.add_argument("task_id")
    p_merge.add_argument("--into", default=None)
    p_merge.add_argument("--trailer", action="append", default=[], help="Trailer line appended to the merge message")
    p_merge.add_argument("--dry-run", action="store_true")
    p_merge.add_argument("--keep-branch", action="store_true", help="Do not delete the task/<id> branch (local or remote) after merging")

    p_deliver = sub.add_parser("deliver", help="Deliver a verified task branch via local-merge, pull-request, or branch-only")
    p_deliver.add_argument("task_id")
    p_deliver.add_argument("--strategy", choices=list(delivery_core.DELIVERY_STRATEGIES), default=None,
                           help="Explicit delivery strategy: local-merge, pull-request, or branch-only")
    p_deliver.add_argument("--base", default=None, help="Target base branch for PR or local merge")
    p_deliver.add_argument("--into", default=None, help="Alias for --base (local-merge target branch)")
    p_deliver.add_argument("--stacked", action="store_true",
                           help="Shortcut for --dependent-policy stacked_pr (target unmerged parent branch)")
    p_deliver.add_argument("--merge-owner", choices=list(delivery_core.MERGE_OWNERS), default=None,
                           help="Who owns PR merging: human, harness, or auto")
    p_deliver.add_argument("--dependent-policy", choices=list(delivery_core.DEPENDENT_POLICIES), default=None,
                           help="Dependent task unlock policy: wait_for_merge or stacked_pr")
    p_deliver.add_argument("--delivery-provider", default=None,
                           help=f"Override DeliveryProvider URI (default: github://; env ${ENV_DELIVERY_URI})")
    p_deliver.add_argument("--trailer", action="append", default=[], help="Extra trailer line appended to merge commit or PR body")
    p_deliver.add_argument("--draft", action="store_true", default=None, help="Open pull request in draft state")
    p_deliver.add_argument("--push", dest="push", action="store_true", default=None, help="Push branch before delivery")
    p_deliver.add_argument("--no-push", dest="push", action="store_false", help="Skip pushing branch before delivery")
    p_deliver.add_argument("--dry-run", action="store_true", help="Preview delivery without mutating git, PRs, or board")
    p_deliver.add_argument("--keep-branch", action="store_true", help="Keep task/<id> branch after local-merge")

    p_sync = sub.add_parser("sync", help="Synchronize open PR deliveries, transition merged PRs, unlock dependents, and clean worktrees")
    p_sync.add_argument("--delivery-provider", default=None,
                        help=f"Override DeliveryProvider URI (default: github://; env ${ENV_DELIVERY_URI})")
    p_sync.add_argument("--json", action="store_true", help="Output structured JSON sync report")

    p_audit = sub.add_parser("audit", help="Detect work on the protected branch that bypassed the harness")
    p_audit.add_argument("--json", action="store_true")

    p_guard = sub.add_parser("guard-commit", help="pre-commit guard: block guarded commits on the protected branch")
    p_guard.add_argument("--cwd", default=None)

    sub.add_parser("install-hooks", help="Point core.hooksPath at .githooks (idempotent)")
    sub.add_parser("migrate-tasks", help="Import legacy tasks.json + state.json into docs/tasks/*.md (lossless)")
    p_sb = sub.add_parser("session-brief", help="One-line low-token harness snapshot for session hooks")
    p_sb.add_argument("--runtime", "--ecosystem", dest="runtime", default=None)

    p_sess = sub.add_parser("session", help="Runtime Capability Handshake menu registration and empirical model telemetry")
    sess_sub = p_sess.add_subparsers(dest="session_command", required=True)

    p_sess_reg = sess_sub.add_parser(
        "register-menu",
        help="Register an ephemeral runtime capability menu (<state_dir>/runtime-menu-<runtime>.json)",
    )
    p_sess_reg.add_argument("--runtime", required=True, help="Runtime identifier (e.g. claude_code, antigravity, codex, generic)")
    p_sess_reg.add_argument("--file", default=None, help="Path to a JSON file defining the runtime menu")
    p_sess_reg.add_argument("--json-data", default=None, help="Inline JSON string defining the runtime menu")
    p_sess_reg.add_argument("--session-model", default=None, help="Current parent session model identifier")
    p_sess_reg.add_argument("--session-class", choices=list(cap.MODEL_CLASSES), default=None,
                            help="Current parent session model class: economy, standard, or frontier")
    p_sess_reg.add_argument("--session-effort", choices=list(cap.EFFORT_LEVELS), default=None,
                            help="Current parent session reasoning effort: low, medium, or high")
    p_sess_reg.add_argument("--can-override-effort", dest="can_override_effort", action="store_true", default=None,
                            help="Advertise that this runtime can override reasoning effort on subagent dispatch")
    p_sess_reg.add_argument("--no-override-effort", dest="can_override_effort", action="store_false",
                            help="Advertise that this runtime cannot override reasoning effort per dispatch")
    p_sess_reg.add_argument("--selector", action="append", default=[],
                            help="Register selector formatted as <name>:<class>[:<effort>] or 'inherit' (repeatable)")
    p_sess_reg.add_argument("--json", action="store_true", help="Output structured JSON result")

    p_sess_show = sess_sub.add_parser("show-menu", help="Display registered runtime capability menu(s) from <state_dir>")
    p_sess_show.add_argument("--runtime", default=None, help="Filter by runtime identifier (default: show all registered menus)")
    p_sess_show.add_argument("--json", action="store_true", help="Output structured JSON menu payload")

    p_sess_ins = sess_sub.add_parser(
        "model-insights",
        help="Read-only empirical success/failure/escalation telemetry per selector and capability level",
    )
    p_sess_ins.add_argument("--min-samples", type=int, default=3,
                            help="Minimum outcomes before emitting reclassification recommendations (default: 3)")
    p_sess_ins.add_argument("--failure-threshold", type=float, default=0.5,
                            help="Failure rate threshold (0.0-1.0) for downgrade proposals (default: 0.5)")
    p_sess_ins.add_argument("--runtime", default=None, help="Optional runtime whose registered menu enriches model_class")
    p_sess_ins.add_argument("--json", action="store_true", help="Output structured JSON telemetry report")

    p_conf = sub.add_parser("conformance", help="Vendor-agnostic conformance suite (C1-C6), objective grader, and parity report")
    conf_sub = p_conf.add_subparsers(dest="conformance_command", required=True)

    p_conf_init = conf_sub.add_parser("init-sandbox", help="Initialize a disposable conformance sandbox for scenario C1..C6")
    p_conf_init.add_argument("scenario_id", type=str.upper, choices=list(conformance_core.SCENARIO_IDS),
                             help="Conformance scenario ID: C1, C2, C3, C4, C5, or C6")
    p_conf_init.add_argument("--dir", default=None, help="Optional target directory for the sandbox")
    p_conf_init.add_argument("--stealth-profile", choices=["in-repo-untracked", "external-home"],
                             default="in-repo-untracked", help="Stealth storage profile for C4 (default: in-repo-untracked)")
    p_conf_init.add_argument("--json", action="store_true", help="Output structured JSON sandbox metadata")

    p_conf_grade = conf_sub.add_parser("grade", help="Objectively grade an executed conformance sandbox (C1..C6)")
    p_conf_grade.add_argument("sandbox_dir", help="Path to the conformance sandbox directory (or inner repo directory)")
    p_conf_grade.add_argument("--scenario", type=str.upper, choices=list(conformance_core.SCENARIO_IDS), default=None,
                              help="Override scenario ID (auto-detected from sandbox-meta.json when omitted)")
    p_conf_grade.add_argument("--runtime", default="generic", help="Runtime identifier recorded in the grade report")
    p_conf_grade.add_argument("--telemetry", action="append", default=[],
                              help="Optional transcript/runner telemetry file or directory (repeatable)")
    p_conf_grade.add_argument("--json", action="store_true", help="Output structured JSON grade report")

    p_conf_run = conf_sub.add_parser("run", help="Run conformance scenarios C1..C6 headlessly or in --dry-run mode")
    p_conf_run.add_argument("--runtime", required=True, help="Runtime identifier being evaluated")
    p_conf_run.add_argument("--scenarios", default=",".join(conformance_core.SCENARIO_IDS),
                            help="Comma-separated scenario IDs (default: C1,C2,C3,C4,C5,C6)")
    p_conf_run.add_argument("--driver-cmd", default=None,
                            help="Headless driver command template ({sandbox_dir}, {repo_dir}, {scenario_id}, {runtime}, {prompt})")
    p_conf_run.add_argument("--results-dir", default=None, help="Directory to persist per-scenario grade JSON files")
    p_conf_run.add_argument("--sandboxes-root", default=None, help="Optional root directory for generated sandboxes")
    p_conf_run.add_argument("--out", default=None, help="Optional path to write Markdown parity report")
    p_conf_run.add_argument("--timeout", type=int, default=300, help="Per-scenario driver timeout in seconds (default: 300)")
    p_conf_run.add_argument("--dry-run", action="store_true", help="Initialize sandboxes without running a driver or grading")
    p_conf_run.add_argument("--json", action="store_true", help="Output structured JSON run report")

    p_conf_rep = conf_sub.add_parser("report", help="Render a Markdown parity matrix from persisted conformance grade JSON files")
    p_conf_rep.add_argument("--results", default=None, help="Directory containing grade JSON files (default: <state_dir>/conformance)")
    p_conf_rep.add_argument("--out", default=None, help="Optional output path for Markdown conformance-report.md")
    p_conf_rep.add_argument("--title", default="Agent Harness Conformance & Parity Report", help="Report title")
    p_conf_rep.add_argument("--json", action="store_true", help="Output structured JSON report summary")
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
        "setup": cmd_setup,
        "workflow": cmd_workflow,
        "item": cmd_item,
        "guide": cmd_guide,
        "doctor": cmd_doctor,
        "storage": cmd_storage,
        "worktree": cmd_worktree,
        "deps": cmd_deps,
        "workspace": cmd_workspace,
        "ref": cmd_ref,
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
        "deliver": cmd_deliver,
        "sync": cmd_sync,
        "audit": cmd_audit,
        "guard-commit": cmd_guard_commit,
        "install-hooks": cmd_install_hooks,
        "migrate-tasks": cmd_migrate_tasks,
        "session-brief": cmd_session_brief,
        "session": cmd_session,
        "conformance": cmd_conformance,
        "exec": cmd_exec,
        "reserve-wave": cmd_reserve_wave,
        "run-task": cmd_run_task,
        "run-wave": cmd_run_wave,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
