"""Shared helper for session-start hooks: run the harness audit and build warning lines. Never raises."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

CLI_CMD = os.environ.get("HARNESS_CLI_CMD", "agent-harness").strip() or "agent-harness"

INTAKE_REMINDER = (
    f"[Agent Harness] Every new request -> `{CLI_CMD} add-task ...` before any work; "
    f"run `{CLI_CMD} protocol` for the full specification."
)


def find_workspace_root(candidates: list[pathlib.Path] | None = None) -> pathlib.Path | None:
    """Resolve the nearest harness-enabled repository root from candidate paths or cwd."""
    search: list[pathlib.Path] = []
    for base in candidates or []:
        resolved = base.resolve()
        search.extend([resolved, *resolved.parents])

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
            top = pathlib.Path(res.stdout.strip()).resolve()
            search.append(top)
    except OSError:
        pass
    search.extend([cwd, *cwd.parents])

    seen: set[pathlib.Path] = set()
    for candidate in search:
        if candidate in seen:
            continue
        seen.add(candidate)
        if (
            (candidate / ".harness" / "governance.json").is_file()
            or (candidate / ".harness" / "tasks.json").is_file()
            or (candidate / "docs" / "tasks").is_dir()
        ):
            return candidate
    return None


def audit_lines(root: pathlib.Path, timeout: float = 8.0) -> list[str]:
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
            lines.append(
                f"[Agent Harness] WARNING: audit found {count} unmapped work item(s) ({', '.join(kinds)}); "
                f"run `{CLI_CMD} audit` and register them retroactively."
            )
    except Exception:
        pass
    lines.append(INTAKE_REMINDER)
    return lines
