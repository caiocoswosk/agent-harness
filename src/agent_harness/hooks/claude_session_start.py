#!/usr/bin/env python3
"""Claude Code SessionStart hook adapter (`agent-harness hook claude-session-start`)."""

from __future__ import annotations

import pathlib
import subprocess
import sys

from agent_harness.hooks._audit_summary import audit_lines, find_workspace_root


def main(root_override: pathlib.Path | None = None) -> int:
    candidates = [root_override] if root_override is not None else []
    root = find_workspace_root(candidates)
    if root is None:
        return 0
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
    for line in audit_lines(root):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
