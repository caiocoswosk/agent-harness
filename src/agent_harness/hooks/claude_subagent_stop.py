#!/usr/bin/env python3
"""Claude Code SubagentStop verification reminder hook (`agent-harness hook claude-subagent-stop`)."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys

from agent_harness.hooks._audit_summary import (
    CLI_CMD,
    find_workspace_layout,
    read_hook_stdin_payload,
)


def resolve_state_path(root: pathlib.Path) -> pathlib.Path:
    """Mirror cli.state_dir(): $HARNESS_STATE_DIR -> ProjectLayout state_dir -> <git-common-dir>/harness -> legacy."""
    override = os.environ.get("HARNESS_STATE_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser() / "state.json"
    layout = find_workspace_layout([root])
    if layout is not None:
        candidate = layout.state_dir / "state.json"
        if candidate.exists():
            return candidate
    try:
        res = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(root), capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            common = pathlib.Path(res.stdout.strip())
            common = common if common.is_absolute() else (root / common).resolve()
            candidate = common / "harness" / "state.json"
            if candidate.exists():
                return candidate
    except OSError:
        pass
    return root / ".harness" / "state.json"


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
    state_path = resolve_state_path(root)
    if not state_path.exists():
        return 0
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        now = dt.datetime.now(dt.timezone.utc)
        stale = []
        active = []
        for tid, ts in state.get("tasks", {}).items():
            if ts.get("status") == "in_progress" and ts.get("lease"):
                active.append(tid)
                exp_raw = ts["lease"].get("expires_at")
                if exp_raw:
                    exp = dt.datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                    if now > exp:
                        stale.append(tid)
        if stale:
            print(
                f"[Agent Harness Warning] Stale leases detected: {stale}. "
                f"Run `{CLI_CMD} reap-stale` before dispatching next wave."
            )
        elif active:
            print(
                f"[Agent Harness] Active leases: {active}. "
                "Ensure subagent completed via `verify` + `complete` (or `fail` on error)."
            )
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
