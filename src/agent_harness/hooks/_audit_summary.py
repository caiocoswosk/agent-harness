"""Shared helper for session-start hooks: resolve projects via ProjectResolver, run audit, build warning lines. Never raises."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from typing import Any

from agent_harness.core.layout import ProjectLayout, ProjectResolver, git_common_dir_for

CLI_CMD = os.environ.get("HARNESS_CLI_CMD", "agent-harness").strip() or "agent-harness"

INTAKE_REMINDER = (
    f"[Agent Harness] Every new request -> `{CLI_CMD} add-task ...` before any work; "
    f"run `{CLI_CMD} protocol` for the full specification."
)


def _existing_dir(path: pathlib.Path) -> pathlib.Path | None:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return None
    if resolved.is_file():
        resolved = resolved.parent
    return resolved if resolved.is_dir() else None


def find_workspace_layout(candidates: list[pathlib.Path] | None = None) -> ProjectLayout | None:
    """Resolve the active `ProjectLayout` via `ProjectResolver` (supports all 5 profiles & XDG stealth)."""
    raw_bases: list[pathlib.Path] = []
    for base in candidates or []:
        d = _existing_dir(base)
        if d is not None:
            raw_bases.append(d)

    cwd = _existing_dir(pathlib.Path.cwd())
    if cwd is not None:
        raw_bases.append(cwd)

    resolver = ProjectResolver()
    seen_bases: set[pathlib.Path] = set()
    for base in raw_bases:
        if base in seen_bases:
            continue
        seen_bases.add(base)
        try:
            in_git = git_common_dir_for(base) is not None
            layout = resolver.resolve(base)
            if layout is not None:
                return layout
            if in_git:
                # Inside an unregistered Git repository: do not leak into unrelated parent repos.
                continue
            # Non-Git directory: walk parents for legacy/local harness markers.
            for parent in base.parents:
                if git_common_dir_for(parent) is not None:
                    break
                if (
                    (parent / ".harness" / "config.json").is_file()
                    or (parent / ".harness" / "governance.json").is_file()
                    or (parent / ".harness" / "tasks.json").is_file()
                    or (parent / "docs" / "tasks").is_dir()
                ):
                    parent_layout = resolver.resolve(parent)
                    if parent_layout is not None:
                        return parent_layout
        except Exception:
            continue
    return None


def find_workspace_root(candidates: list[pathlib.Path] | None = None) -> pathlib.Path | None:
    """Resolve the nearest harness-enabled repository root from candidate paths or cwd."""
    layout = find_workspace_layout(candidates)
    return layout.repo_root if layout is not None else None


def read_hook_stdin_payload() -> dict[str, Any]:
    """Read optional JSON payload from stdin without blocking when connected to a TTY."""
    try:
        if sys.stdin.isatty():
            return {}
        raw = sys.stdin.read().strip()
        if not raw:
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def stealth_guidance_line(layout: ProjectLayout | None) -> str | None:
    """Build an additive guidance line for stealth profiles alongside existing repo agent docs."""
    if layout is None or not layout.is_stealth:
        return None
    existing_docs = [
        name for name in ("AGENTS.md", "CLAUDE.md") if (layout.repo_root / name).is_file()
    ]
    coexist = (
        f" Additive to existing repo {', '.join(existing_docs)}; NEVER modify tracked team agent docs or .gitignore."
        if existing_docs
        else " Zero-footprint mode: NEVER create tracked harness files or edit .gitignore."
    )
    return (
        f"[Agent Harness] Stealth profile '{layout.profile}' active "
        f"(harness_home={layout.harness_home}, trailers={layout.trailers}, lease_sync={layout.lease_sync}).{coexist}"
    )


def audit_lines(
    root: pathlib.Path,
    timeout: float = 8.0,
    *,
    layout: ProjectLayout | None = None,
) -> list[str]:
    lines: list[str] = []
    try:
        res = subprocess.run(
            [sys.executable, "-m", "agent_harness", "--root", str(root), "audit", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        data = json.loads(res.stdout or "{}")
        count = int(data.get("findings_count", 0))
        if count:
            kinds = sorted({f.get("type", "?") for f in data.get("findings", [])})
            enforcement = data.get("enforcement") or (layout.enforcement if layout is not None else "strict")
            prefix = "ADVISORY" if enforcement == "advisory" else "WARNING"
            lines.append(
                f"[Agent Harness] {prefix}: audit found {count} unmapped work item(s) ({', '.join(kinds)}); "
                f"run `{CLI_CMD} audit` and register them retroactively."
            )
    except Exception:
        pass
    stealth_line = stealth_guidance_line(layout)
    if stealth_line:
        lines.append(stealth_line)
    lines.append(INTAKE_REMINDER)
    return lines
