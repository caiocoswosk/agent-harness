"""Tests for T47: headless runner modes, auto-heartbeat, fast worktrees & exclusive resources."""

from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_harness.core import runner  # noqa: E402
from agent_harness.core.ports import (  # noqa: E402
    LeaseConflictError,
    LeaseRecord,
    TaskSpec,
    TaskStatus,
    VerificationReceipt,
)

HAS_GIT = shutil.which("git") is not None


# ---------------------------------------------------------------------------
# In-memory fakes implementing the ports
# ---------------------------------------------------------------------------


class FakeBoard:
    def __init__(self, tasks):
        self._lock = threading.Lock()
        self._tasks = {t.id: t for t in tasks}
        self.status_updates: list[tuple[str, TaskStatus]] = []

    def list_tasks(self):
        with self._lock:
            return list(self._tasks.values())

    def get_task(self, task_id):
        with self._lock:
            return self._tasks.get(task_id)

    def save_task(self, task):
        with self._lock:
            self._tasks[task.id] = task
            return task

    def delete_task(self, task_id):
        with self._lock:
            return self._tasks.pop(task_id, None) is not None

    def update_status(self, task_id, status, **_kw):
        with self._lock:
            status = TaskStatus.coerce(status)
            self._tasks[task_id] = dataclasses.replace(self._tasks[task_id], status=status)
            self.status_updates.append((task_id, status))
            return self._tasks[task_id]


class FakeCoordinator:
    def __init__(self, leases=(), merged=()):
        self._lock = threading.Lock()
        self.leases: dict[str, LeaseRecord] = {l.task_id: l for l in leases}
        self.merged = set(merged)
        self.heartbeats: dict[str, int] = {}
        self.heartbeat_threads: set[str] = set()
        self.released: list[tuple[str, TaskStatus, str]] = []
        self.verified: list[str] = []
        self.active_concurrency = 0
        self.max_concurrency = 0

    def list_leases(self):
        with self._lock:
            return list(self.leases.values())

    def get_lease(self, task_id):
        with self._lock:
            return self.leases.get(task_id)

    def _check(self, task_id, agent_id, owned_paths, exclusive_resources):
        probe = TaskSpec(id=task_id, title=task_id, owned_paths=owned_paths,
                         exclusive_resources=exclusive_resources)
        runner.assert_claim_conflict_free(probe, list(self.leases.values()), ignore_agent_id=agent_id)

    def reserve(self, task_id, agent_id, *, ttl_sec=120, owned_paths=(), exclusive_resources=(),
                runtime="generic"):
        with self._lock:
            self._check(task_id, agent_id, owned_paths, exclusive_resources)
            rec = LeaseRecord(task_id=task_id, agent_id=agent_id, status=TaskStatus.RESERVED,
                              owned_paths=owned_paths, exclusive_resources=exclusive_resources,
                              runtime=runtime)
            self.leases[task_id] = rec
            return rec

    def claim(self, task_id, agent_id, *, ttl_sec=240, timeout_sec=900, owned_paths=(),
              exclusive_resources=(), runtime="generic", attempt=1):
        with self._lock:
            self._check(task_id, agent_id, owned_paths, exclusive_resources)
            rec = LeaseRecord(task_id=task_id, agent_id=agent_id, status=TaskStatus.IN_PROGRESS,
                              attempt=attempt, owned_paths=owned_paths,
                              exclusive_resources=exclusive_resources, runtime=runtime)
            self.leases[task_id] = rec
            return rec

    def heartbeat(self, task_id, agent_id, *, ttl_sec=240, increment_iteration=False,
                  error_sig=None, note=""):
        with self._lock:
            rec = self.leases.get(task_id)
            if rec is None or rec.agent_id != agent_id:
                raise LeaseConflictError(f"no lease for {task_id}/{agent_id}")
            self.heartbeats[task_id] = self.heartbeats.get(task_id, 0) + 1
            self.heartbeat_threads.add(threading.current_thread().name)
            rec = dataclasses.replace(rec, last_heartbeat=runner._utc_now_iso(), note=note)
            self.leases[task_id] = rec
            return rec

    def mark_verified(self, task_id, agent_id, receipt):
        with self._lock:
            rec = dataclasses.replace(self.leases[task_id], status=TaskStatus.VERIFIED)
            self.leases[task_id] = rec
            self.verified.append(task_id)
            return rec

    def mark_merged(self, task_id, merge_commit, *, receipt=None):
        with self._lock:
            self.merged.add(task_id)
            rec = dataclasses.replace(self.leases[task_id], status=TaskStatus.MERGED)
            self.leases[task_id] = rec
            return rec

    def release(self, task_id, agent_id, *, status=TaskStatus.FAILED, reason="", preserve_work=True):
        with self._lock:
            self.leases.pop(task_id, None)
            self.released.append((task_id, TaskStatus.coerce(status), reason))

    def reap_stale(self, now_iso=None):
        return []

    def is_merged(self, task_id):
        with self._lock:
            return task_id in self.merged


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def _init_repo(path: pathlib.Path) -> None:
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Harness Test")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "package.json").write_text('{"name": "fixture"}\n', encoding="utf-8")
    (path / "package-lock.json").write_text("{}\n", encoding="utf-8")
    (path / ".gitignore").write_text("node_modules\n.worktrees/\n", encoding="utf-8")
    (path / "src").mkdir()
    (path / "src" / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    (path / "node_modules" / "dep").mkdir(parents=True)
    (path / "node_modules" / "dep" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")


def _pass_verify(task, cwd, agent_id, attempt):
    return VerificationReceipt(
        task_id=task.id, agent_id=agent_id, attempt=attempt, verified_at=runner._utc_now_iso(),
        head_sha="", tree_sha="", commands=("mock",), passed=True, exit_codes=(0,),
        worktree_path=str(cwd), summary="ok",
    )


# Mock external CLI agent: writes a marker file named after the task inside its cwd,
# records start/end timestamps and optionally fails when MOCK_FAIL matches the task id.
MOCK_AGENT = r'''
import os, sys, time, json, pathlib
tid = os.environ["HARNESS_TASK_ID"]
prompt = sys.stdin.read()
log = pathlib.Path(os.environ["MOCK_LOG_DIR"]) / f"{tid}.json"
start = time.time()
time.sleep(float(os.environ.get("MOCK_SLEEP", "0.6")))
pathlib.Path("src").mkdir(exist_ok=True)
pathlib.Path("src", f"{tid}.out").write_text("done\n")
log.write_text(json.dumps({"start": start, "end": time.time(), "cwd": os.getcwd(),
                           "prompt_has_id": tid in prompt,
                           "nm": os.path.islink("node_modules")}))
if os.environ.get("MOCK_FAIL") == tid:
    sys.stderr.write("simulated agent crash\n")
    sys.exit(3)
'''


# ---------------------------------------------------------------------------
# Pure scheduling tests (no git required)
# ---------------------------------------------------------------------------


class ExclusiveResourceWaveTests(unittest.TestCase):
    def test_tasks_sharing_exclusive_resource_never_in_same_wave(self):
        tasks = [
            TaskSpec(id="T1", title="e2e one", owned_paths=("e2e/a/**",), exclusive_resources=("e2e-port",)),
            TaskSpec(id="T2", title="e2e two", owned_paths=("e2e/b/**",), exclusive_resources=("E2E-Port",)),
            TaskSpec(id="T3", title="db", owned_paths=("supabase/**",), exclusive_resources=("db-local",)),
            TaskSpec(id="T4", title="free", owned_paths=("src/x/**",)),
        ]
        wave = runner.select_conflict_free_wave(tasks, merged_task_ids=set())
        ids = [t.id for t in wave]
        self.assertEqual(ids, ["T1", "T3", "T4"])
        self.assertNotIn("T2", ids)

    def test_active_lease_resource_blocks_selection_and_claim(self):
        lease = LeaseRecord(task_id="T9", agent_id="other", status=TaskStatus.IN_PROGRESS,
                            owned_paths=("docs/**",), exclusive_resources=("e2e-port",))
        task = TaskSpec(id="T1", title="e2e", owned_paths=("e2e/**",), exclusive_resources=("e2e-port",))
        self.assertEqual(runner.select_conflict_free_wave([task], active_leases=[lease], merged_task_ids=set()), [])
        with self.assertRaises(LeaseConflictError):
            runner.assert_claim_conflict_free(task, [lease])

    def test_owned_path_overlap_and_unmerged_dependency_excluded(self):
        tasks = [
            TaskSpec(id="T1", title="a", owned_paths=("src/**",)),
            TaskSpec(id="T2", title="b", owned_paths=("src/x.ts",)),
            TaskSpec(id="T3", title="c", owned_paths=("lib/**",), depends_on=("T0",)),
        ]
        wave = runner.select_conflict_free_wave(tasks, merged_task_ids=set())
        self.assertEqual([t.id for t in wave], ["T1"])
        wave2 = runner.select_conflict_free_wave(tasks, merged_task_ids={"T0"})
        self.assertEqual([t.id for t in wave2], ["T1", "T3"])

    def test_should_symlink_node_modules(self):
        self.assertTrue(runner.should_symlink_node_modules(["src/**"]))
        self.assertTrue(runner.should_symlink_node_modules([]))
        self.assertFalse(runner.should_symlink_node_modules(["package.json"]))
        self.assertFalse(runner.should_symlink_node_modules(["package-lock.json", "src/**"]))
        self.assertFalse(runner.should_symlink_node_modules(["**"]))


class RunnerProfileTests(unittest.TestCase):
    def test_env_var_precedence_and_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = runner.resolve_runner_profile(None, root=tmp, env={"HARNESS_RUNNER_CMD": "aider --yes"})
            self.assertEqual(prof.command, "aider --yes")
            with self.assertRaises(runner.RunnerConfigError):
                runner.resolve_runner_profile(None, root=tmp, env={})
            (pathlib.Path(tmp) / ".harness").mkdir()
            (pathlib.Path(tmp) / ".harness" / "local.json").write_text(
                '{"runner": {"default_profile": "oc", "profiles": {"oc": {"cmd": ["opencode", "run"]}}}}',
                encoding="utf-8")
            prof2 = runner.resolve_runner_profile(None, root=tmp, env={})
            self.assertEqual(prof2.command, ("opencode", "run"))

    def test_expand_runner_command_quotes_placeholders(self):
        cmd, shell = runner.expand_runner_command("agent --file {prompt_file}", {"prompt_file": "/tmp/a b;rm"})
        self.assertTrue(shell)
        self.assertEqual(cmd, "agent --file '/tmp/a b;rm'")
        argv, shell2 = runner.expand_runner_command(["agent", "{task_id}"], {"task_id": "T1"})
        self.assertFalse(shell2)
        self.assertEqual(argv, ["agent", "T1"])


class AutoHeartbeatTests(unittest.TestCase):
    def test_exec_with_heartbeat_renews_lease_in_background(self):
        coord = FakeCoordinator()
        coord.claim("T1", "agent-1")
        res = runner.exec_with_heartbeat(
            [sys.executable, "-c", "import time; time.sleep(0.5); print('hi')"],
            coord, "T1", "agent-1", heartbeat_interval_sec=0.05,
        )
        self.assertTrue(res.ok)
        self.assertIn("hi", res.stdout)
        self.assertGreaterEqual(res.heartbeat_count, 3)
        self.assertGreaterEqual(coord.heartbeats["T1"], 3)
        self.assertTrue(all(n.startswith("harness-heartbeat-") for n in coord.heartbeat_threads))

    def test_exec_with_heartbeat_timeout(self):
        coord = FakeCoordinator()
        coord.claim("T1", "agent-1")
        res = runner.exec_with_heartbeat(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            coord, "T1", "agent-1", heartbeat_interval_sec=0.05, timeout_sec=0.5,
        )
        self.assertTrue(res.timed_out)
        self.assertEqual(res.returncode, 124)
        self.assertFalse(res.ok)


# ---------------------------------------------------------------------------
# Git-backed worktree & concurrent run_wave tests
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_GIT, "git is required")
class WorktreeAndWaveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir()
        _init_repo(self.root)
        self.log_dir = pathlib.Path(self._tmp.name).resolve() / "logs"
        self.log_dir.mkdir()
        self.agent_script = pathlib.Path(self._tmp.name).resolve() / "mock_agent.py"
        self.agent_script.write_text(MOCK_AGENT, encoding="utf-8")
        self.env = dict(os.environ)
        self.env.pop("HARNESS_RUNNER_CMD", None)
        self.env["MOCK_LOG_DIR"] = str(self.log_dir)
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"

    def tearDown(self):
        self._tmp.cleanup()

    def test_provision_worktree_symlinks_node_modules_when_lockfiles_unowned(self):
        task = TaskSpec(id="T10", title="ui", owned_paths=("src/**",))
        info = runner.provision_worktree(self.root, task)
        nm = info.worktree_path / "node_modules"
        self.assertTrue(info.node_modules_symlinked)
        self.assertTrue(nm.is_symlink())
        self.assertEqual(nm.resolve(), (self.root / "node_modules").resolve())
        self.assertEqual(info.branch, "task/t10")
        # Re-provisioning reuses the same branch/worktree non-destructively.
        again = runner.provision_worktree(self.root, task)
        self.assertTrue(again.reused_branch)
        runner.cleanup_worktree(self.root, info.worktree_path)
        self.assertFalse(info.worktree_path.exists())
        self.assertTrue((self.root / "node_modules" / "dep" / "index.js").is_file())

    def test_provision_worktree_skips_symlink_when_lockfile_owned(self):
        task = TaskSpec(id="T11", title="deps", owned_paths=("package.json", "package-lock.json"))
        info = runner.provision_worktree(self.root, task)
        self.assertFalse(info.node_modules_symlinked)
        self.assertFalse((info.worktree_path / "node_modules").exists())

    def test_run_wave_executes_mock_agents_concurrently_with_auto_heartbeat(self):
        tasks = [
            TaskSpec(id="T21", title="one", owned_paths=("src/T21.out",), heartbeat_ttl_sec=30),
            TaskSpec(id="T22", title="two", owned_paths=("src/T22.out",), heartbeat_ttl_sec=30),
            TaskSpec(id="T23", title="three", owned_paths=("src/T23.out",), heartbeat_ttl_sec=30,
                     exclusive_resources=("e2e-port",)),
            TaskSpec(id="T24", title="four", owned_paths=("src/T24.out",), heartbeat_ttl_sec=30,
                     exclusive_resources=("e2e-port",)),
        ]
        board = FakeBoard(tasks)
        coord = FakeCoordinator()
        cmd = [sys.executable, str(self.agent_script)]
        result = runner.run_wave(
            board, coord, self.root, runner_cmd=cmd, runtime="opencode",
            heartbeat_interval_sec=0.05, verify_fn=_pass_verify, env=self.env,
        )
        # T24 shares `e2e-port` with T23, so it must not be in the same wave.
        self.assertEqual(result.wave_task_ids, ("T21", "T22", "T23"))
        self.assertTrue(result.all_passed, [r.error for r in result.results])
        self.assertEqual(sorted(coord.verified), ["T21", "T22", "T23"])
        self.assertEqual(board.get_task("T24").status, TaskStatus.PENDING)

        logs = {tid: __import__("json").loads((self.log_dir / f"{tid}.json").read_text())
                for tid in result.wave_task_ids}
        # Isolated worktrees with node_modules symlink and prompt delivered on stdin.
        for tid, entry in logs.items():
            self.assertEqual(pathlib.Path(entry["cwd"]).resolve(),
                             (self.root / ".worktrees" / tid).resolve())
            self.assertTrue(entry["nm"])
            self.assertTrue(entry["prompt_has_id"])
            self.assertTrue((self.root / ".worktrees" / tid / "src" / f"{tid}.out").is_file())
            self.assertFalse((self.root / "src" / f"{tid}.out").exists())
        # Concurrency: execution windows must overlap.
        latest_start = max(e["start"] for e in logs.values())
        earliest_end = min(e["end"] for e in logs.values())
        self.assertLess(latest_start, earliest_end)
        # Automatic background heartbeats for every task.
        for r in result.results:
            self.assertGreaterEqual(r.heartbeat_count, 2, r.task_id)
            self.assertTrue(r.node_modules_symlinked)

        # Next wave picks up T24 once the shared resource is freed.
        for tid in ("T21", "T22", "T23"):
            coord.release(tid, "x", status=TaskStatus.MERGED)
            board.update_status(tid, TaskStatus.MERGED)
        result2 = runner.run_wave(
            board, coord, self.root, runner_cmd=cmd, runtime="opencode",
            heartbeat_interval_sec=0.05, verify_fn=_pass_verify, env=self.env,
        )
        self.assertEqual(result2.wave_task_ids, ("T24",))
        self.assertTrue(result2.all_passed)

    def test_run_wave_cleanly_escalates_failed_agent(self):
        tasks = [
            TaskSpec(id="T31", title="ok", owned_paths=("src/T31.out",)),
            TaskSpec(id="T32", title="crash", owned_paths=("src/T32.out",)),
        ]
        board = FakeBoard(tasks)
        coord = FakeCoordinator()
        escalations = []
        env = dict(self.env, MOCK_FAIL="T32", MOCK_SLEEP="0.2")
        result = runner.run_wave(
            board, coord, self.root, runner_cmd=[sys.executable, str(self.agent_script)],
            heartbeat_interval_sec=0.05, verify_fn=_pass_verify, env=env,
            on_escalate=lambda t, nxt, reason, sig: escalations.append((t.id, nxt, sig)),
        )
        self.assertEqual(result.succeeded, ("T31",))
        self.assertEqual(result.failed, ("T32",))
        self.assertEqual(result.escalated, ("T32",))
        failed = result.results[1]
        self.assertEqual(failed.status, TaskStatus.FAILED)
        self.assertEqual(failed.returncode, 3)
        self.assertTrue(failed.error_sig.startswith("EXIT_3"))
        self.assertEqual(escalations, [("T32", 2, failed.error_sig)])
        # Lease released, board reset to pending, prior work preserved on the branch worktree.
        self.assertIsNone(coord.get_lease("T32"))
        self.assertEqual(board.get_task("T32").status, TaskStatus.PENDING)
        self.assertTrue((self.root / ".worktrees" / "T32" / "src" / "T32.out").is_file())

    def test_run_task_blocks_on_final_attempt_and_verify_failure(self):
        task = TaskSpec(id="T41", title="verify", owned_paths=("src/T41.out",),
                        verify_commands=("test -f src/missing.file",))
        board = FakeBoard([task])
        coord = FakeCoordinator()
        res = runner.run_task(task, coord, self.root, runner_cmd=[sys.executable, str(self.agent_script)],
                              board=board, attempt=3, max_attempts=3, env=dict(self.env, MOCK_SLEEP="0"),
                              heartbeat_interval_sec=0.05)
        self.assertEqual(res.status, TaskStatus.BLOCKED)
        self.assertEqual(res.error_sig, "VERIFY_FAILED")
        self.assertFalse(res.escalated)
        self.assertEqual(board.get_task("T41").status, TaskStatus.BLOCKED)
        self.assertEqual(coord.released[-1][1], TaskStatus.BLOCKED)

    def test_run_task_wip_checkpoint_commits_only_owned_files(self):
        task = TaskSpec(id="T51", title="wip", owned_paths=("src/T51.out",))
        coord = FakeCoordinator()
        env = dict(self.env, MOCK_SLEEP="0.8", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e.x",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e.x")
        # Agent writes owned file only at the end; run a script that writes first then sleeps.
        script = pathlib.Path(self._tmp.name) / "wip_agent.py"
        script.write_text(
            "import pathlib, time\n"
            "pathlib.Path('src/T51.out').write_text('x\\n')\n"
            "pathlib.Path('src/unowned.tmp').write_text('y\\n')\n"
            "time.sleep(0.8)\n",
            encoding="utf-8",
        )
        res = runner.run_task(task, coord, self.root, runner_cmd=[sys.executable, str(script)],
                              env=env, heartbeat_interval_sec=0.1, wip_checkpoint=True,
                              verify_fn=_pass_verify)
        self.assertTrue(res.ok, res.error)
        self.assertGreaterEqual(res.checkpoint_count, 1)
        wt = self.root / ".worktrees" / "T51"
        files = _git(wt, "show", "--name-only", "--format=", "HEAD").stdout.split()
        self.assertEqual(files, ["src/T51.out"])


@unittest.skipUnless(HAS_GIT, "git is required")
class AdaptiveIsolationAndDepSnapshotTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name).resolve()
        self.root = base / "repo"
        self.state_dir = base / "state"
        self.root.mkdir()
        self.state_dir.mkdir()
        _init_repo(self.root)
        # Add multiple directories to exercise sparse checkout and read-only expansion.
        for rel, content in (
            ("packages/auth/login.ts", "export const login = () => true;\n"),
            ("packages/ui/button.tsx", "export const Button = () => null;\n"),
            ("packages/shared/types.ts", "export type UserId = string;\n"),
            ("packages/heavy/assets/model.dat", "heavy-binary-data\n" * 64),
            ("docs/spec.md", "# Spec\n"),
        ):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "add monorepo layout")

    def tearDown(self):
        self._tmp.cleanup()

    def test_measure_repo_metrics_caches_by_head_sha_and_refreshes_on_new_commit(self):
        first = runner.measure_repo_metrics(self.root, state_dir=self.state_dir, file_threshold=20)
        self.assertFalse(first.from_cache)
        self.assertEqual(first.recommended_mode, "full")
        self.assertFalse(first.has_git_lfs)
        self.assertGreaterEqual(first.tracked_files, 9)
        self.assertGreater(first.estimated_size_bytes, 0)

        cache_file = self.state_dir / "repo-metrics.json"
        self.assertTrue(cache_file.is_file())
        cached_payload = __import__("json").loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(cached_payload["head_sha"], first.head_sha)
        self.assertEqual(cached_payload["tracked_files"], first.tracked_files)

        # Same HEAD uses cache without rescanning, yet dynamically re-evaluates thresholds.
        second = runner.measure_repo_metrics(self.root, state_dir=self.state_dir, file_threshold=20)
        self.assertTrue(second.from_cache)
        self.assertEqual(second.head_sha, first.head_sha)
        self.assertEqual(second.recommended_mode, "full")

        # Lower threshold on same cached HEAD flips recommended_mode to sparse dynamically.
        low_thr = runner.measure_repo_metrics(self.root, state_dir=self.state_dir, file_threshold=5)
        self.assertTrue(low_thr.from_cache)
        self.assertEqual(low_thr.recommended_mode, "sparse")
        self.assertTrue(any("tracked_files" in r for r in low_thr.reasons))

        # Manual override in .harness/local.json takes precedence over auto thresholds.
        (self.root / ".harness").mkdir(exist_ok=True)
        (self.root / ".harness" / "local.json").write_text('{"worktree_mode": "full"}\n', encoding="utf-8")
        forced_full = runner.measure_repo_metrics(self.root, state_dir=self.state_dir, file_threshold=1)
        self.assertTrue(forced_full.from_cache)
        self.assertEqual(forced_full.worktree_mode_override, "full")
        self.assertEqual(forced_full.recommended_mode, "full")

        (self.root / ".harness" / "local.json").write_text('{"worktree_mode": "sparse"}\n', encoding="utf-8")
        forced_sparse = runner.measure_repo_metrics(self.root, state_dir=self.state_dir, file_threshold=99999)
        self.assertEqual(forced_sparse.worktree_mode_override, "sparse")
        self.assertEqual(forced_sparse.recommended_mode, "sparse")

        # Reset to auto and commit new files -> HEAD changes -> cache refreshes automatically.
        (self.root / ".harness" / "local.json").write_text('{"worktree_mode": "auto"}\n', encoding="utf-8")
        for idx in range(15):
            extra = self.root / "packages" / "heavy" / f"extra_{idx}.txt"
            extra.write_text(f"extra {idx}\n", encoding="utf-8")
        _git(self.root, "add", "packages/heavy")
        _git(self.root, "commit", "-q", "-m", "grow repo beyond threshold")

        grown = runner.measure_repo_metrics(self.root, state_dir=self.state_dir, file_threshold=20)
        self.assertFalse(grown.from_cache)
        self.assertNotEqual(grown.head_sha, first.head_sha)
        self.assertGreaterEqual(grown.tracked_files, first.tracked_files + 15)
        self.assertEqual(grown.recommended_mode, "sparse")

        with self.assertRaises(ValueError):
            runner.measure_repo_metrics(self.root, state_dir=self.state_dir, worktree_mode="invalid")

    def test_automatic_sparse_worktree_via_low_threshold_and_readonly_expansion(self):
        task = TaskSpec(
            id="S01",
            title="auth work",
            owned_paths=("packages/auth/**",),
            readonly_paths=("docs/spec.md",),
            verify_commands=("test -f packages/auth/login.ts",),
        )
        info = runner.provision_worktree(
            self.root,
            task,
            state_dir=self.state_dir,
            file_threshold=5,
        )
        self.assertEqual(info.worktree_mode, "sparse")
        self.assertIn("packages/auth", info.sparse_paths)
        self.assertIn("docs", info.sparse_paths)

        wt = info.worktree_path
        # Owned paths, readonly paths, and root manifests are materialized.
        self.assertTrue((wt / "package.json").is_file())
        self.assertTrue((wt / "packages" / "auth" / "login.ts").is_file())
        self.assertTrue((wt / "docs" / "spec.md").is_file())
        # Unowned heavy / sibling directories are NOT materialized in the sparse worktree.
        self.assertFalse((wt / "packages" / "heavy" / "assets" / "model.dat").exists())
        self.assertFalse((wt / "packages" / "shared" / "types.ts").exists())
        self.assertFalse((wt / "packages" / "ui" / "button.tsx").exists())
        # Main checkout remains completely full and clean.
        self.assertTrue((self.root / "packages" / "heavy" / "assets" / "model.dat").is_file())
        self.assertEqual(_git(wt, "status", "--porcelain").stdout.strip(), "")

        # Re-provisioning reuses sparse worktree non-destructively.
        reused = runner.provision_worktree(self.root, task, state_dir=self.state_dir, file_threshold=5)
        self.assertTrue(reused.reused_branch)
        self.assertEqual(reused.worktree_mode, "sparse")

        # On-demand read-only expansion materializes packages/shared without loosening owned_paths.
        expanded = runner.expand_worktree_readonly(wt, "packages/shared/types.ts")
        self.assertTrue(expanded["sparse_enabled"])
        self.assertEqual(expanded["added_path"], "packages/shared")
        self.assertIn("packages/shared", expanded["sparse_paths"])
        self.assertTrue((wt / "packages" / "shared" / "types.ts").is_file())
        # Still excludes unrelated heavy directory.
        self.assertFalse((wt / "packages" / "heavy" / "assets" / "model.dat").exists())

        # Committing an edit to the expanded read-only dir MUST still fail owned_paths boundary verification!
        (wt / "packages" / "shared" / "types.ts").write_text("export type UserId = number;\n", encoding="utf-8")
        _git(wt, "add", "packages/shared/types.ts")
        _git(wt, "commit", "-q", "-m", "illegal edit in expanded readonly dir")
        violations = runner.committed_boundary_violations(wt, task.owned_paths, base_branch="main")
        self.assertEqual(violations, ["packages/shared/types.ts"])

        # Reject invalid expansion paths.
        with self.assertRaises(runner.WorktreeError):
            runner.expand_worktree_readonly(wt, "../outside")
        with self.assertRaises(runner.WorktreeError):
            runner.expand_worktree_readonly(wt, "/etc/passwd")

    def test_automatic_sparse_worktree_triggered_by_git_lfs_attributes(self):
        (self.root / ".gitattributes").write_text(
            "# LFS tracking\n*.dat filter=lfs diff=lfs merge=lfs -text\n",
            encoding="utf-8",
        )
        _git(self.root, "add", ".gitattributes")
        _git(self.root, "commit", "-q", "-m", "enable git lfs attribute")

        metrics = runner.measure_repo_metrics(self.root, state_dir=self.state_dir)
        self.assertTrue(metrics.has_git_lfs)
        self.assertEqual(metrics.lfs_patterns, ("*.dat",))
        self.assertEqual(metrics.recommended_mode, "sparse")
        self.assertIn("git_lfs_detected", metrics.reasons)

        task = TaskSpec(id="LFS1", title="ui", owned_paths=("packages/ui/**",))
        info = runner.provision_worktree(self.root, task, state_dir=self.state_dir)
        self.assertEqual(info.worktree_mode, "sparse")
        self.assertTrue((info.worktree_path / "packages" / "ui" / "button.tsx").is_file())
        self.assertFalse((info.worktree_path / "packages" / "heavy" / "assets" / "model.dat").exists())

        # Explicit full override forces full checkout even with LFS present.
        task_full = TaskSpec(id="LFS2", title="full", owned_paths=("packages/ui/**",))
        info_full = runner.provision_worktree(
            self.root,
            task_full,
            state_dir=self.state_dir,
            worktree_mode="full",
        )
        self.assertEqual(info_full.worktree_mode, "full")
        self.assertTrue((info_full.worktree_path / "packages" / "heavy" / "assets" / "model.dat").is_file())
        noop_expand = runner.expand_worktree_readonly(info_full.worktree_path, "packages/shared")
        self.assertFalse(noop_expand["sparse_enabled"])
        self.assertTrue(noop_expand["already_full"])

    def test_lockfile_hash_snapshots_isolate_parallel_workers_and_gc_dep_snapshots(self):
        # Create immutable snapshot AAA for initial lockfile.
        snap_aaa = runner.create_dep_snapshot(self.root, "node_modules", state_dir=self.state_dir)
        self.assertIsNotNone(snap_aaa)
        assert snap_aaa is not None
        self.assertFalse(snap_aaa.reused)
        self.assertTrue(snap_aaa.meta_path.is_file())
        meta = __import__("json").loads(snap_aaa.meta_path.read_text(encoding="utf-8"))
        self.assertTrue(meta["immutable"])
        self.assertEqual(meta["kind"], "node_modules")
        self.assertEqual(meta["lock_hash"], snap_aaa.lock_hash)

        # Second creation on identical lockfile reuses existing snapshot.
        snap_aaa_reused = runner.create_dep_snapshot(self.root, "node_modules", state_dir=self.state_dir)
        self.assertIsNotNone(snap_aaa_reused)
        self.assertTrue(snap_aaa_reused.reused)
        self.assertEqual(snap_aaa_reused.snapshot_dir, snap_aaa.snapshot_dir)

        # Workers B & C do NOT own package.json -> symlink to immutable snapshot AAA.
        task_b = TaskSpec(id="WB", title="auth", owned_paths=("packages/auth/**",))
        task_c = TaskSpec(id="WC", title="ui", owned_paths=("packages/ui/**",))
        info_b = runner.provision_worktree(self.root, task_b, state_dir=self.state_dir)
        info_c = runner.provision_worktree(self.root, task_c, state_dir=self.state_dir)

        self.assertTrue(info_b.node_modules_symlinked)
        self.assertTrue(info_c.node_modules_symlinked)
        self.assertEqual(info_b.dep_isolation["node_modules"], "snapshot_symlink")
        self.assertEqual((info_b.worktree_path / "node_modules").resolve(), snap_aaa.content_dir.resolve())
        self.assertEqual((info_c.worktree_path / "node_modules").resolve(), snap_aaa.content_dir.resolve())

        # Shared cache env vars are populated on WorktreeInfo and respect user overrides.
        for key in runner.SHARED_CACHE_ENV_VARS:
            self.assertIn(key, info_b.cache_env)
            self.assertTrue(info_b.cache_env[key].startswith(str(self.state_dir / "caches")))
        custom_caches = runner.shared_cache_env(
            self.root,
            state_dir=self.state_dir,
            env={"NPM_CONFIG_CACHE": "/custom/npm-cache"},
        )
        self.assertEqual(custom_caches["NPM_CONFIG_CACHE"], "/custom/npm-cache")

        # Worker A DOES own package.json & package-lock.json -> isolated CoW/copy, NOT symlink!
        task_a = TaskSpec(id="WA", title="upgrade deps", owned_paths=("package.json", "package-lock.json"))
        info_a = runner.provision_worktree(self.root, task_a, state_dir=self.state_dir)
        nm_a = info_a.worktree_path / "node_modules"
        self.assertFalse(info_a.node_modules_symlinked)
        self.assertFalse(nm_a.is_symlink())
        self.assertTrue(nm_a.is_dir())
        self.assertIn(info_a.dep_isolation["node_modules"], ("cow_reflink", "isolated_copy"))

        # Worker A mutates package.json, package-lock.json, and its own node_modules.
        (info_a.worktree_path / "package.json").write_text('{"name": "fixture", "version": "2.0.0"}\n', encoding="utf-8")
        (info_a.worktree_path / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        (nm_a / "dep" / "index.js").write_text("module.exports = 2;\n", encoding="utf-8")
        (nm_a / "added_pkg").mkdir()
        (nm_a / "added_pkg" / "index.js").write_text("module.exports = 'new';\n", encoding="utf-8")

        # Parallel workers B & C, snapshot AAA, and root node_modules remain 100% untouched!
        self.assertEqual((info_b.worktree_path / "node_modules" / "dep" / "index.js").read_text(), "module.exports = 1;\n")
        self.assertEqual((info_c.worktree_path / "node_modules" / "dep" / "index.js").read_text(), "module.exports = 1;\n")
        self.assertFalse((info_b.worktree_path / "node_modules" / "added_pkg").exists())
        self.assertEqual((snap_aaa.content_dir / "dep" / "index.js").read_text(), "module.exports = 1;\n")
        self.assertEqual((self.root / "node_modules" / "dep" / "index.js").read_text(), "module.exports = 1;\n")

        # Worker A commits and merges into main -> HEAD moves to lockfile BBB and new snapshot BBB is built.
        _git(info_a.worktree_path, "add", "package.json", "package-lock.json")
        _git(info_a.worktree_path, "commit", "-q", "-m", "upgrade deps to v2")
        _git(self.root, "merge", "--no-ff", "-q", "-m", "merge WA", info_a.branch)
        (self.root / "node_modules" / "dep" / "index.js").write_text("module.exports = 2;\n", encoding="utf-8")
        snap_bbb = runner.create_dep_snapshot(self.root, "node_modules", state_dir=self.state_dir)
        self.assertIsNotNone(snap_bbb)
        assert snap_bbb is not None
        self.assertNotEqual(snap_bbb.lock_hash, snap_aaa.lock_hash)

        # Even AFTER main merged BBB, active workers B & C STILL read immutable AAA (v1)!
        self.assertEqual((info_b.worktree_path / "node_modules" / "dep" / "index.js").read_text(), "module.exports = 1;\n")
        self.assertEqual((info_c.worktree_path / "node_modules" / "dep" / "index.js").read_text(), "module.exports = 1;\n")

        # New worker D provisioned after merge gets snapshot BBB (v2).
        task_d = TaskSpec(id="WD", title="new task", owned_paths=("docs/**",))
        info_d = runner.provision_worktree(self.root, task_d, state_dir=self.state_dir)
        self.assertEqual((info_d.worktree_path / "node_modules").resolve(), snap_bbb.content_dir.resolve())
        self.assertEqual((info_d.worktree_path / "node_modules" / "dep" / "index.js").read_text(), "module.exports = 2;\n")

        # GC while B & C are still active MUST retain BOTH AAA (active_worktree) and BBB (current_head + active_worktree).
        gc_active = runner.gc_dep_snapshots(self.root, state_dir=self.state_dir)
        self.assertEqual(gc_active["removed_count"], 0)
        self.assertEqual(gc_active["kept_count"], 2)
        kept_by_name = {k["name"]: k for k in gc_active["kept"]}
        self.assertIn("active_worktree", kept_by_name[snap_aaa.snapshot_dir.name]["reasons"])
        self.assertIn("current_head", kept_by_name[snap_bbb.snapshot_dir.name]["reasons"])

        # Clean up B, C, and A; dry-run GC reports AAA without deleting it.
        runner.cleanup_worktree(self.root, info_a.worktree_path)
        runner.cleanup_worktree(self.root, info_b.worktree_path)
        runner.cleanup_worktree(self.root, info_c.worktree_path)

        gc_dry = runner.gc_dep_snapshots(self.root, state_dir=self.state_dir, dry_run=True)
        self.assertEqual(gc_dry["removed_count"], 1)
        self.assertEqual(gc_dry["removed"][0]["name"], snap_aaa.snapshot_dir.name)
        self.assertGreater(gc_dry["freed_bytes"], 0)
        self.assertTrue(snap_aaa.snapshot_dir.is_dir())

        # Real GC deletes unused AAA while retaining current HEAD snapshot BBB.
        gc_real = runner.gc_dep_snapshots(self.root, state_dir=self.state_dir, dry_run=False)
        self.assertEqual(gc_real["removed_count"], 1)
        self.assertEqual(gc_real["removed"][0]["name"], snap_aaa.snapshot_dir.name)
        self.assertFalse(snap_aaa.snapshot_dir.exists())
        self.assertTrue(snap_bbb.snapshot_dir.is_dir())

        # Clean up D as well; BBB is STILL kept because it matches current HEAD lockfile.
        runner.cleanup_worktree(self.root, info_d.worktree_path)
        gc_head_only = runner.gc_dep_snapshots(self.root, state_dir=self.state_dir)
        self.assertEqual(gc_head_only["removed_count"], 0)
        self.assertTrue(snap_bbb.snapshot_dir.is_dir())

    def test_python_venv_lockfile_snapshot_and_cow_isolation(self):
        (self.root / "pyproject.toml").write_text('[project]\nname = "pyfix"\n', encoding="utf-8")
        (self.root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("node_modules\n.venv\n.worktrees/\n", encoding="utf-8")
        _git(self.root, "add", "pyproject.toml", "uv.lock", ".gitignore")
        _git(self.root, "commit", "-q", "-m", "add python lockfile")

        (self.root / ".venv" / "bin").mkdir(parents=True)
        (self.root / ".venv" / "bin" / "marker").write_text("venv-v1\n", encoding="utf-8")

        task_ro = TaskSpec(id="PY1", title="app", owned_paths=("packages/auth/**",))
        info_ro = runner.provision_worktree(self.root, task_ro, state_dir=self.state_dir, snapshot_deps=True)
        self.assertTrue(info_ro.venv_symlinked)
        self.assertEqual(info_ro.dep_isolation[".venv"], "snapshot_symlink")
        self.assertTrue((info_ro.worktree_path / ".venv").is_symlink())
        self.assertEqual((info_ro.worktree_path / ".venv" / "bin" / "marker").read_text(), "venv-v1\n")

        task_rw = TaskSpec(id="PY2", title="bump py deps", owned_paths=("pyproject.toml", "uv.lock"))
        info_rw = runner.provision_worktree(self.root, task_rw, state_dir=self.state_dir, snapshot_deps=True)
        self.assertFalse(info_rw.venv_symlinked)
        self.assertFalse((info_rw.worktree_path / ".venv").is_symlink())
        self.assertIn(info_rw.dep_isolation[".venv"], ("cow_reflink", "isolated_copy"))
        (info_rw.worktree_path / ".venv" / "bin" / "marker").write_text("venv-v2\n", encoding="utf-8")
        # Parallel worker PY1 remains untouched.
        self.assertEqual((info_ro.worktree_path / ".venv" / "bin" / "marker").read_text(), "venv-v1\n")


if __name__ == "__main__":
    unittest.main()
