#!/usr/bin/env python3
"""Claude Code SessionStart hook adapter (`agent-harness hook claude-session-start`)."""

from __future__ import annotations

import pathlib
import subprocess
import sys

from agent_harness.hooks._audit_summary import (
    audit_lines,
    find_workspace_layout,
    read_hook_stdin_payload,
)


def main(root_override: pathlib.Path | None = None) -> int:
    payload = read_hook_stdin_payload()
    candidates: list[pathlib.Path] = []
    if root_override is not None:
        candidates.append(root_override)
    if payload.get("cwd"):
        candidates.append(pathlib.Path(payload["cwd"]))
    layout = find_workspace_layout(candidates)
    if layout is None:
        return 0
    root = layout.repo_root
    try:
        res = subprocess.run(
            [sys.executable, "-m", "agent_harness", "--root", str(root), "session-brief", "--runtime", "claude_code"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.stdout.strip():
            print(res.stdout.strip())
    except Exception:
        pass
    for line in audit_lines(root, layout=layout):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
