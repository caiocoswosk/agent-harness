#!/usr/bin/env python3
"""
End-to-end tests for T52: drive `cli.py run-task` / `cli.py run-wave` as real subprocesses against
a hermetic temp repo (bare origin + docs/tasks board) using a scripted runner via HARNESS_RUNNER_CMD.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
PKG_DIR = SRC_DIR / "agent_harness"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}

# Scripted "agent": writes each owned file, commits on the task branch, then (like a real agent)
# renews the git lease through the coordinator. Tasks listed in E2E_FAIL_TASKS exit non-zero.
RUNNER_SCRIPT = textwrap.dedent(
    """\
    import json, os, pathlib, subprocess, sys
    tid = os.environ["HARNESS_TASK_ID"]
    if tid in os.environ.get("E2E_FAIL_TASKS", "").split(","):
        sys.stderr.write("scripted failure for " + tid + "\\n")
        sys.exit(3)
    wt = pathlib.Path(os.environ["HARNESS_WORKTREE"])
    for rel in json.loads(os.environ["HARNESS_OWNED_PATHS"]):
        (wt / rel).write_text("done by " + os.environ["HARNESS_AGENT_ID"] + "\\n")
    if os.environ.get("E2E_STRAY") == tid:
        (wt / "stray.txt").write_text("outside owned_paths\\n")
    if os.environ.get("E2E_SKIP_WRITE") == tid:
        for rel in json.loads(os.environ["HARNESS_OWNED_PATHS"]):
            (wt / rel).unlink()
    subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "feat: " + tid], cwd=wt, check=True)
    """
)


def git(cwd: pathlib.Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def task_md(tid: str, owned: str, status: str = "pending") -> str:
    return textwrap.dedent(
        f"""\
        ---
        id: {tid}
        title: "Synthetic {tid}"
        phase: phase-x
        kind: chore
        capability: L3
        status: {status}
        depends_on: []
        owned_paths:
          - "{owned}"
        readonly_paths: []
        exclusive_resources: []
        verify_commands:
          - "test -s {owned}"
        dod:
          - "file exists"
        request: "e2e"
        plan_doc: null
        merge_commit: null
        max_iterations: 10
        timeout_sec: 60
        heartbeat_ttl_sec: 120
        metadata:
          isolation: auto
          max_attempts: 3
        ---

        # {tid}
        """
    )


class RunnerE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name).resolve()
        self.origin = base / "origin.git"
        self.repo = base / "repo"
        git(base, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(base, "init", "-q", "-b", "main", str(self.repo))
        git(self.repo, "remote", "add", "origin", str(self.origin))
        (self.repo / ".harness").mkdir()
        (self.repo / ".gitignore").write_text(".worktrees/\n__pycache__/\n.harness/state.json\n"
                                              ".harness/events.jsonl\n.harness/STATUS.md\n"
                                              ".harness/receipts/\n.harness/.secret*\n.harness/*.lock\n")
        tasks = self.repo / "docs" / "tasks"
        tasks.mkdir(parents=True)
        for tid, owned in (("E1", "e1.txt"), ("E2", "e2.txt"), ("E3", "e3.txt")):
            (tasks / f"{tid}.md").write_text(task_md(tid, owned))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        git(self.repo, "push", "-q", "origin", "main")
        self.runner = base / "runner.py"
        self.runner.write_text(RUNNER_SCRIPT)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cli(self, *args: str, fail_tasks: str = "", timeout: int = 90, **extra_env: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **GIT_ENV}
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
        env["HARNESS_RUNNER_CMD"] = f"{sys.executable} {self.runner}"
        env["E2E_FAIL_TASKS"] = fail_tasks
        env.update(extra_env)
        for key in ("HARNESS_RUNTIME",):
            env.pop(key, None)
        return subprocess.run(
            [sys.executable, "-m", "agent_harness", "--root", str(self.repo), *args],
            capture_output=True, text=True, env=env, timeout=timeout, cwd=str(self.repo),
        )

    def leases(self) -> dict[str, dict[str, object]]:
        out = {}
        for t in ("E1", "E2", "E3"):
            res = subprocess.run(
                [sys.executable, "-c",
                 "import sys, json; sys.path.insert(0, sys.argv[1]);"
                 "from agent_harness.providers.git_branch_lease import GitBranchLeaseCoordinator as C;"
                 "import pathlib; l = C(pathlib.Path(sys.argv[2]), offline=True).get_lease(sys.argv[3]);"
                 "print(json.dumps(None if l is None else {'status': l.status.value, 'attempt': l.attempt, 'agent': l.agent_id}))",
                 str(SRC_DIR), str(self.repo), t],
                capture_output=True, text=True, env={**os.environ, **GIT_ENV},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out[t] = json.loads(res.stdout)
        return out

    def board_status(self, tid: str) -> str:
        text = (self.repo / "docs" / "tasks" / f"{tid}.md").read_text()
        return next(l.split(":", 1)[1].strip() for l in text.splitlines() if l.startswith("status:"))

    def state_dir(self) -> pathlib.Path:
        res = self.cli("state-dir")
        self.assertEqual(res.returncode, 0, res.stderr)
        return pathlib.Path(res.stdout.strip())

    def state_tasks(self) -> dict[str, dict[str, object]]:
        path = self.state_dir() / "state.json"
        return json.loads(path.read_text()).get("tasks", {}) if path.exists() else {}

    def state_json_active_leases(self) -> list[str]:
        """Runner-driven tasks must leave no in_progress lease in state.json once they finish."""
        return [t for t, v in self.state_tasks().items() if v.get("lease") or v.get("status") == "in_progress"]

    def _result(self, res: subprocess.CompletedProcess[str]) -> object:
        return json.loads(res.stdout)

    def _assert_signed_passing(self, receipt_repr: str, task_id: str) -> None:
        self.assertIn("passed=True", receipt_repr)
        self.assertNotIn("hmac_sha256=''", receipt_repr)
        self.assertIn(f"task_id='{task_id}'", receipt_repr)

    def _verify_signature(self, receipt_repr: str) -> None:
        """Re-verify the HMAC in a fresh process using the repo's secret."""
        code = (
            "import sys, re, pathlib; sys.path.insert(0, sys.argv[1]);"
            "from agent_harness.core import security as s; from agent_harness.core.ports import VerificationReceipt as R;"
            "r = eval(sys.argv[3], {'VerificationReceipt': R});"
            "k = s.load_or_create_secret(pathlib.Path(sys.argv[2]));"
            "sys.exit(0 if s.receipt_signature_valid(r, k) else 9)"
        )
        res = subprocess.run([sys.executable, "-c", code, str(SRC_DIR), str(self.repo), receipt_repr],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_run_task_success(self) -> None:
        res = self.cli("run-task", "E1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        out = self._result(res)
        self.assertEqual(out["status"], "verified")
        self._assert_signed_passing(out["receipt"], "E1")
        self._verify_signature(out["receipt"])
        wt = self.repo / ".worktrees" / "E1"
        self.assertEqual((wt / "e1.txt").read_text(), "done by generic-e1-att1\n")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        log = git(self.repo, "log", "--format=%s", "task/e1")
        self.assertIn("feat: E1", log)
        lease = self.leases()["E1"]
        self.assertEqual(lease["status"], "verified")
        self.assertEqual(lease["agent"], out["agent_id"])
        # Other tasks untouched.
        self.assertIsNone(self.leases()["E2"])
        # T54: state.json is the source of truth -> done + receipt in the shared state dir, then mergeable.
        st = self.state_tasks()["E1"]
        self.assertEqual(st["status"], "done")
        self.assertIsNone(st["lease"])
        self.assertEqual(st["completed_worktree"]["branch"], "task/e1")
        receipt = json.loads((self.state_dir() / "receipts" / "E1-attempt-1.json").read_text())
        self.assertTrue(receipt["passed"])
        self.assertEqual(receipt["agent_id"], out["agent_id"])
        self.assertEqual(self.board_status("E1"), "verified")
        # A CLI claim must not re-provision (and clobber) the runner worktree of a done task.
        self.assertEqual(self.cli("claim", "E1", "--agent", "x").returncode, 2)
        merged = self.cli("merge", "E1")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertIn("feat: E1", git(self.repo, "log", "--format=%s", "main"))
        self.assertEqual(self.board_status("E1"), "merged")

    def test_run_wave_runs_all_disjoint_tasks(self) -> None:
        res = self.cli("run-wave")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        results = {r["task_id"]: r for r in json.loads(res.stdout)}
        self.assertEqual(set(results), {"E1", "E2", "E3"})
        leases = self.leases()
        for tid, r in results.items():
            self.assertEqual(r["status"], "verified", r)
            self._assert_signed_passing(r["receipt"], tid)
            self._verify_signature(r["receipt"])
            self.assertEqual(leases[tid]["status"], "verified")
            self.assertEqual(leases[tid]["agent"], r["agent_id"])
            self.assertIn(f"feat: {tid}", git(self.repo, "log", "--format=%s", f"task/{tid.lower()}"))
            self.assertEqual(self.board_status(tid), "verified")
        self.assertFalse(self.state_json_active_leases())
        # A second wave must not re-dispatch verified tasks.
        again = self.cli("run-wave")
        self.assertEqual(json.loads(again.stdout), [])

    def test_failing_runner_escalates_and_retry_succeeds(self) -> None:
        res = self.cli("run-wave", fail_tasks="E2")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        out = {r["task_id"]: r for r in json.loads(res.stdout)}
        self.assertEqual(out["E1"]["status"], "verified")
        self.assertEqual(out["E2"]["status"], "failed")
        self.assertTrue(out["E2"]["escalated"])
        self.assertEqual(out["E2"]["returncode"], 3)
        self.assertIn("scripted failure", out["E2"]["error"])
        leases = self.leases()
        self.assertEqual(leases["E2"]["status"], "failed")
        self.assertEqual(self.board_status("E2"), "pending")
        self.assertEqual(self.board_status("E1"), "verified")
        self.assertEqual(leases["E1"]["status"], "verified")
        # Escalation: the retry becomes the next attempt and succeeds.
        retry = self.cli("run-task", "E2")
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        rout = json.loads(retry.stdout)
        self.assertEqual(rout["status"], "verified")
        lease = self.leases()["E2"]
        self.assertEqual(lease["status"], "verified")
        self.assertEqual(lease["attempt"], 2)
        st = self.state_tasks()["E2"]
        self.assertEqual((st["status"], st["attempt"]), ("done", 2))
        self.assertTrue((self.state_dir() / "receipts" / "E2-attempt-2.json").exists())

    def test_last_failed_attempt_blocks(self) -> None:
        for attempt in (1, 2, 3):
            res = self.cli("run-task", "E2", fail_tasks="E2")
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["attempt"], attempt)
            self.assertEqual(out["agent_id"], f"generic-e2-att{attempt}")
            if attempt < 3:
                self.assertEqual(out["status"], "failed")
                self.assertTrue(out["escalated"])
                self.assertEqual(self.board_status("E2"), "pending")
                self.assertEqual(self.state_tasks()["E2"]["status"], "pending")
        self.assertEqual(out["status"], "blocked")
        self.assertFalse(out["escalated"])
        self.assertEqual(self.leases()["E2"]["status"], "blocked")
        self.assertEqual(self.board_status("E2"), "blocked")
        st = self.state_tasks()["E2"]
        self.assertEqual((st["status"], st["attempt"]), ("blocked", 3))
        self.assertEqual(len(st["error_history"]), 3)
        # Blocked tasks are not re-dispatched.
        self.assertEqual(self.cli("run-task", "E2").returncode, 2)

    def test_runner_rejects_committed_files_outside_owned_paths(self) -> None:
        res = self.cli("run-task", "E1", E2E_STRAY="E1")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["error_sig"], "VERIFY_FAILED")
        self.assertIn("stray.txt", out["error"])
        self.assertEqual(self.leases()["E1"]["status"], "failed")
        st = self.state_tasks()["E1"]
        self.assertEqual((st["status"], st["attempt"]), ("pending", 2))
        receipt = json.loads((self.state_dir() / "receipts" / "E1-attempt-1.json").read_text())
        self.assertFalse(receipt["passed"])

    def test_run_default_verify_enforces_owned_paths(self) -> None:
        from agent_harness.core import runner as runner_mod
        from agent_harness.core.ports import TaskSpec
        git(self.repo, "checkout", "-q", "-b", "task/e1")
        (self.repo / "e1.txt").write_text("ok\n")
        (self.repo / "stray.txt").write_text("nope\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "stray")
        spec = TaskSpec(id="E1", title="E1", owned_paths=("e1.txt",), verify_commands=("test -s e1.txt",))
        bad = runner_mod.run_default_verify(spec, self.repo, "a", 1)
        self.assertFalse(bad.passed)
        self.assertIn("stray.txt", bad.summary)
        ok_spec = TaskSpec(id="E1", title="E1", owned_paths=("e1.txt", "stray.txt"), verify_commands=("test -s e1.txt",))
        self.assertTrue(runner_mod.run_default_verify(ok_spec, self.repo, "a", 1).passed)

    def test_runner_refuses_task_claimed_through_cli(self) -> None:
        claim = self.cli("claim", "E1", "--agent", "human", "--no-worktree")
        self.assertEqual(claim.returncode, 0, claim.stderr)
        res = self.cli("run-task", "E1")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIsNone(self.leases()["E1"])
        self.assertEqual(self.state_tasks()["E1"]["lease"]["agent_id"], "human")
        # run-wave skips it (no double dispatch) and still runs the free tasks.
        wave = self.cli("run-wave")
        self.assertEqual({r["task_id"] for r in json.loads(wave.stdout)}, {"E2", "E3"})

    def test_runner_that_commits_nothing_fails_verification(self) -> None:
        res = self.cli("run-task", "E3", E2E_SKIP_WRITE="E3")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["error_sig"], "VERIFY_FAILED")
        self.assertEqual(out["status"], "failed")
        self.assertEqual(self.leases()["E3"]["status"], "failed")

    def test_run_task_sparse_worktree_via_local_config_and_shared_cache_env(self) -> None:
        # Add an unowned heavy directory, a feature directory, and a new task E4.
        (self.repo / "heavy" / "assets").mkdir(parents=True)
        (self.repo / "heavy" / "assets" / "blob.bin").write_text("heavy-payload\n", encoding="utf-8")
        (self.repo / "packages" / "feature").mkdir(parents=True)
        (self.repo / "packages" / "feature" / "e4.txt").write_text("seed\n", encoding="utf-8")
        (self.repo / "docs" / "tasks" / "E4.md").write_text(
            task_md("E4", "packages/feature/e4.txt"),
            encoding="utf-8",
        )
        gi = self.repo / ".gitignore"
        gi.write_text(gi.read_text(encoding="utf-8") + ".harness/local.json\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add sparse fixture task E4")
        git(self.repo, "push", "-q", "origin", "main")

        # Enable sparse mode via local.json without modifying tracked files.
        (self.repo / ".harness" / "local.json").write_text(
            json.dumps({"worktree_mode": "sparse"}) + "\n",
            encoding="utf-8",
        )

        # Wrap runner script to capture shared cache env vars and verify sparse checkout inside the worker.
        probe_out = self.repo.parent / "e4-probe.json"
        sparse_runner = self.repo.parent / "sparse_runner.py"
        sparse_runner.write_text(
            textwrap.dedent(
                f"""\
                import json, os, pathlib, subprocess
                wt = pathlib.Path(os.environ["HARNESS_WORKTREE"])
                probe = {{
                    "heavy_exists": (wt / "heavy" / "assets" / "blob.bin").exists(),
                    "owned_exists": (wt / "packages" / "feature" / "e4.txt").is_file(),
                    "caches": {{
                        k: os.environ.get(k, "")
                        for k in ("NPM_CONFIG_CACHE", "UV_CACHE_DIR", "CARGO_TARGET_DIR", "GOMODCACHE")
                    }},
                }}
                pathlib.Path({str(probe_out)!r}).write_text(json.dumps(probe), encoding="utf-8")
                (wt / "packages" / "feature" / "e4.txt").write_text("done-sparse\\n", encoding="utf-8")
                subprocess.run(["git", "add", "packages/feature/e4.txt"], cwd=wt, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "feat: E4 sparse"], cwd=wt, check=True)
                """
            ),
            encoding="utf-8",
        )

        res = self.cli("run-task", "E4", HARNESS_RUNNER_CMD=f"{sys.executable} {sparse_runner}")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        out = self._result(res)
        self.assertEqual(out["status"], "verified")
        self._assert_signed_passing(out["receipt"], "E4")
        self._verify_signature(out["receipt"])

        probe = json.loads(probe_out.read_text(encoding="utf-8"))
        self.assertFalse(probe["heavy_exists"])
        self.assertTrue(probe["owned_exists"])
        for key, val in probe["caches"].items():
            self.assertTrue(val, f"missing shared cache env var {key}")
        # HEAD-SHA metrics cache was written under state_dir.
        metrics_file = self.state_dir() / "repo-metrics.json"
        self.assertTrue(metrics_file.is_file())
        metrics_data = json.loads(metrics_file.read_text(encoding="utf-8"))
        self.assertEqual(metrics_data["head_sha"], git(self.repo, "rev-parse", "HEAD"))

        # Main repo checkout remains full and merges the sparse task branch cleanly.
        self.assertTrue((self.repo / "heavy" / "assets" / "blob.bin").is_file())
        merged = self.cli("merge", "E4")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertEqual((self.repo / "packages" / "feature" / "e4.txt").read_text(), "done-sparse\n")


if __name__ == "__main__":
    unittest.main()
