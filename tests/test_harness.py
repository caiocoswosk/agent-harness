#!/usr/bin/env python3
"""
Automated test suite for the Agnostic Subagent Orchestration Harness (.harness/cli.py).
Validates:
  1. Real project plan DAG, routing & parallel ownership safety (all registered tasks)
  2. Cycle detection & parallel ownership overlap rejection
  3. Atomic task claiming & file-ownership lock contention
  4. Hard verification gate (blocks prose-only completion, tampered receipts, failed commands)
  5. Heartbeat renewal, max iteration cap & repeated-error LOOP_DETECTED
  6. Stale heartbeat / timeout reaping via reap-stale
  7. Deterministic retry & model escalation ladder for both Claude Code and Antigravity
  8. Real-time STATUS.md & events.jsonl updates and dispatch-prompt rendering
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
CLI_CMD = [sys.executable, "-m", "agent_harness"]
os.environ.pop("HARNESS_STATE_DIR", None)  # tests resolve state dirs themselves


def _cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "HARNESS_STATE_DIR"}
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    if extra:
        env.update(extra)
    return env


def state_dir_of(root: pathlib.Path) -> pathlib.Path:
    """Resolved runtime state dir (`<git-common-dir>/harness` for git roots, `<root>/.harness` otherwise)."""
    res = subprocess.run([*CLI_CMD, "--root", str(root), "state-dir"],
                         capture_output=True, text=True, env=_cli_env(), check=True)
    return pathlib.Path(res.stdout.strip())
FIXTURE_ROUTING = {
    "version": "1.0.0",
    "ecosystems": {
        "claude_code": {
            "display_name": "Claude Code",
            "effort_to_model": {
                "low": {"model": "haiku 5.5", "effort": "low"},
                "medium": {"model": "sonnet 5.5", "effort": "medium"},
                "high": {"model": "opus 5.5", "effort": "high"},
            },
            "allowed_models": ["haiku 5.5", "sonnet 5.5", "opus 5.5"],
        },
        "antigravity": {
            "display_name": "Antigravity",
            "effort_to_model": {
                "low": {"model": "gemini 4 hydrogen", "effort": "low"},
                "medium": {"model": "gemini 4 neon", "effort": "medium"},
                "high": {"model": "gemini 4 neon", "effort": "high"},
            },
            "allowed_models": ["gemini 4 hydrogen", "gemini 4 neon"],
        },
    },
    "escalation": {
        "effort_ladder": {
            "low": ["low", "medium", "high"],
            "medium": ["medium", "high", "high"],
            "high": ["high", "high", "high"],
        },
        "default_max_attempts": 3,
        "default_max_iterations": 12,
        "default_timeout_sec": 600,
        "default_heartbeat_ttl_sec": 180,
        "max_consecutive_same_error": 2,
    },
}


def run_cli(root: pathlib.Path, *args: str, now: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [*CLI_CMD, "--root", str(root)]
    if now:
        cmd.extend(["--now", now])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, env=_cli_env())


class TestSyntheticProjectPlan(unittest.TestCase):
    def test_synthetic_multiphase_plan_is_valid_acyclic_and_conflict_free(self) -> None:
        from agent_harness.providers.markdown_board import MarkdownBoardProvider

        with tempfile.TemporaryDirectory(prefix="agent-harness-plan-") as td:
            root = pathlib.Path(td)
            tasks_dir = root / "docs" / "tasks"
            tasks_dir.mkdir(parents=True)
            for tid, dep, owned in (
                ("T01", [], ["src/core/**"]),
                ("T02", [], ["src/ui/**"]),
                ("T03", ["T01", "T02"], ["src/app.py"]),
            ):
                deps_yaml = "[]" if not dep else "\n" + "\n".join(f"  - {d}" for d in dep)
                owned_yaml = "\n".join(f'  - "{p}"' for p in owned)
                (tasks_dir / f"{tid}.md").write_text(
                    f"---\nid: {tid}\ntitle: \"Task {tid}\"\nphase: phase-1\nkind: feature\ncapability: L3\n"
                    f"status: pending\ndepends_on: {deps_yaml}\nowned_paths:\n{owned_yaml}\n"
                    f"readonly_paths: []\nexclusive_resources: []\nverify_commands:\n  - \"true\"\n"
                    f"dod:\n  - \"done\"\nplan_doc: docs/plans/p1.md\n---\n",
                    encoding="utf-8",
                )
            res = run_cli(root, "validate-plan")
            self.assertEqual(res.returncode, 0, msg=f"stderr={res.stderr}\nstdout={res.stdout}")
            data = json.loads(res.stdout)
            self.assertTrue(data["valid"])
            self.assertEqual(data["tasks_count"], 3)
            self.assertTrue(data["ecosystems"])

            specs = MarkdownBoardProvider(tasks_dir).list_tasks()
            self.assertEqual({t.id for t in specs}, {"T01", "T02", "T03"})
            for spec in specs:
                self.assertTrue(spec.owned_paths and spec.verify_commands, msg=spec.id)


class TestV2Cutover(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-v2-test-"))
        hdir = self.tmp / ".harness"
        hdir.mkdir(parents=True)
        task = {
            "id": "A1", "phase": "p0", "title": "Task A", "plan_doc": "docs/plans/p0.md", "depends_on": [],
            "effort": "low", "owned_paths": ["src/a/**"], "readonly_paths": [], "isolation": "auto",
            "timeout_sec": 300, "heartbeat_ttl_sec": 60, "max_iterations": 3, "max_attempts": 3,
            "verify_commands": ["true"], "dod": ["x"],
        }
        (hdir / "tasks.json").write_text(json.dumps({"project": "v2", "schema_version": "1.0.0", "tasks": [task]}), encoding="utf-8")
        (self.tmp / "docs/plans").mkdir(parents=True)
        (self.tmp / "docs/plans/p0.md").write_text("# P0\n\n## Task `A1` — Task A\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_migrate_then_docs_tasks_is_authoritative_without_legacy_files(self) -> None:
        mig = run_cli(self.tmp, "migrate-tasks")
        self.assertEqual(mig.returncode, 0, msg=mig.stderr)
        self.assertTrue((self.tmp / "docs/tasks/A1.md").exists())
        (self.tmp / ".harness/tasks.json").unlink()
        nxt = run_cli(self.tmp, "next", "--runtime", "opencode", "--json")
        self.assertEqual(nxt.returncode, 0, msg=nxt.stderr)
        wave = json.loads(nxt.stdout)["ready_wave"]
        self.assertEqual([w["id"] for w in wave], ["A1"])
        self.assertEqual(wave[0]["recommended_model"], "inherit")
        self.assertEqual(wave[0]["capability"], "L2")
        dp = run_cli(self.tmp, "dispatch-prompt", "A1", "--runtime", "aider")
        self.assertEqual(dp.returncode, 0, msg=dp.stderr)
        self.assertIn("aider", dp.stdout)
        claim = run_cli(self.tmp, "claim", "A1", "--agent", "x", "--ecosystem", "deepseek-cli")
        self.assertEqual(claim.returncode, 0, msg=claim.stderr)
        brief = run_cli(self.tmp, "session-brief", "--runtime", "goose")
        self.assertEqual(brief.returncode, 0, msg=brief.stderr)
        self.assertIn("active: A1", brief.stdout)
        ver = run_cli(self.tmp, "verify", "A1", "--agent", "x")
        self.assertEqual(ver.returncode, 0, msg=ver.stderr)
        comp = run_cli(self.tmp, "complete", "A1", "--agent", "x", "--summary", "ok", "--skip-ownership-check")
        self.assertEqual(comp.returncode, 0, msg=comp.stderr)
        self.assertIn("status: verified", (self.tmp / "docs/tasks/A1.md").read_text(encoding="utf-8"))
        add = run_cli(self.tmp, "add-task", "--title", "Hotfix B", "--kind", "hotfix", "--plan-doc", "docs/plans/p0.md",
                      "--owned", "src/b/**", "--verify", "true", "--dod", "b done", "--effort", "low")
        self.assertEqual(add.returncode, 0, msg=add.stderr)
        new_id = json.loads(add.stdout)["task"]["id"]
        self.assertTrue((self.tmp / "docs/tasks" / f"{new_id}.md").exists())
        self.assertFalse((self.tmp / ".harness/tasks.json").exists())


class TestHarnessEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-test-"))
        hdir = self.tmp / ".harness"
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "routing.json").write_text(json.dumps(FIXTURE_ROUTING, indent=2), encoding="utf-8")

        self.tasks_fixture = {
            "project": "test-mvp",
            "schema_version": "1.0.0",
            "tasks": [
                {
                    "id": "A1",
                    "phase": "p0",
                    "title": "Low effort task",
                    "plan_doc": "docs/plans/p0.md",
                    "depends_on": [],
                    "effort": "low",
                    "models": {"claude_code": "haiku 5.5", "antigravity": "gemini 4 hydrogen"},
                    "owned_paths": ["src/a/**"],
                    "readonly_paths": ["docs/ARCHITECTURE.md"],
                    "isolation": "auto",
                    "timeout_sec": 300,
                    "heartbeat_ttl_sec": 60,
                    "max_iterations": 3,
                    "max_attempts": 3,
                    "verify_commands": ["python3 -c \"import pathlib; assert pathlib.Path('src/a/ok.txt').exists()\""],
                    "dod": ["Create src/a/ok.txt"],
                },
                {
                    "id": "B1",
                    "phase": "p0",
                    "title": "Parallel non-overlapping task",
                    "plan_doc": "docs/plans/p0.md",
                    "depends_on": [],
                    "effort": "medium",
                    "models": {"claude_code": "sonnet 5.5", "antigravity": "gemini 4 neon"},
                    "owned_paths": ["src/b/**"],
                    "readonly_paths": [],
                    "isolation": "auto",
                    "timeout_sec": 300,
                    "heartbeat_ttl_sec": 60,
                    "max_iterations": 3,
                    "max_attempts": 3,
                    "verify_commands": ["python3 -c \"print('b ok')\""],
                    "dod": ["Pass b check"],
                },
                {
                    "id": "C1",
                    "phase": "p1",
                    "title": "Dependent high effort task",
                    "plan_doc": "docs/plans/p1.md",
                    "depends_on": ["A1", "B1"],
                    "effort": "high",
                    "models": {"claude_code": "opus 5.5", "antigravity": "gemini 4 neon"},
                    "owned_paths": ["src/c/**"],
                    "readonly_paths": [],
                    "isolation": "auto",
                    "timeout_sec": 300,
                    "heartbeat_ttl_sec": 60,
                    "max_iterations": 3,
                    "max_attempts": 3,
                    "verify_commands": ["python3 -c \"print('c ok')\""],
                    "dod": ["Pass c check"],
                },
            ],
        }
        (hdir / "tasks.json").write_text(json.dumps(self.tasks_fixture, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parallel_wave_and_atomic_conflict_protection(self) -> None:
        self.assertEqual(run_cli(self.tmp, "init", now="2026-12-01T10:00:00Z").returncode, 0)
        nxt = run_cli(self.tmp, "next", "--ecosystem", "antigravity", "--json")
        self.assertEqual(nxt.returncode, 0)
        wave_ids = [t["id"] for t in json.loads(nxt.stdout)["ready_wave"]]
        self.assertEqual(wave_ids, ["A1", "B1"])

        # Claim A1 and B1 in parallel -> both succeed
        self.assertEqual(
            run_cli(self.tmp, "claim", "A1", "--agent", "ag-1", "--ecosystem", "antigravity", now="2026-12-01T10:00:00Z").returncode,
            0,
        )
        self.assertEqual(
            run_cli(self.tmp, "claim", "B1", "--agent", "ag-2", "--ecosystem", "claude_code", now="2026-12-01T10:00:01Z").returncode,
            0,
        )
        # Double-claim A1 -> exit code 2
        dup = run_cli(self.tmp, "claim", "A1", "--agent", "ag-3", now="2026-12-01T10:00:02Z")
        self.assertEqual(dup.returncode, 2)
        # Claim C1 before dependencies done -> exit code 2
        unmet = run_cli(self.tmp, "claim", "C1", "--agent", "ag-3", now="2026-12-01T10:00:02Z")
        self.assertEqual(unmet.returncode, 2)

    def test_overlapping_owned_paths_rejected_in_plan_and_claim(self) -> None:
        bad = json.loads(json.dumps(self.tasks_fixture))
        bad["tasks"][1]["owned_paths"] = ["src/a/sub.ts"]
        (self.tmp / ".harness" / "tasks.json").write_text(json.dumps(bad, indent=2), encoding="utf-8")

        val = run_cli(self.tmp, "validate-plan")
        self.assertEqual(val.returncode, 1)
        self.assertIn("overlapping owned_paths", val.stderr)

        # Even if someone bypasses validate-plan, runtime claim MUST reject overlap
        self.assertEqual(run_cli(self.tmp, "claim", "A1", "--agent", "ag-1").returncode, 0)
        conflict = run_cli(self.tmp, "claim", "B1", "--agent", "ag-2")
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("Ownership conflict", conflict.stderr)

    def test_hard_verification_gate_blocks_prose_only_and_tampered_receipts(self) -> None:
        self.assertEqual(run_cli(self.tmp, "claim", "A1", "--agent", "ag-1", now="2026-12-01T10:00:00Z").returncode, 0)

        # 1. Attempting complete without verify MUST fail with exit code 3
        comp_no_ver = run_cli(self.tmp, "complete", "A1", "--agent", "ag-1", "--summary", "I promise it works", now="2026-12-01T10:00:10Z")
        self.assertEqual(comp_no_ver.returncode, 3)
        self.assertIn("HARD GATE REJECTED", comp_no_ver.stderr)

        # 2. Running verify before artifact exists fails with exit code 1, and complete STILL fails with exit code 3
        ver_fail = run_cli(self.tmp, "verify", "A1", "--agent", "ag-1", now="2026-12-01T10:00:20Z")
        self.assertEqual(ver_fail.returncode, 1)
        comp_after_fail = run_cli(self.tmp, "complete", "A1", "--agent", "ag-1", now="2026-12-01T10:00:25Z")
        self.assertEqual(comp_after_fail.returncode, 3)

        # 3. Tampering receipt passed=True without valid digest MUST fail with exit code 3
        rpath = state_dir_of(self.tmp) / "receipts" / "A1-attempt-1.json"
        rec = json.loads(rpath.read_text(encoding="utf-8"))
        rec["passed"] = True
        rpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        comp_tampered = run_cli(self.tmp, "complete", "A1", "--agent", "ag-1", now="2026-12-01T10:00:26Z")
        self.assertEqual(comp_tampered.returncode, 3)
        self.assertIn("tampered", comp_tampered.stderr)

        # 4. Creating required artifact + running verify -> exit 0 -> complete -> exit 0!
        (self.tmp / "src" / "a").mkdir(parents=True, exist_ok=True)
        (self.tmp / "src" / "a" / "ok.txt").write_text("ready\n", encoding="utf-8")
        ver_ok = run_cli(self.tmp, "verify", "A1", "--agent", "ag-1", now="2026-12-01T10:00:30Z")
        self.assertEqual(ver_ok.returncode, 0, msg=ver_ok.stderr)

        comp_ok = run_cli(self.tmp, "complete", "A1", "--agent", "ag-1", "--summary", "Created src/a/ok.txt", now="2026-12-01T10:00:35Z")
        self.assertEqual(comp_ok.returncode, 0, msg=comp_ok.stderr)

        # Verify STATUS.md & events.jsonl updated in real time
        status_md = (state_dir_of(self.tmp) / "STATUS.md").read_text(encoding="utf-8")
        self.assertIn("✅ done", status_md)
        events = [json.loads(line) for line in (state_dir_of(self.tmp) / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        event_names = [e["event"] for e in events]
        self.assertIn("VERIFY_PASSED", event_names)
        self.assertIn("TASK_COMPLETED", event_names)

    def test_heartbeat_iteration_limit_and_loop_detection(self) -> None:
        self.assertEqual(run_cli(self.tmp, "claim", "B1", "--agent", "ag-2", now="2026-12-01T10:00:00Z").returncode, 0)

        # First error sig -> ok
        hb1 = run_cli(self.tmp, "heartbeat", "B1", "--agent", "ag-2", "--iteration", "--error-sig", "TS2307", now="2026-12-01T10:00:20Z")
        self.assertEqual(hb1.returncode, 0)
        # Same error sig repeated -> LOOP_DETECTED (exit code 4)
        hb2 = run_cli(self.tmp, "heartbeat", "B1", "--agent", "ag-2", "--iteration", "--error-sig", "TS2307", now="2026-12-01T10:00:40Z")
        self.assertEqual(hb2.returncode, 4)
        self.assertIn("LOOP_DETECTED", hb2.stderr)

        # Exceeding max_iterations (3) -> exit code 4
        hb3 = run_cli(self.tmp, "heartbeat", "B1", "--agent", "ag-2", "--iteration", now="2026-12-01T10:00:50Z")
        self.assertEqual(hb3.returncode, 0)
        hb4 = run_cli(self.tmp, "heartbeat", "B1", "--agent", "ag-2", "--iteration", now="2026-12-01T10:01:00Z")
        self.assertEqual(hb4.returncode, 4)
        self.assertIn("Iteration limit exceeded", hb4.stderr)

    def test_stale_lock_reap_and_dual_ecosystem_escalation_ladder(self) -> None:
        # Claim A1 at 10:00:00 (heartbeat TTL = 60s, starts at effort=low: haiku 5.5 / gemini 4 hydrogen)
        self.assertEqual(run_cli(self.tmp, "claim", "A1", "--agent", "ag-1", now="2026-12-01T10:00:00Z").returncode, 0)

        # At 10:02:00 (past 60s TTL), reap-stale releases lock and escalates low -> medium (sonnet 5.5 / gemini 4 neon)
        reap = run_cli(self.tmp, "reap-stale", now="2026-12-01T10:02:00Z")
        self.assertEqual(reap.returncode, 0)
        rdata = json.loads(reap.stdout)
        self.assertEqual(rdata["reaped_count"], 1)
        self.assertEqual(rdata["reaped"][0]["outcome"]["next_effort"], "medium")
        self.assertEqual(rdata["reaped"][0]["outcome"]["next_models"]["claude_code"], "sonnet 5.5")
        self.assertEqual(rdata["reaped"][0]["outcome"]["next_models"]["antigravity"], "gemini 4 neon")

        # Attempt 2 claim + fail -> escalates medium -> high (opus 5.5 / gemini 4 neon)
        self.assertEqual(run_cli(self.tmp, "claim", "A1", "--agent", "ag-2", now="2026-12-01T10:02:10Z").returncode, 0)
        f2 = run_cli(self.tmp, "fail", "A1", "--agent", "ag-2", "--reason", "type error", "--error-sig", "TS2322", now="2026-12-01T10:02:30Z")
        self.assertEqual(f2.returncode, 0)
        f2_data = json.loads(f2.stdout)
        self.assertEqual(f2_data["action"], "escalated")
        self.assertEqual(f2_data["next_effort"], "high")
        self.assertEqual(f2_data["next_models"]["claude_code"], "opus 5.5")
        self.assertEqual(f2_data["next_models"]["antigravity"], "gemini 4 neon")

        # Verify dispatch-prompt includes escalated model and prior failures
        dp = run_cli(self.tmp, "dispatch-prompt", "A1", "--ecosystem", "claude_code")
        self.assertEqual(dp.returncode, 0)
        self.assertIn("opus 5.5", dp.stdout)
        self.assertIn("Prior Attempt Failures", dp.stdout)

        # Attempt 3 claim + fail -> blocked (max_attempts=3 exhausted)
        self.assertEqual(run_cli(self.tmp, "claim", "A1", "--agent", "ag-3", now="2026-12-01T10:03:00Z").returncode, 0)
        f3 = run_cli(self.tmp, "fail", "A1", "--agent", "ag-3", "--reason", "still failing", now="2026-12-01T10:03:30Z")
        self.assertEqual(f3.returncode, 0)
        f3_data = json.loads(f3.stdout)
        self.assertEqual(f3_data["action"], "blocked")

        st = json.loads(run_cli(self.tmp, "status", "--json").stdout)
        self.assertEqual(st["tasks"]["A1"]["status"], "blocked")


class TestMergedBranchCleanup(unittest.TestCase):
    def setUp(self) -> None:
        from agent_harness import cli  # noqa: PLC0415
        self.cli = cli
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name)
        self.origin = base / "origin.git"
        self.repo = base / "repo"
        self._g(base, "init", "--bare", "-b", "main", str(self.origin))
        self._g(base, "init", "-b", "main", str(self.repo))
        (self.repo / "f").write_text("x", encoding="utf-8")
        self._g(self.repo, "add", "f")
        self._g(self.repo, "commit", "-m", "init")
        self._g(self.repo, "branch", "task/t1")
        self._g(self.repo, "branch", "task/t2")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _g(cwd: pathlib.Path, *args: str) -> str:
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com", "PATH": __import__("os").environ["PATH"], "HOME": str(cwd)}
        p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
        assert p.returncode == 0, p.stderr
        return p.stdout.strip()

    def _remote_heads(self) -> str:
        return self._g(self.origin, "for-each-ref", "--format=%(refname)", "refs/heads/task/")

    def test_no_remote_deletes_local_only(self) -> None:
        res = self.cli.delete_merged_task_branch(self.repo, "task/t1")
        self.assertTrue(res["local"])
        self.assertFalse(res["remote"])
        self.assertIsNone(res["warning"])
        self.assertNotIn("task/t1", self._g(self.repo, "branch", "--list"))

    def test_pushed_branch_deleted_on_remote(self) -> None:
        self._g(self.repo, "remote", "add", "origin", str(self.origin))
        self._g(self.repo, "push", "origin", "main", "task/t1")
        res = self.cli.delete_merged_task_branch(self.repo, "task/t1")
        self.assertTrue(res["local"] and res["remote"])
        self.assertNotIn("task/t1", self._remote_heads())

    def test_never_pushed_branch_skips_remote(self) -> None:
        self._g(self.repo, "remote", "add", "origin", str(self.origin))
        self._g(self.repo, "push", "origin", "main", "task/t2")
        res = self.cli.delete_merged_task_branch(self.repo, "task/t1")
        self.assertTrue(res["local"])
        self.assertFalse(res["remote"])
        self.assertIsNone(res["warning"])
        self.assertIn("task/t2", self._remote_heads())

    def test_remote_failure_warns_without_raising(self) -> None:
        self._g(self.repo, "remote", "add", "origin", str(self.origin))
        self._g(self.repo, "push", "origin", "main", "task/t1")
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        res = self.cli.delete_merged_task_branch(self.repo, "task/t1")
        self.assertTrue(res["local"])
        self.assertFalse(res["remote"])
        self.assertTrue(res["warning"])
        self.assertIn("task/t1", self._remote_heads())

    def test_keep_branch_flag_registered(self) -> None:
        out = subprocess.run([*CLI_CMD, "merge", "--help"], capture_output=True, text=True, env=_cli_env()).stdout
        self.assertIn("--keep-branch", out)


class TestStateRelocation(unittest.TestCase):
    """T53: runtime state lives in <git-common-dir>/harness/, shared by worktrees, with lossless migration."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-state-reloc-")).resolve()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        (self.tmp / "README.md").write_text("x\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        self.legacy = self.tmp / ".harness"
        (self.legacy / "receipts").mkdir(parents=True)
        self.files = {
            "state.json": '{"tasks": {"A1": {"status": "done"}}}\n',
            "STATUS.md": "# Status\n",
            "events.jsonl": '{"event": "X"}\n{"event": "Y"}\n',
            "receipts/A1-attempt-1.json": '{"passed": true}\n',
            "receipts/A2-attempt-2.json": '{"passed": false}\n',
        }
        for rel, body in self.files.items():
            (self.legacy / rel).write_text(body, encoding="utf-8")
        self.target = self.tmp / ".git" / "harness"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args: str, cwd: pathlib.Path | None = None) -> None:
        subprocess.run(["git", *args], cwd=str(cwd or self.tmp), check=True, capture_output=True, text=True)

    def test_default_location_and_lossless_idempotent_migration(self) -> None:
        self.assertEqual(state_dir_of(self.tmp), self.target)
        for rel, body in self.files.items():
            self.assertEqual((self.target / rel).read_text(encoding="utf-8"), body, msg=rel)
            self.assertEqual((self.legacy / rel).read_text(encoding="utf-8"), body, msg=f"legacy {rel} must stay")
        marker = json.loads((self.target / "MIGRATED_FROM_LEGACY.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(marker["copied"]), sorted(self.files))
        self.assertEqual(marker["conflicts_kept_target"], [])
        # Idempotent: target modifications are never clobbered by a second run.
        (self.target / "events.jsonl").write_text("new\n", encoding="utf-8")
        self.assertEqual(state_dir_of(self.tmp), self.target)
        self.assertEqual((self.target / "events.jsonl").read_text(encoding="utf-8"), "new\n")

    def test_conflicting_target_files_are_kept_and_reported(self) -> None:
        (self.target / "receipts").mkdir(parents=True)
        (self.target / "state.json").write_text("{}\n", encoding="utf-8")
        (self.target / "receipts/A1-attempt-1.json").write_text('{"passed": true}\n', encoding="utf-8")
        state_dir_of(self.tmp)
        self.assertEqual((self.target / "state.json").read_text(encoding="utf-8"), "{}\n")
        marker = json.loads((self.target / "MIGRATED_FROM_LEGACY.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["conflicts_kept_target"], ["state.json"])
        self.assertEqual(marker["already_identical"], ["receipts/A1-attempt-1.json"])
        self.assertTrue((self.target / "receipts/A2-attempt-2.json").exists())

    def test_worktrees_share_state_and_override_wins(self) -> None:
        wt = self.tmp / ".worktrees" / "W1"
        self.git("worktree", "add", "-q", "-b", "task/w1", str(wt))
        self.assertEqual(state_dir_of(wt), self.target)
        override = self.tmp.parent / (self.tmp.name + "-override")
        try:
            env = {k: v for k, v in os.environ.items() if k != "HARNESS_STATE_DIR"}
            flag = subprocess.run([*CLI_CMD, "--root", str(wt), "--state-dir", str(override), "state-dir"],
                                  capture_output=True, text=True, env=_cli_env(), check=True)
            self.assertEqual(pathlib.Path(flag.stdout.strip()), override.resolve())
            via_env = subprocess.run([*CLI_CMD, "--root", str(wt), "state-dir"],
                                     capture_output=True, text=True, env=_cli_env({"HARNESS_STATE_DIR": str(override)}), check=True)
            self.assertEqual(pathlib.Path(via_env.stdout.strip()), override.resolve())
        finally:
            shutil.rmtree(override, ignore_errors=True)


class RuntimeAdapterModelTests(unittest.TestCase):
    """V2-16: 100% vendor-agnostic inherit fallback + optional gitignored .harness/local.json overrides."""

    def test_default_routing_uses_versionless_selectors_and_local_overrides(self) -> None:
        from agent_harness import cli

        with tempfile.TemporaryDirectory(prefix="agent-harness-local-adapter-") as td:
            tmp_root = pathlib.Path(td)
            (tmp_root / ".harness").mkdir(parents=True)
            (tmp_root / "docs" / "tasks").mkdir(parents=True)
            (tmp_root / "docs" / "tasks" / "T01.md").write_text(
                "---\nid: T01\ntitle: \"T1\"\nphase: p9\nkind: feature\ncapability: L3\nstatus: pending\n"
                "depends_on: []\nowned_paths:\n  - \"src/**\"\nreadonly_paths: []\nexclusive_resources: []\n"
                "verify_commands:\n  - \"true\"\ndod:\n  - \"ok\"\nplan_doc: docs/plans/p.md\n---\n",
                encoding="utf-8",
            )
            # Without a registered RuntimeMenu or local.json overrides, ALL runtimes fall back to universal `inherit`.
            _, routing = cli.load_tasks_and_routing(tmp_root)
            models_med = cli.resolve_models_for_effort(routing, "medium")
            self.assertEqual(cli.resolve_models_for_effort(routing, "low")["claude_code"], "inherit")
            self.assertEqual(models_med["claude_code"], "inherit")
            self.assertEqual(cli.resolve_models_for_effort(routing, "high")["claude_code"], "inherit")
            self.assertEqual(cli.resolve_models_for_effort(routing, "low")["antigravity"], "inherit")
            self.assertEqual(models_med["antigravity"], "inherit")
            self.assertEqual(cli.model_for_runtime({"current_models": models_med}, "unknown_rt"), "inherit")
            self.assertEqual(cli.compute_escalated_effort(routing, "low", 2), "medium")

            # Explicit `.harness/local.json` selector_overrides route L1-L5 per runtime without hardcoded vendor tables.
            (tmp_root / ".harness" / "local.json").write_text(
                json.dumps(
                    {
                        "capability": {
                            "selector_overrides": {
                                "claude_code": {
                                    "tier_eco": {"model_class": "economy", "can_override_effort": True},
                                    "tier_std": {"model_class": "standard", "can_override_effort": True},
                                    "tier_top": {"model_class": "frontier", "can_override_effort": True},
                                },
                                "antigravity": {
                                    "tier_lite": {
                                        "model_class": "economy",
                                        "fixed_effort": "low",
                                        "can_override_effort": False,
                                    },
                                    "tier_fast": {
                                        "model_class": "economy",
                                        "fixed_effort": "high",
                                        "can_override_effort": False,
                                    },
                                    "tier_deep": {
                                        "model_class": "standard",
                                        "fixed_effort": "high",
                                        "can_override_effort": False,
                                    },
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            _, override_routing = cli.load_tasks_and_routing(tmp_root)
            self.assertEqual(cli.resolve_models_for_effort(override_routing, "low")["claude_code"], "tier_eco")
            self.assertEqual(cli.resolve_models_for_effort(override_routing, "medium")["claude_code"], "tier_std")
            self.assertEqual(cli.resolve_models_for_effort(override_routing, "high")["claude_code"], "tier_std")
            self.assertEqual(cli.resolve_models_for_effort(override_routing, "low")["antigravity"], "tier_fast")
            self.assertEqual(cli.resolve_models_for_effort(override_routing, "medium")["antigravity"], "tier_deep")

            cfg = cli._capability_config(tmp_root)
            l5_lvl, l5_models = cli.resolve_models_for_task(
                override_routing, {"id": "X5", "capability": "L5", "effort": "high"}, 1, "high", cfg=cfg
            )
            self.assertEqual(l5_lvl, "L5")
            self.assertEqual(l5_models["claude_code"], "tier_top")
            self.assertEqual(l5_models["antigravity"], "inherit")
            l1_lvl, l1_models = cli.resolve_models_for_task(
                override_routing, {"id": "X1", "capability": "L1", "effort": "low"}, 1, "low", cfg=cfg
            )
            self.assertEqual(l1_lvl, "L1")
            self.assertEqual(l1_models["claude_code"], "tier_eco")
            self.assertEqual(l1_models["antigravity"], "tier_lite")

            # Optional gitignored .harness/local.json runtime_adapters override still works per runtime.
            (tmp_root / ".harness" / "local.json").write_text(
                json.dumps(
                    {
                        "capability": {
                            "selector_overrides": {
                                "antigravity": {
                                    "tier_fast": {
                                        "model_class": "economy",
                                        "fixed_effort": "high",
                                        "can_override_effort": False,
                                    },
                                }
                            }
                        },
                        "runtime_adapters": {
                            "claude_code": {"low": "local-fast", "medium": "local-mid", "high": "local-max"}
                        },
                    }
                ),
                encoding="utf-8",
            )
            _, local_routing = cli.load_tasks_and_routing(tmp_root)
            self.assertEqual(cli.resolve_models_for_effort(local_routing, "medium")["claude_code"], "local-mid")
            self.assertEqual(cli.resolve_models_for_effort(local_routing, "high")["claude_code"], "local-max")
            self.assertEqual(cli.resolve_models_for_effort(local_routing, "low")["antigravity"], "tier_fast")


class TestT58CliCoreCutover(unittest.TestCase):
    """T58: glob_match delegation, PluginRegistry, GitBranchLeaseCoordinator, exclusive_resources, node_modules & verified-vs-merged."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-t58-test-")).resolve()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "PATH": os.environ["PATH"],
            "HOME": str(cwd),
        }
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)

    def _init_docs_board_repo(self, repo: pathlib.Path, specs_md: dict[str, str], *, with_gitignore: str = ".worktrees/\nnode_modules/\n") -> None:
        repo.mkdir(parents=True, exist_ok=True)
        (repo / ".harness").mkdir(parents=True, exist_ok=True)
        (repo / "docs" / "tasks").mkdir(parents=True, exist_ok=True)
        (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
        gov = {
            "protected_branch": "main",
            "audit_since": None,
            "guarded_paths": ["src/**", "package.json"],
            "orchestrator_paths": ["docs/plans/**", "docs/tasks/**"],
            "exemptions": [],
        }
        (repo / ".harness" / "governance.json").write_text(json.dumps(gov, indent=2) + "\n", encoding="utf-8")
        (repo / ".gitignore").write_text(with_gitignore, encoding="utf-8")
        plan_lines = ["# Plan\n"]
        for tid, content in specs_md.items():
            (repo / "docs" / "tasks" / f"{tid}.md").write_text(content, encoding="utf-8")
            plan_lines.append(f"## Task `{tid}` — {tid}\n")
        (repo / "docs" / "plans" / "p1.md").write_text("\n".join(plan_lines), encoding="utf-8")
        self.assertEqual(self._git(repo, "init", "-q", "-b", "main").returncode, 0)
        self.assertEqual(self._git(repo, "config", "user.email", "test@example.com").returncode, 0)
        self.assertEqual(self._git(repo, "config", "user.name", "Harness Test").returncode, 0)
        self.assertEqual(self._git(repo, "config", "commit.gpgsign", "false").returncode, 0)
        self.assertEqual(self._git(repo, "add", "-A").returncode, 0)
        self.assertEqual(self._git(repo, "commit", "-q", "-m", "init").returncode, 0)

    @staticmethod
    def _task_md(
        tid: str,
        *,
        owned: list[str],
        depends_on: list[str] | None = None,
        exclusive_resources: list[str] | None = None,
        verify_cmd: str = "true",
        status: str = "pending",
        heartbeat_ttl_sec: int = 60,
    ) -> str:
        deps_yaml = "\n".join(f"  - {d}" for d in (depends_on or []))
        deps_block = f"depends_on:\n{deps_yaml}" if depends_on else "depends_on: []"
        owned_yaml = "\n".join(f'  - "{p}"' for p in owned)
        res_yaml = "\n".join(f'  - "{r}"' for r in (exclusive_resources or []))
        res_block = f"exclusive_resources:\n{res_yaml}" if exclusive_resources else "exclusive_resources: []"
        return (
            f"---\n"
            f"id: {tid}\n"
            f'title: "Task {tid}"\n'
            f"phase: phase-9\n"
            f"kind: feature\n"
            f"capability: L3\n"
            f"status: {status}\n"
            f"{deps_block}\n"
            f"owned_paths:\n{owned_yaml}\n"
            f"readonly_paths: []\n"
            f"{res_block}\n"
            f"verify_commands:\n  - \"{verify_cmd}\"\n"
            f"dod:\n  - \"{tid} done\"\n"
            f"plan_doc: docs/plans/p1.md\n"
            f"merge_commit: null\n"
            f"max_iterations: 5\n"
            f"timeout_sec: 300\n"
            f"heartbeat_ttl_sec: {heartbeat_ttl_sec}\n"
            f"---\n\n# {tid}\n"
        )

    def test_glob_match_delegation_and_umask_preserving_writes(self) -> None:
        from agent_harness import cli  # noqa: PLC0415
        from agent_harness.core import glob_match  # noqa: PLC0415

        self.assertIs(cli.atomic_write_text, glob_match.atomic_write_text)
        self.assertIs(cli.atomic_write_json, glob_match.atomic_write_json)
        self.assertIs(cli.path_matches_pattern, glob_match.path_matches_pattern)
        self.assertIs(cli.paths_overlap, glob_match.paths_overlap)
        self.assertIs(cli.owned_sets_overlap, glob_match.owned_sets_overlap)

        # Segment-accurate matching & wildcard-vs-wildcard overlap
        self.assertFalse(cli.path_matches_pattern("src/sub/a.ts", "src/*.ts"))
        self.assertTrue(cli.path_matches_pattern("src/a.ts", "src/*.ts"))
        self.assertTrue(cli.paths_overlap("src/*.ts", "src/app.*"))
        self.assertFalse(cli.paths_overlap("src/*.ts", "src/sub/*.ts"))

        # Atomic write respects POSIX umask instead of mkstemp's 0600 leak
        target = self.tmp / "out.txt"
        old_umask = os.umask(0o022)
        try:
            cli.atomic_write_text(target, "hello\n")
        finally:
            os.umask(old_umask)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)

        # validate-plan catches wildcard-vs-wildcard parallel overlap
        repo = self.tmp / "plan_repo"
        self._init_docs_board_repo(
            repo,
            {
                "T01": self._task_md("T01", owned=["src/*.ts"]),
                "T02": self._task_md("T02", owned=["src/app.*"]),
            },
        )
        val = run_cli(repo, "validate-plan")
        self.assertEqual(val.returncode, 1)
        self.assertIn("overlapping owned_paths", val.stderr)

    def test_provider_registry_resolution_via_flags_env_local_json_and_plugin_uri(self) -> None:
        plugin_dir = self.tmp / "plugins"
        plugin_dir.mkdir()
        log_file = self.tmp / "plugin_calls.log"
        (plugin_dir / "fake_providers.py").write_text(
            "import pathlib\n"
            "from agent_harness.core.ports import LeaseRecord, TaskSpec, TaskStatus\n"
            "class FakeBoard:\n"
            "    def __init__(self, target='', root=None):\n"
            "        self._tasks = {'P01': TaskSpec(id='P01', title=f'Plugin:{target}', phase='p9', owned_paths=('src/p/**',), verify_commands=('true',), dod=('ok',), plan_doc='docs/plans/p1.md')}\n"
            "    def list_tasks(self): return list(self._tasks.values())\n"
            "    def get_task(self, tid): return self._tasks.get(tid)\n"
            "    def save_task(self, spec): self._tasks[spec.id] = spec; return spec\n"
            "    def delete_task(self, tid): return self._tasks.pop(tid, None) is not None\n"
            "    def update_status(self, tid, status, *, merge_commit=None): return self._tasks[tid]\n"
            "class FakeCoord:\n"
            "    def __init__(self, target='', root=None):\n"
            "        self.log = pathlib.Path(target) if target else None\n"
            "        self._leases = {}\n"
            "    def _rec(self, msg):\n"
            "        if self.log: self.log.open('a', encoding='utf-8').write(msg + '\\n')\n"
            "    def get_lease(self, tid): return self._leases.get(tid)\n"
            "    def list_leases(self): return list(self._leases.values())\n"
            "    def reserve(self, tid, aid, **kw): self._rec(f'reserve:{tid}:{aid}'); return LeaseRecord(task_id=tid, agent_id=aid, status=TaskStatus.RESERVED)\n"
            "    def claim(self, tid, aid, **kw):\n"
            "        self._rec(f'claim:{tid}:{aid}')\n"
            "        rec = LeaseRecord(task_id=tid, agent_id=aid, status=TaskStatus.IN_PROGRESS)\n"
            "        self._leases[tid] = rec; return rec\n"
            "    def heartbeat(self, tid, aid, **kw): self._rec(f'hb:{tid}:{aid}'); return self._leases.get(tid) or LeaseRecord(task_id=tid, agent_id=aid, status=TaskStatus.IN_PROGRESS)\n"
            "    def mark_verified(self, tid, aid, receipt): self._rec(f'ver:{tid}:{aid}'); return LeaseRecord(task_id=tid, agent_id=aid, status=TaskStatus.VERIFIED)\n"
            "    def mark_merged(self, tid, mc, *, receipt=None): self._rec(f'merged:{tid}:{mc}'); return LeaseRecord(task_id=tid, agent_id='orch', status=TaskStatus.MERGED)\n"
            "    def release(self, tid, aid, **kw): self._rec(f'rel:{tid}:{aid}')\n"
            "    def reap_stale(self, now_iso=None): return []\n"
            "    def is_merged(self, tid): return False\n"
            "    def merged_tasks(self): return {}\n",
            encoding="utf-8",
        )
        ws = self.tmp / "ws"
        (ws / ".harness").mkdir(parents=True)
        env = _cli_env()
        env["PYTHONPATH"] = str(plugin_dir) + os.pathsep + env["PYTHONPATH"]
        env.pop("HARNESS_BOARD", None)
        env.pop("HARNESS_COORDINATOR", None)

        # 1. .harness/local.json resolution
        (ws / ".harness" / "local.json").write_text(
            json.dumps({
                "board_uri": "plugin://fake_providers:FakeBoard/from-local",
                "coordinator_uri": f"plugin://fake_providers:FakeCoord/{log_file}",
            }),
            encoding="utf-8",
        )
        res_local = subprocess.run([*CLI_CMD, "--root", str(ws), "next", "--json"], capture_output=True, text=True, env=env)
        self.assertEqual(res_local.returncode, 0, msg=res_local.stderr)
        self.assertEqual(json.loads(res_local.stdout)["ready_wave"][0]["title"], "Plugin:from-local")

        # 2. HARNESS_BOARD env var overrides local.json
        env_override = dict(env, HARNESS_BOARD="plugin://fake_providers:FakeBoard/from-env")
        res_env = subprocess.run([*CLI_CMD, "--root", str(ws), "next", "--json"], capture_output=True, text=True, env=env_override)
        self.assertEqual(res_env.returncode, 0, msg=res_env.stderr)
        self.assertEqual(json.loads(res_env.stdout)["ready_wave"][0]["title"], "Plugin:from-env")

        # 3. --board / --coordinator CLI flags override both env and local.json
        res_flag = subprocess.run(
            [
                *CLI_CMD, "--root", str(ws),
                "--board", "plugin://fake_providers:FakeBoard/from-flag",
                "--coordinator", f"plugin://fake_providers:FakeCoord/{log_file}",
                "claim", "P01", "--agent", "ag-p",
            ],
            capture_output=True, text=True, env=env_override,
        )
        self.assertEqual(res_flag.returncode, 0, msg=res_flag.stderr)
        self.assertIn("claim:P01:ag-p", log_file.read_text(encoding="utf-8"))

    def test_exclusive_resources_and_node_modules_symlink(self) -> None:
        repo = self.tmp / "res_repo"
        self._init_docs_board_repo(
            repo,
            {
                "T01": self._task_md("T01", owned=["src/a/**"], exclusive_resources=["e2e-port"]),
                "T02": self._task_md("T02", owned=["src/b/**"], exclusive_resources=["e2e-port"]),
                "T03": self._task_md("T03", owned=["src/c/**"]),
                "T04": self._task_md("T04", owned=["package.json"]),
            },
        )
        (repo / "node_modules" / "pkg").mkdir(parents=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")

        # Wave selection never schedules T01 and T02 together because both require e2e-port
        nxt = run_cli(repo, "next", "--json")
        self.assertEqual(nxt.returncode, 0, msg=nxt.stderr)
        wave_ids = [t["id"] for t in json.loads(nxt.stdout)["ready_wave"]]
        self.assertIn("T01", wave_ids)
        self.assertNotIn("T02", wave_ids)
        self.assertIn("T03", wave_ids)

        # Claim T01 -> claiming T02 fails with exit 2 (exclusive resource conflict)
        self.assertEqual(run_cli(repo, "claim", "T01", "--agent", "a1").returncode, 0)
        c2 = run_cli(repo, "claim", "T02", "--agent", "a2")
        self.assertEqual(c2.returncode, 2)
        self.assertIn("Exclusive resource conflict", c2.stderr)

        # Claim T03 (lockfiles unowned) -> node_modules symlink created pointing to root node_modules
        c3 = run_cli(repo, "claim", "T03", "--agent", "a3")
        self.assertEqual(c3.returncode, 0, msg=c3.stderr)
        wt3_nm = repo / ".worktrees" / "T03" / "node_modules"
        self.assertTrue(wt3_nm.is_symlink())
        self.assertEqual(wt3_nm.resolve(), (repo / "node_modules").resolve())

        # Claim T04 (owns package.json) -> node_modules NOT symlinked
        c4 = run_cli(repo, "claim", "T04", "--agent", "a4")
        self.assertEqual(c4.returncode, 0, msg=c4.stderr)
        self.assertFalse((repo / ".worktrees" / "T04" / "node_modules").exists())

    def test_git_lease_sync_distributed_claim_retry_preservation_and_reap(self) -> None:
        origin = self.tmp / "origin.git"
        repo_a = self.tmp / "machine_a"
        repo_b = self.tmp / "machine_b"
        self.assertEqual(self._git(self.tmp, "init", "--bare", "-b", "main", str(origin)).returncode, 0)
        self._init_docs_board_repo(
            repo_a,
            {"T01": self._task_md("T01", owned=["src/a/**"], heartbeat_ttl_sec=60)},
        )
        self.assertEqual(self._git(repo_a, "remote", "add", "origin", str(origin)).returncode, 0)
        self.assertEqual(self._git(repo_a, "push", "-u", "origin", "main").returncode, 0)
        self.assertEqual(self._git(self.tmp, "clone", "-q", str(origin), str(repo_b)).returncode, 0)

        # Machine A claims T01 -> pushes task/t01 lease to bare origin
        c_a = run_cli(repo_a, "claim", "T01", "--agent", "ag-a", now="2026-12-03T10:00:00Z")
        self.assertEqual(c_a.returncode, 0, msg=c_a.stderr)

        # Machine B tries to claim T01 -> rejected via distributed GitBranchLeaseCoordinator CAS
        c_b = run_cli(repo_b, "claim", "T01", "--agent", "ag-b", now="2026-12-03T10:00:05Z")
        self.assertEqual(c_b.returncode, 2)
        self.assertIn("Lease conflict", c_b.stderr)

        # Heartbeat updates coordinator lease
        hb = run_cli(repo_a, "heartbeat", "T01", "--agent", "ag-a", "--iteration", "--note", "step1", now="2026-12-03T10:00:30Z")
        self.assertEqual(hb.returncode, 0, msg=hb.stderr)

        # Commit WIP work on task/t01, then fail -> escalated attempt 2 preserves WIP commit (no git branch -D)
        wt = repo_a / ".worktrees" / "T01"
        (wt / "src" / "a").mkdir(parents=True)
        (wt / "src" / "a" / "wip.txt").write_text("partial progress\n", encoding="utf-8")
        self.assertEqual(self._git(wt, "add", "src/a/wip.txt").returncode, 0)
        self.assertEqual(self._git(wt, "commit", "-q", "-m", "wip: partial progress").returncode, 0)

        fail_res = run_cli(repo_a, "fail", "T01", "--agent", "ag-a", "--reason", "retry me", now="2026-12-03T10:00:40Z")
        self.assertEqual(fail_res.returncode, 0, msg=fail_res.stderr)
        self.assertFalse(wt.exists())

        c_a2 = run_cli(repo_a, "claim", "T01", "--agent", "ag-a2", now="2026-12-03T10:00:50Z")
        self.assertEqual(c_a2.returncode, 0, msg=c_a2.stderr)
        self.assertEqual(json.loads(c_a2.stdout)["attempt"], 2)
        self.assertTrue((wt / "src" / "a" / "wip.txt").is_file())
        self.assertIn("wip: partial progress", self._git(wt, "log", "--oneline").stdout)

        # Stale lease reaping synchronizes with GitBranchLeaseCoordinator
        reap = run_cli(repo_a, "reap-stale", now="2026-12-03T10:05:00Z")
        self.assertEqual(reap.returncode, 0, msg=reap.stderr)
        self.assertEqual(json.loads(reap.stdout)["reaped_count"], 1)
        from agent_harness.providers.git_branch_lease import GitBranchLeaseCoordinator  # noqa: PLC0415
        from agent_harness.core.ports import TaskStatus  # noqa: PLC0415

        lease = GitBranchLeaseCoordinator(repo_a, offline=True).get_lease("T01")
        self.assertIsNotNone(lease)
        self.assertEqual(lease.status, TaskStatus.FAILED)

    def test_verified_vs_merged_dependency_gating_in_git_worktree_mode(self) -> None:
        repo = self.tmp / "gate_repo"
        self._init_docs_board_repo(
            repo,
            {
                "T01": self._task_md("T01", owned=["src/a/**"]),
                "T02": self._task_md("T02", owned=["src/b/**"], depends_on=["T01"]),
            },
        )
        self.assertEqual(run_cli(repo, "claim", "T01", "--agent", "a1").returncode, 0)
        wt = repo / ".worktrees" / "T01"
        (wt / "src" / "a").mkdir(parents=True)
        (wt / "src" / "a" / "a.txt").write_text("ok\n", encoding="utf-8")
        self.assertEqual(self._git(wt, "add", "src/a/a.txt").returncode, 0)
        self.assertEqual(self._git(wt, "commit", "-q", "-m", "feat: a").returncode, 0)
        self.assertEqual(run_cli(repo, "verify", "T01", "--agent", "a1").returncode, 0)
        self.assertEqual(run_cli(repo, "complete", "T01", "--agent", "a1", "--summary", "done").returncode, 0)

        # T01 is verified (unmerged): T02 MUST stay locked in git_worktree + docs/tasks mode
        nxt_before = json.loads(run_cli(repo, "next", "--json").stdout)["ready_wave"]
        self.assertEqual(nxt_before, [])
        c2_before = run_cli(repo, "claim", "T02", "--agent", "a2")
        self.assertEqual(c2_before.returncode, 2)
        self.assertIn("unmet dependencies", c2_before.stderr)

        # After merge lands T01 on main, T02 unlocks immediately
        m1 = run_cli(repo, "merge", "T01")
        self.assertEqual(m1.returncode, 0, msg=m1.stderr)
        nxt_after = [t["id"] for t in json.loads(run_cli(repo, "next", "--json").stdout)["ready_wave"]]
        self.assertEqual(nxt_after, ["T02"])
        self.assertEqual(run_cli(repo, "claim", "T02", "--agent", "a2").returncode, 0)


class TestT59CapabilityGateCli(unittest.TestCase):
    """T59: 2D capability x effort gate (--session, --allow-overcost, --grant, transcript & 3-stage escalation) in cli.py."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-t59-test-")).resolve()
        self._init_board(
            self.tmp,
            {
                "T01": ("L1", ["src/a/**"]),
                "T02": ("L3", ["src/b/**"]),
                "T03": ("L5", ["src/c/**"]),
            },
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
        strip = {
            "HARNESS_STATE_DIR",
            "HARNESS_SESSION",
            "HARNESS_SESSION_MODEL",
            "HARNESS_SESSION_EFFORT",
            "HARNESS_TRANSCRIPT_PATH",
            "HARNESS_ALLOW_OVERCOST",
            "HARNESS_GRANT_SECRET",
            "HARNESS_LOCAL_CONFIG",
            "HARNESS_CONVERSATION_ID",
            "HARNESS_BRAIN_DIR",
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_BRAIN_DIR",
            "ANTIGRAVITY_ARTIFACT_DIR",
        }
        env = {k: v for k, v in os.environ.items() if k not in strip}
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
        if extra:
            env.update(extra)
        return env

    def _run(self, *args: str, now: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [*CLI_CMD, "--root", str(self.tmp)]
        if now:
            cmd.extend(["--now", now])
        cmd.extend(args)
        return subprocess.run(cmd, capture_output=True, text=True, env=self._clean_env(env))

    @staticmethod
    def _init_board(root: pathlib.Path, specs: dict[str, tuple[str, list[str]]]) -> None:
        (root / ".harness").mkdir(parents=True, exist_ok=True)
        (root / "docs" / "tasks").mkdir(parents=True, exist_ok=True)
        (root / "docs" / "plans").mkdir(parents=True, exist_ok=True)
        plan_lines = ["# Plan\n"]
        for tid, (cap_lvl, owned) in specs.items():
            owned_yaml = "\n".join(f'  - "{p}"' for p in owned)
            (root / "docs" / "tasks" / f"{tid}.md").write_text(
                f"---\n"
                f"id: {tid}\n"
                f'title: "Task {tid} ({cap_lvl})"\n'
                f"phase: phase-9\n"
                f"kind: feature\n"
                f"capability: {cap_lvl}\n"
                f"status: pending\n"
                f"depends_on: []\n"
                f"owned_paths:\n{owned_yaml}\n"
                f"readonly_paths: []\n"
                f"exclusive_resources: []\n"
                f"verify_commands:\n  - \"true\"\n"
                f"dod:\n  - \"{tid} ok\"\n"
                f"plan_doc: docs/plans/p9.md\n"
                f"max_iterations: 5\n"
                f"timeout_sec: 300\n"
                f"heartbeat_ttl_sec: 60\n"
                f"---\n\n# {tid}\n",
                encoding="utf-8",
            )
            plan_lines.append(f"## Task `{tid}` — Task {tid}\n")
        (root / "docs" / "plans" / "p9.md").write_text("\n".join(plan_lines), encoding="utf-8")

    def _write_local_selector_overrides(self) -> None:
        (self.tmp / ".harness" / "local.json").write_text(
            json.dumps(
                {
                    "capability": {
                        "selector_overrides": {
                            "claude_code": {
                                "tier_eco": {"model_class": "economy", "can_override_effort": True},
                                "tier_std": {"model_class": "standard", "can_override_effort": True},
                                "tier_top": {"model_class": "frontier", "can_override_effort": True},
                            },
                            "antigravity": {
                                "tier_lite": {
                                    "model_class": "economy",
                                    "fixed_effort": "low",
                                    "can_override_effort": False,
                                },
                                "tier_fast": {
                                    "model_class": "economy",
                                    "fixed_effort": "high",
                                    "can_override_effort": False,
                                },
                                "tier_deep": {
                                    "model_class": "standard",
                                    "fixed_effort": "high",
                                    "can_override_effort": False,
                                },
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

    def test_next_and_claim_capability_insufficient_cost_ceiling_and_allow_overcost(self) -> None:
        self._write_local_selector_overrides()
        # 1. Configured antigravity standard:medium can dispatch L1 (tier_lite) and L3 (inherit), but NOT L5.
        nxt = self._run("next", "--runtime", "antigravity", "--session", "standard:medium", "--json", now="2026-12-01T10:00:00Z")
        self.assertEqual(nxt.returncode, 0, msg=nxt.stderr)
        data = json.loads(nxt.stdout)
        ready_by_id = {t["id"]: t for t in data["ready_wave"]}
        self.assertEqual(set(ready_by_id), {"T01", "T02"})
        self.assertEqual(ready_by_id["T01"]["recommended_model"], "tier_lite")
        self.assertEqual(ready_by_id["T02"]["recommended_model"], "inherit")
        self.assertTrue(ready_by_id["T02"]["grant_id"].startswith("gr_"))
        blocked = {b["id"]: b for b in data["blocked_by_capability"]}
        self.assertEqual(set(blocked), {"T03"})
        self.assertEqual(blocked["T03"]["code"], "CAPABILITY_INSUFFICIENT")

        c_l5 = self._run("claim", "T03", "--agent", "ag-3", "--runtime", "antigravity", "--session", "standard:medium")
        self.assertEqual(c_l5.returncode, 2)
        self.assertIn("CAPABILITY_INSUFFICIENT", c_l5.stderr)

        # 2. Expensive generic inherit-only session (frontier:high) hits COST_CEILING_EXCEEDED on L1 and L3, passes L5.
        nxt_f = self._run("next", "--runtime", "generic", "--session", "frontier:high", "--json")
        self.assertEqual(nxt_f.returncode, 0, msg=nxt_f.stderr)
        df = json.loads(nxt_f.stdout)
        self.assertEqual([t["id"] for t in df["ready_wave"]], ["T03"])
        blocked_f = {b["id"]: b["code"] for b in df["blocked_by_capability"]}
        self.assertEqual(blocked_f, {"T01": "COST_CEILING_EXCEEDED", "T02": "COST_CEILING_EXCEEDED"})

        c_over = self._run("claim", "T01", "--agent", "ag-1", "--runtime", "generic", "--session", "frontier:high")
        self.assertEqual(c_over.returncode, 2)
        self.assertIn("COST_CEILING_EXCEEDED", c_over.stderr)

        # --allow-overcost overrides the ceiling on claim, and HARNESS_ALLOW_OVERCOST=1 works on next.
        nxt_over = self._run("next", "--runtime", "generic", "--session", "frontier:high", "--json", env={"HARNESS_ALLOW_OVERCOST": "1"})
        self.assertEqual(nxt_over.returncode, 0, msg=nxt_over.stderr)
        self.assertEqual({t["id"] for t in json.loads(nxt_over.stdout)["ready_wave"]}, {"T01", "T02", "T03"})

        c_ok = self._run("claim", "T01", "--agent", "ag-1", "--runtime", "generic", "--session", "frontier:high", "--allow-overcost")
        self.assertEqual(c_ok.returncode, 0, msg=c_ok.stderr)
        self.assertTrue(json.loads(c_ok.stdout)["claimed"])

    def test_unverified_inherit_blocked(self) -> None:
        nxt = self._run("next", "--runtime", "generic", "--session", "unknown", "--json")
        self.assertEqual(nxt.returncode, 0, msg=nxt.stderr)
        data = json.loads(nxt.stdout)
        self.assertEqual(data["ready_wave"], [])
        self.assertTrue(all(b["code"] == "INHERIT_UNVERIFIED" for b in data["blocked_by_capability"]))

        c = self._run("claim", "T01", "--agent", "ag-1", "--runtime", "generic", env={"HARNESS_SESSION_MODEL": "standard"})
        self.assertEqual(c.returncode, 2)
        self.assertIn("INHERIT_UNVERIFIED", c.stderr)

    def test_dispatch_grant_verification_drift_expiry_tamper_and_success(self) -> None:
        self._write_local_selector_overrides()
        t0 = "2026-12-01T10:00:00Z"
        nxt = self._run("next", "--runtime", "claude_code", "--session", "standard:high", "--json", now=t0)
        self.assertEqual(nxt.returncode, 0, msg=nxt.stderr)
        t02_item = next(t for t in json.loads(nxt.stdout)["ready_wave"] if t["id"] == "T02")
        grant_id = t02_item["grant_id"]
        grant_dict = t02_item["grant"]

        # Persisted grant file exists in <state-dir>/grants/T02.json
        gpath = state_dir_of(self.tmp) / "grants" / "T02.json"
        self.assertTrue(gpath.is_file())

        # Mid-session model switch -> SESSION_DRIFT_DETECTED (exit 2)
        drift = self._run(
            "claim", "T02", "--agent", "ag-2", "--runtime", "claude_code",
            "--session", "economy:low", "--grant", grant_id, now="2026-12-01T10:00:10Z",
        )
        self.assertEqual(drift.returncode, 2)
        self.assertIn("SESSION_DRIFT_DETECTED", drift.stderr)

        # Expired grant (> 120s TTL) -> GRANT_EXPIRED (exit 2)
        expired = self._run(
            "claim", "T02", "--agent", "ag-2", "--runtime", "claude_code",
            "--session", "standard:high", "--grant", grant_id, now="2026-12-01T10:05:00Z",
        )
        self.assertEqual(expired.returncode, 2)
        self.assertIn("GRANT_EXPIRED", expired.stderr)

        # Tampered inline JSON grant -> GRANT_INVALID_SIGNATURE (exit 2)
        tampered = dict(grant_dict, selector="tier_top")
        bad_sig = self._run(
            "claim", "T02", "--agent", "ag-2", "--runtime", "claude_code",
            "--session", "standard:high", "--grant", json.dumps(tampered), now="2026-12-01T10:00:20Z",
        )
        self.assertEqual(bad_sig.returncode, 2)
        self.assertIn("GRANT_INVALID_SIGNATURE", bad_sig.stderr)

        # Task mismatch -> GRANT_TASK_MISMATCH (exit 2)
        mismatch = self._run(
            "claim", "T01", "--agent", "ag-1", "--runtime", "claude_code",
            "--session", "standard:high", "--grant", json.dumps(grant_dict), now="2026-12-01T10:00:20Z",
        )
        self.assertEqual(mismatch.returncode, 2)
        self.assertIn("GRANT_TASK_MISMATCH", mismatch.stderr)

        # Unchanged live session within TTL -> claim succeeds (exit 0)
        ok = self._run(
            "claim", "T02", "--agent", "ag-2", "--runtime", "claude_code",
            "--session", "standard:high", "--grant", grant_id, now="2026-12-01T10:00:30Z",
        )
        self.assertEqual(ok.returncode, 0, msg=ok.stderr)
        cdata = json.loads(ok.stdout)
        self.assertEqual(cdata["lease"]["grant_id"], grant_id)
        self.assertEqual(cdata["lease"]["selector"], "tier_std")

    def test_transcript_env_overrides_declared_session_model(self) -> None:
        tp = self.tmp / "transcript.jsonl"
        tp.write_text(json.dumps({"model": "mini-model", "reasoning_effort": "low"}) + "\n", encoding="utf-8")

        nxt = self._run(
            "next", "--runtime", "generic", "--session", "ultra-model:high", "--json",
            env={"HARNESS_TRANSCRIPT_PATH": str(tp)},
        )
        self.assertEqual(nxt.returncode, 0, msg=nxt.stderr)
        data = json.loads(nxt.stdout)
        self.assertEqual(data["session"]["session_source"], "transcript")
        self.assertEqual(data["session"]["parent_model"], "mini-model")
        self.assertEqual([t["id"] for t in data["ready_wave"]], ["T01"])
        self.assertEqual({b["id"] for b in data["blocked_by_capability"]}, {"T02", "T03"})

        c = self._run(
            "claim", "T02", "--agent", "ag-2", "--runtime", "generic", "--session", "ultra-model:high",
            env={"HARNESS_TRANSCRIPT_PATH": str(tp)},
        )
        self.assertEqual(c.returncode, 2)
        self.assertIn("CAPABILITY_INSUFFICIENT", c.stderr)

    def test_dispatch_prompt_three_stage_cognitive_escalation_and_status(self) -> None:
        # Without menu/overrides, status falls back cleanly to universal `inherit`.
        st_default = self._run("status")
        self.assertEqual(st_default.returncode, 0, msg=st_default.stderr)
        self.assertIn("`inherit`", st_default.stdout)

        self._write_local_selector_overrides()
        # Stage 1 (attempt 1, L3)
        dp1 = self._run("dispatch-prompt", "T02", "--runtime", "claude_code", "--session", "standard:high", now="2026-12-01T10:00:00Z")
        self.assertEqual(dp1.returncode, 0, msg=dp1.stderr)
        self.assertIn("Escalation Stage 1/3: Direct", dp1.stdout)
        self.assertIn("`tier_std`", dp1.stdout)
        self.assertIn("--grant gr_", dp1.stdout)

        # Blocked dispatch-prompt on insufficient session exits 2
        dp_blk = self._run("dispatch-prompt", "T03", "--runtime", "antigravity", "--session", "standard:medium")
        self.assertEqual(dp_blk.returncode, 2)
        self.assertIn("CAPABILITY_INSUFFICIENT", dp_blk.stderr)

        # Claim + fail attempt 1 -> escalates L3 -> L4, stage 2 (Diagnostic)
        self.assertEqual(self._run("claim", "T02", "--agent", "a1", "--runtime", "claude_code").returncode, 0)
        f1 = self._run("fail", "T02", "--agent", "a1", "--reason", "unit test assertion failed", "--error-sig", "E_ASSERT")
        self.assertEqual(f1.returncode, 0, msg=f1.stderr)
        f1_data = json.loads(f1.stdout)
        self.assertEqual(f1_data["next_capability"], "L4")
        self.assertEqual(f1_data["escalation"]["stage"], 2)
        self.assertEqual(f1_data["escalation"]["mode"], "diagnostic")

        dp2 = self._run("dispatch-prompt", "T02", "--runtime", "claude_code")
        self.assertEqual(dp2.returncode, 0, msg=dp2.stderr)
        self.assertIn("Escalation Stage 2/3: Diagnostic + Diff/Stderr", dp2.stdout)
        self.assertIn("E_ASSERT", dp2.stdout)

        # Claim + fail attempt 2 -> escalates L4 -> L5 (claude_code -> tier_top, antigravity -> inherit), stage 3 (Surgical Containment)
        self.assertEqual(self._run("claim", "T02", "--agent", "a2", "--runtime", "claude_code").returncode, 0)
        f2 = self._run("fail", "T02", "--agent", "a2", "--reason", "still failing", "--error-sig", "E_ASSERT")
        self.assertEqual(f2.returncode, 0, msg=f2.stderr)
        f2_data = json.loads(f2.stdout)
        self.assertEqual(f2_data["next_capability"], "L5")
        self.assertEqual(f2_data["next_models"]["claude_code"], "tier_top")
        self.assertEqual(f2_data["next_models"]["antigravity"], "inherit")
        self.assertEqual(f2_data["escalation"]["stage"], 3)
        self.assertEqual(f2_data["escalation"]["mode"], "surgical_containment")

        dp3 = self._run("dispatch-prompt", "T02", "--runtime", "claude_code")
        self.assertEqual(dp3.returncode, 0, msg=dp3.stderr)
        self.assertIn("Escalation Stage 3/3: Surgical Containment", dp3.stdout)
        self.assertIn("`tier_top`", dp3.stdout)

        # Status renders configured selectors (tier_eco/tier_top, tier_lite/inherit)
        st = self._run("status")
        self.assertEqual(st.returncode, 0, msg=st.stderr)
        self.assertIn("`tier_eco`", st.stdout)
        self.assertIn("`tier_lite`", st.stdout)
        self.assertIn("`tier_top`", st.stdout)


class TestV207WorkflowsItemsGuideAndSetupCli(unittest.TestCase):
    """V2-07: End-to-end CLI tests for workflow, item, guide, approval modes, reclassify, and two-phase setup."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-harness-v207-")).resolve()
        self.xdg_cfg = self.tmp / "xdg_config"
        self.xdg_data = self.tmp / "xdg_data"
        self.fake_home = self.tmp / "fake_home"
        self.xdg_cfg.mkdir()
        self.xdg_data.mkdir()
        self.fake_home.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _iso_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        base = {
            "XDG_CONFIG_HOME": str(self.xdg_cfg),
            "XDG_DATA_HOME": str(self.xdg_data),
            "HOME": str(self.fake_home),
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        if extra:
            base.update(extra)
        return _cli_env(base)

    def _git(self, cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            env=self._iso_env(),
        )

    def _cli(self, root: pathlib.Path, *args: str, now: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [*CLI_CMD, "--root", str(root)]
        if now:
            cmd.extend(["--now", now])
        cmd.extend(args)
        return subprocess.run(cmd, capture_output=True, text=True, env=self._iso_env())

    def _init_repo(self, name: str, *, with_ci: bool = False) -> pathlib.Path:
        repo = self.tmp / name
        repo.mkdir()
        self.assertEqual(self._git(repo, "init", "-q", "-b", "main").returncode, 0)
        (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        if with_ci:
            wf_dir = repo / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "ci.yml").write_text("name: CI\non: [push]\n", encoding="utf-8")
        self.assertEqual(self._git(repo, "add", ".").returncode, 0)
        self.assertEqual(self._git(repo, "commit", "-q", "-m", "initial commit").returncode, 0)
        return repo

    def test_workflow_crud_edit_migrate_diagram_live_and_insights(self) -> None:
        repo = self._init_repo("wf-crud-repo")

        # Initial setup using tracked profile + dev-standard preset
        setup_res = self._cli(
            repo, "setup",
            "--profile", "in-repo-tracked",
            "--preset", "dev-standard",
            "--enforcement", "strict",
            "--approval-mode", "chat_or_cli",
            "--delivery", "pull-request",
            "--verification", "local",
            "--non-interactive",
            "--json",
        )
        self.assertEqual(setup_res.returncode, 0, msg=setup_res.stderr)

        # workflow list
        lst = self._cli(repo, "workflow", "list", "--json")
        self.assertEqual(lst.returncode, 0, msg=lst.stderr)
        lst_data = json.loads(lst.stdout)
        self.assertEqual([w["workflow_id"] for w in lst_data["workflows"]], ["dev-standard"])
        self.assertIn("product-full", lst_data["presets"])

        # workflow add via preset and via --from-file
        add_pf = self._cli(repo, "workflow", "add", "feature", "--preset", "product-full", "--json")
        self.assertEqual(add_pf.returncode, 0, msg=add_pf.stderr)
        self.assertEqual(json.loads(add_pf.stdout)["workflow_id"], "feature")

        custom_json = self.tmp / "custom_wf.json"
        custom_json.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "workflow_id": "ignored-id",
                    "version": 1,
                    "description": "Custom 2-stage flow",
                    "applies_to": ["custom"],
                    "stages": [
                        {"id": "draft", "name": "Draft", "actor": "orchestrator", "next": "review"},
                        {
                            "id": "review",
                            "name": "Review",
                            "actor": "human",
                            "optional": True,
                            "next": "done",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        add_file = self._cli(repo, "workflow", "add", "custom-flow", "--from-file", str(custom_json), "--json")
        self.assertEqual(add_file.returncode, 0, msg=add_file.stderr)
        self.assertEqual(json.loads(add_file.stdout)["workflow_id"], "custom-flow")

        # Start an item on custom-flow v1 before editing so we can test grandfather + migrate
        st_item = self._cli(
            repo, "item", "start",
            "--id", "I01",
            "--title", "Custom item 1",
            "--workflow", "custom-flow",
            "--json",
        )
        self.assertEqual(st_item.returncode, 0, msg=st_item.stderr)

        # workflow edit: add stage, set delivery & verification -> bumps v1 -> v2
        ed1 = self._cli(
            repo, "workflow", "edit", "custom-flow",
            "--add-stage", "qa_check",
            "--name", "QA Check",
            "--actor", "worker",
            "--after", "draft",
            "--set-delivery", "branch-only",
            "--set-verification", "hybrid",
            "--json",
        )
        self.assertEqual(ed1.returncode, 0, msg=ed1.stderr)
        ed1_data = json.loads(ed1.stdout)
        self.assertEqual(ed1_data["previous_version"], 1)
        self.assertEqual(ed1_data["version"], 2)
        self.assertEqual(ed1_data["active_items_on_previous_versions"], ["I01"])
        self.assertEqual([s["id"] for s in ed1_data["workflow"]["stages"]], ["draft", "qa_check", "review"])

        # workflow show --version 1 still returns immutable v1 snapshot
        show_v1 = self._cli(repo, "workflow", "show", "custom-flow", "--version", "1", "--json")
        self.assertEqual(show_v1.returncode, 0, msg=show_v1.stderr)
        show_v1_data = json.loads(show_v1.stdout)
        self.assertEqual(show_v1_data["version"], 1)
        self.assertEqual(show_v1_data["available_versions"], [1, 2])
        self.assertEqual([s["id"] for s in show_v1_data["stages"]], ["draft", "review"])

        # workflow edit --remove-stage -> bumps v2 -> v3 (removing 'draft' so migrate tests --map)
        ed2 = self._cli(repo, "workflow", "edit", "custom-flow", "--remove-stage", "draft", "--json")
        self.assertEqual(ed2.returncode, 0, msg=ed2.stderr)
        self.assertEqual(json.loads(ed2.stdout)["version"], 3)

        # workflow migrate with --policy grandfather keeps I01 on v1
        mig_gf = self._cli(
            repo, "workflow", "migrate", "custom-flow",
            "--to-version", "3",
            "--policy", "grandfather",
            "--json",
        )
        self.assertEqual(mig_gf.returncode, 0, msg=mig_gf.stderr)
        gf_data = json.loads(mig_gf.stdout)
        self.assertEqual(gf_data["grandfathered"], ["I01"])
        self.assertEqual(gf_data["migrated"], [])

        # workflow migrate with --policy migrate and explicit --map draft=qa_check moves I01 to v3
        mig_do = self._cli(
            repo, "workflow", "migrate", "custom-flow",
            "--to-version", "3",
            "--policy", "migrate",
            "--map", "draft=qa_check",
            "--include-earlier", "skip",
            "--json",
        )
        self.assertEqual(mig_do.returncode, 0, msg=mig_do.stderr)
        mig_data = json.loads(mig_do.stdout)
        self.assertEqual(mig_data["migrated"], ["I01"])

        # Advance I01 past qa_check, then test workflow diagram --live + --out
        adv1 = self._cli(repo, "item", "advance", "I01", "--json")
        self.assertEqual(adv1.returncode, 0, msg=adv1.stderr)
        self.assertEqual(json.loads(adv1.stdout)["to_stage"], "review")

        diag_live = self._cli(repo, "workflow", "diagram", "custom-flow", "--item", "I01", "--live")
        self.assertEqual(diag_live.returncode, 0, msg=diag_live.stderr)
        self.assertIn("flowchart TD", diag_live.stdout)
        self.assertIn(":::done", diag_live.stdout)
        self.assertIn(":::active", diag_live.stdout)
        self.assertIn("classDef active", diag_live.stdout)

        out_md = repo / "docs" / "CUSTOM_WF.md"
        diag_out = self._cli(
            repo, "workflow", "diagram", "custom-flow", "--item", "I01", "--live", "--out", str(out_md),
        )
        self.assertEqual(diag_out.returncode, 0, msg=diag_out.stderr)
        self.assertTrue(out_md.is_file())
        md_text = out_md.read_text(encoding="utf-8")
        self.assertIn("```mermaid", md_text)
        self.assertIn("Live Work Item Status", md_text)

        # Skip optional 'review' stage twice across 2 items to trigger workflow insights
        sk1 = self._cli(repo, "item", "advance", "I01", "--skip", "--skip-reason", "trivial", "--json")
        self.assertEqual(sk1.returncode, 0, msg=sk1.stderr)
        self.assertTrue(json.loads(sk1.stdout)["skipped"])

        self.assertEqual(
            self._cli(repo, "item", "start", "--id", "I02", "--title", "Custom 2", "--workflow", "custom-flow").returncode,
            0,
        )
        self.assertEqual(self._cli(repo, "item", "advance", "I02").returncode, 0)
        self.assertEqual(self._cli(repo, "item", "advance", "I02", "--skip", "--skip-reason", "trivial").returncode, 0)

        ins = self._cli(repo, "workflow", "insights", "--min-occurrences", "2", "--json")
        self.assertEqual(ins.returncode, 0, msg=ins.stderr)
        ins_data = json.loads(ins.stdout)
        self.assertFalse(ins_data["mutated"])
        self.assertGreaterEqual(ins_data["counts"]["skipped_stage"], 1)
        self.assertEqual(ins_data["suggestions"][0]["stage_id"], "review")

    def test_item_auto_advance_attest_approve_modes_reject_reclassify_and_guide(self) -> None:
        repo = self._init_repo("item-lifecycle-repo")

        # Setup with chat_or_cli approval mode first
        self.assertEqual(
            self._cli(
                repo, "setup",
                "--profile", "in-repo-tracked",
                "--preset", "dev-standard",
                "--approval-mode", "chat_or_cli",
                "--non-interactive",
                "--json",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._cli(repo, "workflow", "add", "product-full", "--preset", "product-full", "--json").returncode,
            0,
        )
        self.assertEqual(
            self._cli(repo, "workflow", "add", "hybrid-research", "--preset", "hybrid-research", "--json").returncode,
            0,
        )

        # 1. item start --auto classifies bugfix request -> dev-standard
        auto_bug = self._cli(
            repo, "item", "start",
            "--id", "F01",
            "--title", "Fix login crash bug",
            "--request", "Urgent bugfix for regression crash in login handler",
            "--auto",
            "--json",
        )
        self.assertEqual(auto_bug.returncode, 0, msg=auto_bug.stderr)
        auto_data = json.loads(auto_bug.stdout)
        self.assertEqual(auto_data["item"]["workflow_id"], "dev-standard")
        self.assertEqual(auto_data["classification"]["workflow_id"], "dev-standard")

        # guide <ITEM_ID> renders WorkItem brief including scope_guard checklist
        g_item_json = self._cli(repo, "guide", "F01", "--json")
        self.assertEqual(g_item_json.returncode, 0, msg=g_item_json.stderr)
        g_item = json.loads(g_item_json.stdout)
        self.assertEqual(g_item["kind"], "work_item")
        self.assertEqual(g_item["stage"]["id"], "triage")
        self.assertTrue(g_item["scope_guard"]["checklist"])
        self.assertIn("item advance F01", g_item["next_command"])

        g_item_txt = self._cli(repo, "guide", "F01")
        self.assertEqual(g_item_txt.returncode, 0, msg=g_item_txt.stderr)
        self.assertIn("Scope Guard Checklist", g_item_txt.stdout)

        # Advancing triage fails before plan file exists, passes once plan file exists
        fail_adv = self._cli(repo, "item", "advance", "F01", "--json")
        self.assertEqual(fail_adv.returncode, 1)
        self.assertFalse(json.loads(fail_adv.stdout)["advanced"])

        plan_file = repo / "docs" / "plans" / "F01.md"
        plan_file.parent.mkdir(parents=True, exist_ok=True)
        plan_file.write_text("# Plan F01\n", encoding="utf-8")
        ok_adv = self._cli(repo, "item", "advance", "F01", "--json")
        self.assertEqual(ok_adv.returncode, 0, msg=ok_adv.stderr)
        self.assertEqual(json.loads(ok_adv.stdout)["to_stage"], "plan_tasks")

        # 2. Reclassify F01 from dev-standard -> product-full preserving completed context & inserting missing stages
        reclass = self._cli(
            repo, "item", "reclassify", "F01",
            "--to", "product-full",
            "--reason", "Fix requires breaking public API and UX redesign",
            "--json",
        )
        self.assertEqual(reclass.returncode, 0, msg=reclass.stderr)
        rec_data = json.loads(reclass.stdout)
        self.assertEqual(rec_data["workflow_id"], "product-full")
        self.assertEqual(rec_data["to_stage"], "requirements")

        show_f01 = json.loads(self._cli(repo, "item", "show", "F01", "--json").stdout)
        self.assertIn("triage", show_f01["completed_stages"])
        self.assertEqual(show_f01["current_stage"], "requirements")

        # Progress F01 through requirements -> architecture -> skip prototype -> human_approval
        req_file = repo / "docs" / "requirements" / "F01.md"
        req_file.parent.mkdir(parents=True, exist_ok=True)
        req_file.write_text("# Requirements F01\n", encoding="utf-8")
        self.assertEqual(self._cli(repo, "item", "advance", "F01").returncode, 0)

        arch_file = repo / "docs" / "architecture" / "F01.md"
        arch_file.parent.mkdir(parents=True, exist_ok=True)
        arch_file.write_text("# Architecture F01\n", encoding="utf-8")
        self.assertEqual(self._cli(repo, "item", "advance", "F01").returncode, 0)

        # Skip optional prototype stage
        self.assertEqual(
            self._cli(repo, "item", "advance", "F01", "--skip", "--skip-reason", "API-only change").returncode,
            0,
        )
        self.assertEqual(json.loads(self._cli(repo, "item", "show", "F01", "--json").stdout)["current_stage"], "human_approval")

        # 3. Approve in chat_or_cli mode allows --via chat
        appr_chat = self._cli(repo, "item", "approve", "F01", "--via", "chat", "--note", "LGTM in chat", "--json")
        self.assertEqual(appr_chat.returncode, 0, msg=appr_chat.stderr)
        self.assertTrue(json.loads(appr_chat.stdout)["approved"])

        # Reject from human_approval rolls back to on_reject target ('requirements')
        rej = self._cli(repo, "item", "reject", "F01", "--reason", "Need edge cases", "--json")
        self.assertEqual(rej.returncode, 0, msg=rej.stderr)
        self.assertEqual(json.loads(rej.stdout)["to_stage"], "requirements")

        # Advance back to human_approval
        req_file.write_text("# Requirements F01 v2\n", encoding="utf-8")
        self.assertEqual(self._cli(repo, "item", "advance", "F01").returncode, 0)
        self.assertEqual(self._cli(repo, "item", "advance", "F01").returncode, 0)
        self.assertEqual(self._cli(repo, "item", "advance", "F01", "--skip", "--skip-reason", "still API-only").returncode, 0)

        # 4. Switch config.json human_approval.mode to cli_only -> --via chat MUST be rejected (exit 2), --via cli succeeds!
        reconf = self._cli(
            repo, "setup",
            "--profile", "in-repo-tracked",
            "--preset", "dev-standard",
            "--approval-mode", "cli_only",
            "--reconfigure",
            "--non-interactive",
            "--json",
        )
        self.assertEqual(reconf.returncode, 0, msg=reconf.stderr)

        g_cli_only = json.loads(self._cli(repo, "guide", "F01", "--json").stdout)
        self.assertEqual(g_cli_only["approval_mode"], "cli_only")
        self.assertIn("--via cli", g_cli_only["next_command"])

        appr_chat_blocked = self._cli(repo, "item", "approve", "F01", "--via", "chat", "--note", "try chat")
        self.assertEqual(appr_chat_blocked.returncode, 2)
        self.assertIn("cli_only", appr_chat_blocked.stderr)

        appr_cli_ok = self._cli(repo, "item", "approve", "F01", "--via", "cli", "--note", "Approved via CLI", "--json")
        self.assertEqual(appr_cli_ok.returncode, 0, msg=appr_cli_ok.stderr)
        adv_after_appr = self._cli(repo, "item", "advance", "F01", "--json")
        self.assertEqual(adv_after_appr.returncode, 0, msg=adv_after_appr.stderr)
        self.assertEqual(json.loads(adv_after_appr.stdout)["to_stage"], "plan_tasks")

        # 5. Test --attest on hybrid-research MCP artifact gate
        res_start = self._cli(
            repo, "item", "start",
            "--id", "R01",
            "--title", "Chapter 1 benchmark",
            "--workflow", "hybrid-research",
            "--json",
        )
        self.assertEqual(res_start.returncode, 0, msg=res_start.stderr)
        outline = repo / "docs" / "chapters" / "R01-outline.md"
        outline.parent.mkdir(parents=True, exist_ok=True)
        outline.write_text("# Outline\n", encoding="utf-8")
        adv_att = self._cli(
            repo, "item", "advance", "R01",
            "--attest", "mcp://overleaf/project/thesis/outline-R01=Synced outline v1",
            "--json",
        )
        self.assertEqual(adv_att.returncode, 0, msg=adv_att.stderr)
        self.assertEqual(json.loads(adv_att.stdout)["to_stage"], "experiment")

        # item list lists both items
        it_list = json.loads(self._cli(repo, "item", "list", "--json").stdout)
        self.assertEqual({it["item_id"] for it in it_list["items"]}, {"F01", "R01"})

        # 6. guide <TASK_ID> works for Level 2 Tasks as well
        add_t = self._cli(
            repo, "add-task",
            "--id", "T01",
            "--title", "Implement feature module",
            "--plan-doc", "docs/plans/F01.md",
            "--owned", "src/app.py",
            "--verify", "true",
            "--dod", "Module implemented",
        )
        self.assertEqual(add_t.returncode, 0, msg=add_t.stderr)

        g_task_json = self._cli(repo, "guide", "T01", "--json")
        self.assertEqual(g_task_json.returncode, 0, msg=g_task_json.stderr)
        g_task = json.loads(g_task_json.stdout)
        self.assertEqual(g_task["kind"], "task")
        self.assertEqual(g_task["task_id"], "T01")
        self.assertEqual(g_task["owned_paths"], ["src/app.py"])
        self.assertIn("claim T01", g_task["next_command"])
        self.assertTrue(g_task["scope_guard"]["checklist"])

        g_task_txt = self._cli(repo, "guide", "T01")
        self.assertEqual(g_task_txt.returncode, 0, msg=g_task_txt.stderr)
        self.assertIn("Guide — Task T01", g_task_txt.stdout)

    def test_setup_non_interactive_stealth_zero_git_pollution_and_explicit_choices(self) -> None:
        repo = self._init_repo("setup-stealth-repo", with_ci=True)

        # Stealth setup (in-repo-untracked) without explicit --delivery / --verification
        res = self._cli(
            repo, "setup",
            "--profile", "in-repo-untracked",
            "--preset", "minimal",
            "--enforcement", "advisory",
            "--approval-mode", "cli_only",
            "--non-interactive",
            "--json",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)

        # Phase 1 inspection ran and detected CI + python stack
        self.assertIn("python", data["phase1_inspection"]["stacks"]["detected"])
        self.assertIn("github_actions", data["phase1_inspection"]["ci"]["providers"])

        # Phase 2 surfaced explicit delivery & verification choices + notices (never hidden)
        self.assertEqual(data["phase2_choices"]["storage_profile"]["value"], "in-repo-untracked")
        self.assertEqual(data["phase2_choices"]["approval_mode"]["value"], "cli_only")
        self.assertEqual(data["phase2_choices"]["delivery"]["strategy"], "local-merge")
        self.assertEqual(data["phase2_choices"]["verification"]["mode"], "local")
        self.assertTrue(data["explicit_notices"])

        # Mermaid preview generated and WORKFLOW.md written inside .harness/ (stealth-safe)
        self.assertIn("flowchart TD", data["mermaid_preview"])
        wf_md = pathlib.Path(data["workflow_md_path"])
        self.assertTrue(wf_md.is_file())
        self.assertEqual(wf_md, (repo / ".harness" / "WORKFLOW.md").resolve())
        self.assertFalse((repo / "docs" / "WORKFLOW.md").exists())

        # ZERO Git pollution in stealth mode!
        git_st = self._git(repo, "status", "--porcelain")
        self.assertEqual(git_st.stdout.strip(), "", msg=f"Stealth setup polluted git status:\n{git_st.stdout}")


if __name__ == "__main__":
    unittest.main()
