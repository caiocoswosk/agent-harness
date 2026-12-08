"""Project bootstrapper for `agent-harness bootstrap` and `agent-harness install-runtime-hooks`.

Supports all 5 v2 storage profiles:
  - `in-repo-tracked`   — Full in-repo tracking (`.harness/`, `docs/`, `AGENTS.md`, `.githooks/`, CI).
  - `in-repo-hidden`    — Everything under `.harness/` (leaves `docs/` untouched).
  - `in-repo-untracked` — Local-only `.harness/` + `.worktrees/` excluded via `.git/info/exclude`
                          (zero files in `git status`, `.gitignore` and tracked `AGENTS.md`/`CLAUDE.md` untouched).
  - `external-docs`     — Lightweight `.harness/` in repo; docs & tasks in an external directory.
  - `external-home`     — Full stealth: 100% outside the repository (`$XDG_DATA_HOME/agent-harness/projects/<slug>`
                          or custom `--target-dir`), registered in `$XDG_CONFIG_HOME/agent-harness/projects.json`.

Also provides safe Git hook chaining (Husky / pre-commit / Lefthook / Overcommit / existing `.git/hooks/pre-commit`)
and idempotent global/project runtime hook installation for Claude Code and Antigravity.

Zero external dependencies — Python 3.10+ stdlib and Git only.
"""

from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
from typing import Any, Mapping

from agent_harness.core.glob_match import atomic_write_json, atomic_write_text
from agent_harness.core.layout import (
    ENFORCEMENT_MODES,
    STEALTH_PROFILES,
    STORAGE_PROFILES,
    UNTRACKED_DEFAULT_EXCLUDES,
    ProjectResolver,
    default_config_for_profile,
    ensure_git_info_exclude,
    git_common_dir_for,
    layout_from_config,
)

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent / "templates"

HOOK_MANAGED_START = "# >>> agent-harness guard-commit (managed) >>>"
HOOK_MANAGED_END = "# <<< agent-harness guard-commit <<<"

BASE_GUARDED_PATHS: list[str] = [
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
]

STACK_GUARDED_PRESETS: dict[str, list[str]] = {
    "generic": [
        "src/**",
        "scripts/**",
    ],
    "node": [
        "src/**",
        "scripts/**",
        "public/**",
        "e2e/**",
        "index.html",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "tsconfig*.json",
        "vite.config.*",
        "vitest*.config.*",
        "playwright.config.*",
        "next.config.*",
    ],
    "python": [
        "src/**",
        "tests/**",
        "scripts/**",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "uv.lock",
        "poetry.lock",
        "requirements*.txt",
    ],
    "go": [
        "cmd/**",
        "internal/**",
        "pkg/**",
        "scripts/**",
        "go.mod",
        "go.sum",
    ],
    "rust": [
        "src/**",
        "crates/**",
        "tests/**",
        "scripts/**",
        "Cargo.toml",
        "Cargo.lock",
    ],
}

DEFAULT_ORCHESTRATOR_PATHS: list[str] = [
    "docs/plans/**",
    "docs/tasks/**",
    ".harness/local.json",
]

GITIGNORE_ENTRIES: tuple[str, ...] = (
    ".worktrees/",
    ".harness/local.json",
)


def detect_stack_presets(root: pathlib.Path) -> list[str]:
    """Detect repository technology stacks from common manifest files."""
    detected: list[str] = []
    if (root / "package.json").is_file():
        detected.append("node")
    if (
        (root / "pyproject.toml").is_file()
        or (root / "setup.py").is_file()
        or (root / "requirements.txt").is_file()
    ):
        detected.append("python")
    if (root / "go.mod").is_file():
        detected.append("go")
    if (root / "Cargo.toml").is_file():
        detected.append("rust")
    return detected or ["generic"]


def build_guarded_paths(presets: list[str]) -> list[str]:
    """Combine stack presets and harness infrastructure guarded paths without duplicates."""
    seen: set[str] = set()
    result: list[str] = []
    for preset in presets:
        for pat in STACK_GUARDED_PRESETS.get(preset, STACK_GUARDED_PRESETS["generic"]):
            if pat not in seen:
                seen.add(pat)
                result.append(pat)
    for pat in BASE_GUARDED_PATHS:
        if pat not in seen:
            seen.add(pat)
            result.append(pat)
    return result


def _render_template(rel_path: str, variables: dict[str, str]) -> str:
    raw = (TEMPLATES_DIR / rel_path).read_text(encoding="utf-8")
    for key, value in variables.items():
        raw = raw.replace(f"{{{{{key}}}}}", value)
    return raw


def _git_head_short(root: pathlib.Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except OSError:
        pass
    return None


def _git_current_branch(root: pathlib.Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            branch = res.stdout.strip()
            if branch and branch != "HEAD":
                return branch
    except OSError:
        pass
    return None


def _git_config_get(root: pathlib.Path, key: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "config", "--get", key],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except OSError:
        pass
    return None


def _display_rel(target: pathlib.Path, root: pathlib.Path) -> str:
    try:
        return target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(target.resolve())


def _write_if_needed(
    target: pathlib.Path,
    content: str,
    *,
    force: bool,
    executable: bool = False,
    created: list[str],
    skipped: list[str],
    root: pathlib.Path,
) -> None:
    rel = _display_rel(target, root)
    if target.exists() and not force:
        skipped.append(rel)
        return
    atomic_write_text(target, content)
    if executable:
        target.chmod(target.stat().st_mode | 0o111)
    created.append(rel)


def _ensure_gitignore(root: pathlib.Path) -> list[str]:
    gi = root / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    existing_lines = {ln.strip() for ln in existing.splitlines()}
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in existing_lines]
    if not missing:
        return []
    parts = [existing.rstrip("\n")] if existing.strip() else []
    parts.append("\n# agent-harness runtime artifacts\n" + "\n".join(missing) + "\n")
    new_text = "\n".join(parts).lstrip("\n")
    atomic_write_text(gi, new_text)
    return missing


def parse_runtimes(raw: str) -> set[str]:
    cleaned = raw.strip().lower()
    if cleaned in ("", "all"):
        return {"claude", "antigravity"}
    if cleaned == "none":
        return set()
    aliases = {
        "claude": "claude",
        "claude_code": "claude",
        "claude-code": "claude",
        "antigravity": "antigravity",
        "agy": "antigravity",
    }
    out: set[str] = set()
    for token in cleaned.split(","):
        tok = token.strip()
        if not tok:
            continue
        if tok not in aliases:
            raise ValueError(f"Unsupported runtime adapter '{tok}'. Expected: all, none, claude, antigravity.")
        out.add(aliases[tok])
    return out


# ---------------------------------------------------------------------------
# Safe Pre-Commit Hook Installation & Chaining
# ---------------------------------------------------------------------------


def _render_guard_snippet(cli_cmd: str) -> str:
    return "\n".join(
        [
            HOOK_MANAGED_START,
            '_AH_TOP=$(git rev-parse --show-toplevel) || exit 1',
            f'if command -v {cli_cmd} >/dev/null 2>&1; then',
            f'  {cli_cmd} --root "$_AH_TOP" guard-commit --cwd "$_AH_TOP" || exit $?',
            'elif python3 -c "import agent_harness" >/dev/null 2>&1; then',
            '  python3 -m agent_harness --root "$_AH_TOP" guard-commit --cwd "$_AH_TOP" || exit $?',
            'elif [ "${HARNESS_ALLOW_DIRECT_COMMIT:-0}" = "1" ]; then',
            f'  echo "[agent-harness pre-commit] WARNING: \'{cli_cmd}\' not in PATH; bypassing via HARNESS_ALLOW_DIRECT_COMMIT=1." >&2',
            'else',
            f'  echo "[agent-harness pre-commit] ERROR: \'{cli_cmd}\' not found in PATH. Install agent-harness or set HARNESS_ALLOW_DIRECT_COMMIT=1." >&2',
            '  exit 1',
            'fi',
            HOOK_MANAGED_END,
        ]
    )


def _render_chained_hook_script(cli_cmd: str, *, backup_name: str | None = None) -> str:
    lines = ["#!/bin/sh"]
    if backup_name:
        lines.extend(
            [
                f"# Chained pre-commit hook: executes existing '{backup_name}' first, then agent-harness guard-commit.",
                '_AH_HOOK_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)',
                f'if [ -x "$_AH_HOOK_DIR/{backup_name}" ]; then',
                f'  "$_AH_HOOK_DIR/{backup_name}" "$@" || exit $?',
                "fi",
            ]
        )
    else:
        lines.append("# agent-harness commit guard (vendor-neutral, POSIX sh).")
    lines.append(_render_guard_snippet(cli_cmd))
    return "\n".join(lines) + "\n"


def _strip_managed_hook_block(text: str) -> tuple[str, bool]:
    lines = text.splitlines()
    out: list[str] = []
    in_block = False
    found = False
    for line in lines:
        stripped = line.strip()
        if stripped == HOOK_MANAGED_START:
            in_block = True
            found = True
            continue
        if in_block:
            if stripped == HOOK_MANAGED_END:
                in_block = False
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return ("\n".join(out) + "\n") if out else "", found


def _make_executable(path: pathlib.Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode | 0o111)


def _is_harness_managed_hook(path: pathlib.Path) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return HOOK_MANAGED_START in text or "guard-commit" in text


def install_git_pre_commit_hook(
    git_common_dir: pathlib.Path,
    cli_cmd: str,
    *,
    force: bool = False,
    respect_existing_hooks: bool = True,
) -> dict[str, Any]:
    """Install or safely chain agent-harness pre-commit guard inside `<git-common-dir>/hooks/pre-commit`."""
    hooks_dir = git_common_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    backup_name = "pre-commit.pre-harness"
    backup_path = hooks_dir / backup_name

    if not hook_path.exists():
        atomic_write_text(hook_path, _render_chained_hook_script(cli_cmd))
        _make_executable(hook_path)
        return {
            "configured": True,
            "strategy": "git_hooks",
            "chained": False,
            "hook_path": str(hook_path),
            "backup_path": None,
        }

    existing_text = hook_path.read_text(encoding="utf-8", errors="ignore")
    already_managed = HOOK_MANAGED_START in existing_text or "guard-commit" in existing_text

    if already_managed:
        if force:
            has_backup = backup_path.is_file()
            atomic_write_text(
                hook_path,
                _render_chained_hook_script(cli_cmd, backup_name=backup_name if has_backup else None),
            )
            _make_executable(hook_path)
        elif not os.access(hook_path, os.X_OK):
            _make_executable(hook_path)
        return {
            "configured": True,
            "strategy": "git_hooks_chained" if backup_path.is_file() else "git_hooks",
            "chained": backup_path.is_file(),
            "hook_path": str(hook_path),
            "backup_path": str(backup_path) if backup_path.is_file() else None,
        }

    if not respect_existing_hooks:
        atomic_write_text(hook_path, _render_chained_hook_script(cli_cmd))
        _make_executable(hook_path)
        return {
            "configured": True,
            "strategy": "git_hooks_overwritten",
            "chained": False,
            "hook_path": str(hook_path),
            "backup_path": None,
        }

    # Safely chain existing non-harness pre-commit hook via backup + POSIX wrapper
    if not backup_path.exists():
        atomic_write_text(backup_path, existing_text)
        _make_executable(backup_path)
    atomic_write_text(hook_path, _render_chained_hook_script(cli_cmd, backup_name=backup_name))
    _make_executable(hook_path)
    return {
        "configured": True,
        "strategy": "git_hooks_chained",
        "chained": True,
        "hook_path": str(hook_path),
        "backup_path": str(backup_path),
    }


def _chain_existing_husky_hook(husky_pre_commit: pathlib.Path, cli_cmd: str, *, force: bool = False) -> bool:
    """Append the managed guard-commit block to an existing `.husky/pre-commit` idempotently."""
    existing = husky_pre_commit.read_text(encoding="utf-8")
    if HOOK_MANAGED_START in existing or "guard-commit" in existing:
        if not force:
            return False
        base, _ = _strip_managed_hook_block(existing)
    else:
        base = existing.rstrip("\n") + "\n" if existing.strip() else "#!/bin/sh\n"
    snippet = _render_guard_snippet(cli_cmd)
    new_text = base.rstrip("\n") + "\n\n" + snippet + "\n"
    atomic_write_text(husky_pre_commit, new_text)
    _make_executable(husky_pre_commit)
    return True


def _detect_external_hook_managers(root: pathlib.Path, git_common_dir: pathlib.Path | None) -> dict[str, Any]:
    core_hooks_path = _git_config_get(root, "core.hooksPath") if git_common_dir is not None else None
    husky = (root / ".husky").is_dir()
    pre_commit = (root / ".pre-commit-config.yaml").is_file() or (root / ".pre-commit-config.yml").is_file()
    lefthook = any(
        (root / name).is_file()
        for name in ("lefthook.yml", ".lefthook.yml", "lefthook.yaml", ".lefthook.yaml")
    )
    overcommit = (root / ".overcommit.yml").is_file()
    git_pre_commit_path = (git_common_dir / "hooks" / "pre-commit") if git_common_dir is not None else None
    git_pre_commit_external = bool(
        git_pre_commit_path is not None
        and git_pre_commit_path.is_file()
        and not _is_harness_managed_hook(git_pre_commit_path)
    )

    managers: list[str] = []
    if husky:
        managers.append("husky")
    if pre_commit:
        managers.append("pre-commit")
    if lefthook:
        managers.append("lefthook")
    if overcommit:
        managers.append("overcommit")
    if git_pre_commit_external:
        managers.append("git-pre-commit")
    if core_hooks_path and core_hooks_path != ".githooks":
        managers.append(f"core.hooksPath={core_hooks_path}")

    return {
        "core_hooks_path": core_hooks_path,
        "husky": husky,
        "pre_commit": pre_commit,
        "lefthook": lefthook,
        "overcommit": overcommit,
        "git_pre_commit_external": git_pre_commit_external,
        "managers": managers,
    }


def _configure_git_hooks(
    root: pathlib.Path,
    *,
    cli_cmd: str,
    is_stealth: bool,
    force: bool,
    respect_existing_hooks: bool,
) -> dict[str, Any]:
    common = git_common_dir_for(root)
    if common is None:
        return {
            "configured": False,
            "strategy": "no_git_repo",
            "detected_managers": [],
            "hook_path": None,
            "warning": None,
        }

    detected = _detect_external_hook_managers(root, common)
    core_hooks_path = detected["core_hooks_path"]
    managers: list[str] = list(detected["managers"])

    # Stealth profiles NEVER touch core.hooksPath or tracked files (e.g. .husky/pre-commit).
    if is_stealth:
        if core_hooks_path and respect_existing_hooks:
            return {
                "configured": False,
                "strategy": "preserved_core_hooks_path",
                "detected_managers": managers,
                "hook_path": None,
                "warning": (
                    f"Existing core.hooksPath='{core_hooks_path}' preserved in stealth mode; "
                    f"chain '{cli_cmd} guard-commit' manually if desired."
                ),
            }
        res = install_git_pre_commit_hook(
            common,
            cli_cmd,
            force=force,
            respect_existing_hooks=respect_existing_hooks,
        )
        return {
            "configured": res["configured"],
            "strategy": res["strategy"],
            "detected_managers": managers,
            "hook_path": res["hook_path"],
            "backup_path": res.get("backup_path"),
            "warning": None,
        }

    # Non-stealth profiles with respect_existing_hooks=True
    if respect_existing_hooks and managers:
        if detected["husky"] and (root / ".husky" / "pre-commit").is_file():
            _chain_existing_husky_hook(root / ".husky" / "pre-commit", cli_cmd, force=force)
            return {
                "configured": True,
                "strategy": "husky_chained",
                "detected_managers": managers,
                "hook_path": str((root / ".husky" / "pre-commit").resolve()),
                "warning": None,
            }
        if core_hooks_path and core_hooks_path != ".githooks":
            return {
                "configured": False,
                "strategy": "preserved_core_hooks_path",
                "detected_managers": managers,
                "hook_path": None,
                "warning": (
                    f"Preserved existing core.hooksPath='{core_hooks_path}'; "
                    f"chain '{cli_cmd} guard-commit' in your existing pre-commit hook or re-run with --overwrite-hooks."
                ),
            }
        if detected["husky"]:
            return {
                "configured": False,
                "strategy": "preserved_existing_hooks",
                "detected_managers": managers,
                "hook_path": None,
                "warning": (
                    "Husky (.husky/) detected without .husky/pre-commit; "
                    f"preserved hooks without setting core.hooksPath. Add '{cli_cmd} guard-commit' to Husky."
                ),
            }
        # pre-commit / lefthook / overcommit / existing .git/hooks/pre-commit with unset core.hooksPath:
        # Chain inside .git/hooks/pre-commit without setting core.hooksPath='.githooks'!
        res = install_git_pre_commit_hook(
            common,
            cli_cmd,
            force=force,
            respect_existing_hooks=True,
        )
        return {
            "configured": res["configured"],
            "strategy": res["strategy"],
            "detected_managers": managers,
            "hook_path": res["hook_path"],
            "backup_path": res.get("backup_path"),
            "warning": None,
        }

    # Default non-stealth behavior (or --overwrite-hooks): point core.hooksPath at .githooks
    res_cfg = subprocess.run(
        ["git", "config", "core.hooksPath", ".githooks"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    return {
        "configured": res_cfg.returncode == 0,
        "strategy": "core_hooks_path",
        "detected_managers": managers,
        "hook_path": str((root / ".githooks" / "pre-commit").resolve()),
        "warning": None,
    }


# ---------------------------------------------------------------------------
# Global / Project Runtime Hooks Installer (`install-runtime-hooks`)
# ---------------------------------------------------------------------------


def _claude_event_has_command(entries: list[Any], needle: str) -> bool:
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        hooks = item.get("hooks")
        if isinstance(hooks, list):
            for h in hooks:
                if isinstance(h, Mapping) and needle in str(h.get("command", "")):
                    return True
        if needle in str(item.get("command", "")):
            return True
    return False


def _merge_claude_settings(
    target: pathlib.Path,
    cli_cmd: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    existed = target.is_file()
    if existed:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON in {target}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{target} must contain a JSON object")
    else:
        data = {}

    hooks_obj = data.get("hooks")
    if hooks_obj is None:
        hooks_obj = {}
        data["hooks"] = hooks_obj
    elif not isinstance(hooks_obj, dict):
        raise ValueError(f"{target}: 'hooks' must be a JSON object")

    desired = [
        (
            "SessionStart",
            "hook claude-session-start",
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{cli_cmd} hook claude-session-start",
                        "timeout": 10,
                    }
                ],
            },
        ),
        (
            "SubagentStop",
            "hook claude-subagent-stop",
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{cli_cmd} hook claude-subagent-stop",
                        "timeout": 10,
                    }
                ],
            },
        ),
    ]

    changed = False
    added_events: list[str] = []
    for event_name, needle, entry in desired:
        existing_list = hooks_obj.get(event_name)
        if existing_list is None:
            existing_list = []
            hooks_obj[event_name] = existing_list
        elif not isinstance(existing_list, list):
            raise ValueError(f"{target}: 'hooks.{event_name}' must be a JSON list")
        if not _claude_event_has_command(existing_list, needle):
            existing_list.append(entry)
            added_events.append(event_name)
            changed = True

    if changed and not dry_run:
        atomic_write_json(target, data)

    if not changed:
        status = "unchanged"
    elif dry_run:
        status = "would_update" if existed else "would_create"
    else:
        status = "updated" if existed else "created"

    return {
        "runtime": "claude",
        "path": str(target),
        "status": status,
        "changed": changed,
        "added_events": added_events,
    }


def _merge_antigravity_hooks(
    target: pathlib.Path,
    cli_cmd: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    existed = target.is_file()
    if existed:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON in {target}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{target} must contain a JSON object")
    else:
        data = {}

    desired_cmd = f"{cli_cmd} hook session-start"
    existing_block = data.get("agent-harness-status")
    already_installed = False
    if isinstance(existing_block, Mapping):
        ss = existing_block.get("SessionStart")
        if isinstance(ss, list):
            already_installed = any(
                isinstance(item, Mapping) and "hook session-start" in str(item.get("command", ""))
                for item in ss
            )

    changed = False
    if not already_installed:
        if isinstance(existing_block, dict):
            existing_block.setdefault("enabled", True)
            ss_list = existing_block.get("SessionStart")
            if not isinstance(ss_list, list):
                ss_list = []
                existing_block["SessionStart"] = ss_list
            ss_list.append({"type": "command", "command": desired_cmd, "timeout": 10})
        else:
            data["agent-harness-status"] = {
                "enabled": True,
                "SessionStart": [
                    {
                        "type": "command",
                        "command": desired_cmd,
                        "timeout": 10,
                    }
                ],
            }
        changed = True

    if changed and not dry_run:
        atomic_write_json(target, data)

    if not changed:
        status = "unchanged"
    elif dry_run:
        status = "would_update" if existed else "would_create"
    else:
        status = "updated" if existed else "created"

    return {
        "runtime": "antigravity",
        "path": str(target),
        "status": status,
        "changed": changed,
        "added_events": ["SessionStart"] if changed else [],
    }


def install_runtime_hooks(
    *,
    global_install: bool = False,
    root: pathlib.Path | str | None = None,
    runtimes: str = "all",
    claude_dir: pathlib.Path | str | None = None,
    antigravity_dir: pathlib.Path | str | None = None,
    cli_cmd: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Idempotently merge agent-harness `SessionStart` hooks into Claude Code (`settings.json`)
    and Antigravity (`hooks.json`) configs without overwriting existing user hooks.
    """
    runtime_set = parse_runtimes(runtimes)
    resolved_cli = (cli_cmd or os.environ.get("HARNESS_CLI_CMD", "agent-harness")).strip() or "agent-harness"
    project_root = pathlib.Path(root).expanduser().resolve() if root is not None else pathlib.Path.cwd().resolve()

    targets: list[dict[str, Any]] = []

    if "claude" in runtime_set:
        if claude_dir is not None:
            c_target = pathlib.Path(claude_dir).expanduser().resolve() / "settings.json"
        elif global_install:
            c_target = (pathlib.Path.home() / ".claude" / "settings.json").resolve()
        else:
            c_target = project_root / ".claude" / "settings.json"
        targets.append(_merge_claude_settings(c_target, resolved_cli, dry_run=dry_run))

    if "antigravity" in runtime_set:
        if antigravity_dir is not None:
            a_target = pathlib.Path(antigravity_dir).expanduser().resolve() / "hooks.json"
        elif global_install:
            custom_app_data = (
                os.environ.get("HARNESS_APP_DATA_DIR") or os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ""
            ).strip()
            if custom_app_data:
                a_target = pathlib.Path(custom_app_data).expanduser().resolve() / "hooks.json"
            else:
                a_target = (pathlib.Path.home() / ".gemini" / "antigravity" / "hooks.json").resolve()
        else:
            a_target = project_root / ".agents" / "hooks.json"
        targets.append(_merge_antigravity_hooks(a_target, resolved_cli, dry_run=dry_run))

    return {
        "installed": not dry_run,
        "dry_run": dry_run,
        "scope": "global" if global_install else "project",
        "runtimes": sorted(runtime_set),
        "targets": targets,
    }


# ---------------------------------------------------------------------------
# Project Bootstrapper (5 Storage Profiles)
# ---------------------------------------------------------------------------


def _orchestrator_paths_for_profile(profile: str) -> list[str]:
    if profile == "in-repo-hidden":
        return [
            ".harness/docs/**",
            ".harness/tasks/**",
            ".harness/local.json",
        ]
    return list(DEFAULT_ORCHESTRATOR_PATHS)


def bootstrap_project(
    root: pathlib.Path,
    *,
    preset: str = "auto",
    runtimes: str = "all",
    protected_branch: str | None = None,
    project_name: str | None = None,
    cli_cmd: str | None = None,
    github_repo: str | None = None,
    harness_ref: str = "v1",
    force: bool = False,
    install_hooks: bool = True,
    with_ci: bool = True,
    commit: bool = False,
    baseline_tag: str = "harness-baseline",
    profile: str = "in-repo-tracked",
    target_dir: pathlib.Path | str | None = None,
    docs_dir: pathlib.Path | str | None = None,
    enforcement: str = "strict",
    respect_existing_hooks: bool = True,
    xdg_config_home: pathlib.Path | str | None = None,
    xdg_data_home: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Scaffold agent-harness files into `root` (or external home) idempotently for any of the 5 storage profiles."""
    if profile not in STORAGE_PROFILES:
        raise ValueError(f"Unsupported storage profile '{profile}'. Expected one of: {', '.join(STORAGE_PROFILES)}.")
    if enforcement not in ENFORCEMENT_MODES:
        raise ValueError(f"Unsupported enforcement mode '{enforcement}'. Expected one of: {', '.join(ENFORCEMENT_MODES)}.")

    is_stealth = profile in STEALTH_PROFILES
    if is_stealth and commit:
        raise ValueError(f"Cannot use --commit with stealth profile '{profile}' (zero-footprint mode never commits harness files).")

    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)

    resolved_cli = (cli_cmd or os.environ.get("HARNESS_CLI_CMD", "agent-harness")).strip() or "agent-harness"
    resolved_name = (project_name or root.name).strip() or "project"
    resolved_branch = (protected_branch or _git_current_branch(root) or "main").strip()
    runtime_set = parse_runtimes(runtimes)

    if preset == "auto":
        presets = detect_stack_presets(root)
    else:
        presets = [p.strip().lower() for p in preset.split(",") if p.strip()]
        for p in presets:
            if p not in STACK_GUARDED_PRESETS:
                raise ValueError(
                    f"Unknown preset '{p}'. Valid presets: auto, {', '.join(sorted(STACK_GUARDED_PRESETS))}."
                )

    guarded_paths = build_guarded_paths(presets)
    audit_since = baseline_tag if commit else _git_head_short(root)

    cfg_doc = default_config_for_profile(
        root,
        profile,
        project_name=resolved_name,
        target_dir=target_dir,
        docs_dir=docs_dir,
        protected_branch=resolved_branch,
        enforcement=enforcement,
        audit_since=audit_since,
        guarded_paths=guarded_paths,
        respect_existing_hooks=respect_existing_hooks,
        xdg_data_home=xdg_data_home,
    )
    layout = layout_from_config(root, cfg_doc, xdg_data_home=xdg_data_home)

    created: list[str] = []
    skipped: list[str] = []

    variables = {
        "PROJECT_NAME": resolved_name,
        "CLI_CMD": resolved_cli,
        "PROTECTED_BRANCH": resolved_branch,
        "HARNESS_REF": harness_ref,
        "GITHUB_REPO": (github_repo or "caiocoswosk/agent-harness").strip(),
    }

    # 1. Canonical config.json v2 (in layout.harness_home)
    cfg_rel = _display_rel(layout.config_path, root)
    if layout.config_path.exists() and not force:
        skipped.append(cfg_rel)
    else:
        atomic_write_json(layout.config_path, cfg_doc)
        created.append(cfg_rel)

    # 2. Governance config (in layout.harness_home)
    gov_path = layout.governance_path
    gov_rel = _display_rel(gov_path, root)
    if gov_path.exists() and not force:
        skipped.append(gov_rel)
    else:
        gov_doc = {
            "protected_branch": resolved_branch,
            "enforcement": enforcement,
            "audit_since": audit_since,
            "guarded_paths": guarded_paths,
            "orchestrator_paths": _orchestrator_paths_for_profile(profile),
            "exemptions": [],
            "require_trailers": True,
        }
        atomic_write_json(gov_path, gov_doc)
        created.append(gov_rel)

    # 3. Task & plan directories
    layout.tasks_dir.mkdir(parents=True, exist_ok=True)
    plans_dir = layout.docs_dir / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)

    added_gitignore: list[str] = []
    exclude_updated = False
    xdg_registered = False

    if is_stealth:
        # STEALTH RULES:
        # - NEVER create or edit AGENTS.md, CLAUDE.md, .claude/, .agents/, .githooks/, .github/, or .gitignore!
        # - in-repo-untracked uses .git/info/exclude; external-home keeps 100% outside repo_root.
        layout.state_dir.mkdir(parents=True, exist_ok=True)
        if profile == "external-home":
            layout.worktrees_dir.mkdir(parents=True, exist_ok=True)
        if profile == "in-repo-untracked" and git_common_dir_for(root) is not None:
            ensure_git_info_exclude(root, UNTRACKED_DEFAULT_EXCLUDES)
            exclude_updated = True
        resolver = ProjectResolver(xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home)
        resolver.register_project(
            root,
            harness_home=layout.harness_home,
            profile=profile,
            project_name=resolved_name,
            config_path=layout.config_path,
        )
        xdg_registered = True
    else:
        # Non-stealth profiles: scaffold in-repo templates, docs markers, adapters, CI, and .gitignore.
        if profile in ("in-repo-tracked", "in-repo-hidden"):
            for keep_target in (layout.tasks_dir / ".gitkeep", plans_dir / ".gitkeep"):
                _write_if_needed(keep_target, "", force=force, created=created, skipped=skipped, root=root)

        # Vendor-neutral AGENTS.md
        _write_if_needed(
            root / "AGENTS.md",
            _render_template("AGENTS.md.tmpl", variables),
            force=force,
            created=created,
            skipped=skipped,
            root=root,
        )

        # Pre-commit hook template in .githooks/pre-commit
        _write_if_needed(
            root / ".githooks" / "pre-commit",
            _render_template("githooks/pre-commit.tmpl", variables),
            force=force,
            executable=True,
            created=created,
            skipped=skipped,
            root=root,
        )

        # Claude Code adapters
        if "claude" in runtime_set:
            claude_files = [
                ("CLAUDE.md", "CLAUDE.md.tmpl"),
                (".claude/settings.json", "claude/settings.json.tmpl"),
                (".claude/agents/implementer.md", "claude/agents/implementer.md.tmpl"),
                (".claude/agents/verifier.md", "claude/agents/verifier.md.tmpl"),
                (".claude/commands/intake.md", "claude/commands/intake.md.tmpl"),
                (".claude/commands/orchestrate.md", "claude/commands/orchestrate.md.tmpl"),
                (".claude/commands/status.md", "claude/commands/status.md.tmpl"),
            ]
            for dst_rel, tmpl_rel in claude_files:
                _write_if_needed(
                    root / dst_rel,
                    _render_template(tmpl_rel, variables),
                    force=force,
                    created=created,
                    skipped=skipped,
                    root=root,
                )

        # Antigravity adapters
        if "antigravity" in runtime_set:
            agy_files = [
                (".agents/hooks.json", "antigravity/hooks.json.tmpl"),
                (".agents/skills/harness-orchestrator/SKILL.md", "antigravity/skills/harness-orchestrator/SKILL.md.tmpl"),
                (".agents/skills/harness-worker/SKILL.md", "antigravity/skills/harness-worker/SKILL.md.tmpl"),
            ]
            for dst_rel, tmpl_rel in agy_files:
                _write_if_needed(
                    root / dst_rel,
                    _render_template(tmpl_rel, variables),
                    force=force,
                    created=created,
                    skipped=skipped,
                    root=root,
                )

        # GitHub Actions governance workflow
        if with_ci:
            wf_tmpl = (
                "github/harness-governance-reusable.yml.tmpl"
                if github_repo
                else "github/harness-governance.yml.tmpl"
            )
            _write_if_needed(
                root / ".github" / "workflows" / "harness-governance.yml",
                _render_template(wf_tmpl, variables),
                force=force,
                created=created,
                skipped=skipped,
                root=root,
            )

        # .gitignore hygiene
        added_gitignore = _ensure_gitignore(root)

    # Configure Git pre-commit hook (with safe chaining and stealth rules)
    hook_info: dict[str, Any] = {
        "configured": False,
        "strategy": "skipped",
        "detected_managers": [],
        "hook_path": None,
        "warning": None,
    }
    if install_hooks and git_common_dir_for(root) is not None:
        hook_info = _configure_git_hooks(
            root,
            cli_cmd=resolved_cli,
            is_stealth=is_stealth,
            force=force,
            respect_existing_hooks=respect_existing_hooks,
        )

    hooks_configured = bool(hook_info["configured"])
    baseline_commit: str | None = None

    # Optional one-shot bootstrap commit + baseline tag (non-stealth only)
    if commit and git_common_dir_for(root) is not None:
        paths_to_stage = [p for p in created if not pathlib.Path(p).is_absolute()]
        if added_gitignore and ".gitignore" not in paths_to_stage:
            paths_to_stage.append(".gitignore")
        if paths_to_stage:
            subprocess.run(["git", "add", "--", *paths_to_stage], cwd=str(root), capture_output=True, text=True, check=True)
            bin_dir = str(pathlib.Path(sys.executable).resolve().parent)
            path_env = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}".rstrip(os.pathsep)
            commit_env = {**os.environ, "PATH": path_env, "HARNESS_ALLOW_DIRECT_COMMIT": "1"}
            res_c = subprocess.run(
                ["git", "commit", "-q", "-m", "chore(harness): bootstrap agent-harness"],
                cwd=str(root),
                capture_output=True,
                text=True,
                env=commit_env,
            )
            if res_c.returncode != 0:
                raise RuntimeError(f"bootstrap commit failed: {res_c.stderr.strip() or res_c.stdout.strip()}")
            res_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=True,
            )
            baseline_commit = res_sha.stdout.strip()
            subprocess.run(
                ["git", "tag", "-f", baseline_tag, baseline_commit],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=True,
            )

    result: dict[str, Any] = {
        "bootstrapped": True,
        "root": str(root),
        "project_name": resolved_name,
        "protected_branch": resolved_branch,
        "profile": profile,
        "enforcement": enforcement,
        "presets": presets,
        "runtimes": sorted(runtime_set),
        "created": created,
        "skipped": skipped,
        "gitignore_added": added_gitignore,
        "git_info_exclude_updated": exclude_updated,
        "xdg_registered": xdg_registered,
        "hooks_configured": hooks_configured,
        "hook_strategy": hook_info["strategy"],
        "detected_hook_managers": hook_info["detected_managers"],
        "baseline_tag": baseline_tag if baseline_commit else None,
        "baseline_commit": baseline_commit,
        "layout": layout.to_dict(),
    }
    if hook_info.get("warning"):
        result["hook_warning"] = hook_info["warning"]
    if is_stealth:
        result["next_steps"] = [
            f"Run `{resolved_cli} install-runtime-hooks --global` once to enable automatic stealth session discovery in Claude Code and Antigravity."
        ]
    return result


__all__ = [
    "BASE_GUARDED_PATHS",
    "DEFAULT_ORCHESTRATOR_PATHS",
    "HOOK_MANAGED_END",
    "HOOK_MANAGED_START",
    "STACK_GUARDED_PRESETS",
    "TEMPLATES_DIR",
    "bootstrap_project",
    "build_guarded_paths",
    "detect_stack_presets",
    "install_git_pre_commit_hook",
    "install_runtime_hooks",
    "parse_runtimes",
]
