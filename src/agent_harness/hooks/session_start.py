#!/usr/bin/env python3
"""Antigravity SessionStart hook adapter (`agent-harness hook session-start`)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

from agent_harness.hooks._audit_summary import audit_lines, find_workspace_root


def main(root_override: pathlib.Path | None = None) -> int:
    raw = "" if sys.stdin.isatty() else sys.stdin.read().strip()
    try:
        payload = json.loads(raw) if raw else {}
    except Exception:
        payload = {}

    candidates: list[pathlib.Path] = []
    if root_override is not None:
        candidates.append(root_override)
    if payload.get("cwd"):
        candidates.append(pathlib.Path(payload["cwd"]))
    for wp in payload.get("workspacePaths") or []:
        candidates.append(pathlib.Path(wp))

    root = find_workspace_root(candidates)
    if root is None:
        print(json.dumps({}))
        return 0
    try:
        res = subprocess.run(
            [sys.executable, "-m", "agent_harness", "--root", str(root), "session-brief", "--runtime", "antigravity"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        msg = " ".join(res.stdout.split()) or "[Agent Harness] no snapshot available."
        msg += " Principal agent MUST act strictly as orchestrator."
        msg = " ".join([msg, *audit_lines(root)])
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}))
    except Exception:
        print(json.dumps({}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
